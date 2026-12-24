"""What the extension host promises whatever an extension does. That the events
reach it from a real session is in ``tests/e2e/test_programmatic_extension.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustHookSkip,
    RustHookToolCall,
    RustPreToolCallHookInput,
    RustRuntimeBuiltinToolCall,
)
from mistralai_vibe_local_harness.vibe import ContextProjectionRequest
from vibe.app_server._extension_host import (
    EXTENSION_GROUP,
    ExtensionHost,
    ExtensionSessionFacts,
    load_extensions,
)
from vibe.app_server._tool_calls import ToolCall, ToolFailed, ToolSucceeded
from vibe.extensions import (
    CommandResult,
    ContextEvent,
    EditMessages,
    ExtensionAPI,
    SessionContext,
    Tool,
    ToolCallEvent,
    ToolInvocation,
)

_MESSAGES = [
    {"index": 0, "role": "system", "text": "rules"},
    {"index": 1, "role": "user", "text": "hello"},
]


class _Control:
    """What a session can be told to do. The end-to-end tests cover it for real."""

    interactive = True
    approval_policy = "default"

    def send(self, text: str, *, wake: bool) -> None:
        raise AssertionError("not expected here")

    def interrupt(self) -> None:
        raise AssertionError("not expected here")


class _Sessions:
    """Plays the session host: every ID names an open session."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def facts(self, session_id: str) -> ExtensionSessionFacts:
        return ExtensionSessionFacts(
            storage_root=str(self.root),
            persistent=True,
            cwd=self.root,
            root_session_id=session_id,
            control=_Control(),
        )


def _request(messages: list[dict[str, object]], session_id: str = "one"):
    return ContextProjectionRequest(
        session_id=session_id,
        turn_id="turn",
        purpose="agent",
        model="medium",
        context_window=None,
        context_tokens=None,
        provider=None,
        cwd="/",
        messages=messages,  # pyright: ignore[reportArgumentType]
    )


async def _project(
    host: ExtensionHost, messages: list[dict[str, object]], session_id: str = "one"
) -> dict[str, object]:
    [(_, projection)] = host.projections(session_id)
    return dict(await projection(_request(messages, session_id)))


def test_an_extension_that_does_not_load_leaves_the_others(tmp_path: Path) -> None:
    folder = tmp_path / "extensions"
    folder.mkdir()
    (folder / "good.py").write_text("def extension(vibe): pass\n")
    (folder / "raises.py").write_text("raise SystemExit('stop')\n")
    (folder / "empty.py").write_text("")
    (folder / "Bad-Name.py").write_text("def extension(vibe): pass\n")
    (folder / "_helper.py").write_text("raise RuntimeError('not an extension')\n")
    package = folder / "package"
    package.mkdir()
    (package / "__init__.py").write_text(
        "from .part import NAME\n"
        "from vibe.extensions import Command\n"
        "def extension(vibe):\n"
        "    vibe.register_command(Command(NAME, '', lambda args, session: None))\n"
    )
    (package / "part.py").write_text("NAME = 'hello'\n")

    loaded, problems = load_extensions(folder, tmp_path / "data")

    assert [api.name for api in loaded] == ["good", "package"]
    assert list(loaded[1].commands) == ["hello"]
    assert sorted(Path(issue.file).name for issue in problems) == [
        "Bad-Name.py",
        "empty.py",
        "raises.py",
    ]


@pytest.mark.asyncio
async def test_a_failing_handler_changes_nothing_and_is_told_once(
    tmp_path: Path,
) -> None:
    api = ExtensionAPI("sick", tmp_path)

    @api.on("context")
    def fail(event: ContextEvent, session: SessionContext) -> EditMessages:
        raise KeyError("oops")

    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)

    first = await _project(host, _MESSAGES)
    second = await _project(host, _MESSAGES)

    assert first["edits"] == second["edits"] == []
    assert first["notices"] == ["sick: KeyError: 'oops'"]
    assert second["notices"] == []


@pytest.mark.asyncio
async def test_a_failing_guard_refuses_the_tool_call(tmp_path: Path) -> None:
    api = ExtensionAPI("guard", tmp_path)

    @api.on("tool_call")
    def check(event: ToolCallEvent, session: SessionContext) -> None:
        raise RuntimeError("cannot tell")

    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)
    handler = host.hook_handlers().pre_tool_call["extensions:tool_call"]

    class Hook:
        session_id = "one"

    call = RustRuntimeBuiltinToolCall(
        name="file_system.bash", arguments={"command": "rm"}
    )
    result = await handler(
        RustPreToolCallHookInput(
            tool_call=RustHookToolCall(action_id="a", call_id="c", call=call)
        ),
        Hook(),  # pyright: ignore[reportArgumentType]
    )

    assert isinstance(result.output, RustHookSkip)
    assert "cannot tell" in result.output.reason[0].text  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.asyncio
async def test_saved_entries_follow_a_fork_and_a_rewind(tmp_path: Path) -> None:
    api = ExtensionAPI("notes", tmp_path)
    seen: list[list[object]] = []

    @api.on("context")
    def note(event: ContextEvent, session: SessionContext) -> None:
        session.entries.append({"messages": len(event.messages)})
        seen.append([entry.data["messages"] for entry in session.entries.entries()])

    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)
    longer = [
        *_MESSAGES,
        {"index": 2, "role": "assistant", "text": "hi", "tool_calls": []},
        {"index": 3, "role": "user", "text": "more"},
    ]

    await _project(host, _MESSAGES)
    await _project(host, longer)
    host.copy_state(str(tmp_path), "one", "fork")
    await _project(host, longer, "fork")
    await _project(host, _MESSAGES)

    assert seen == [[2], [2, 4], [2, 4, 4], [2, 2]]


@pytest.mark.asyncio
async def test_a_command_answers_with_what_it_notified(tmp_path: Path) -> None:
    api = ExtensionAPI("greeter", tmp_path)

    async def greet(args: str, session: SessionContext) -> CommandResult:
        session.notify("one moment")
        return CommandResult(text=f"hello {args}", prompt="Say hello.")

    from vibe.extensions import Command

    api.register_command(Command("greet", "Greets", greet))
    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)

    answer = await host.run_command("one", "greet", "Ada")

    assert answer == CommandResult(text="one moment\nhello Ada", prompt="Say hello.")
    assert await host.run_command("one", "unknown", "") is None


def _call(tool: str) -> ToolCall:
    return ToolCall(
        invocation_id=tool,
        tool_call_id=tool,
        turn_id="turn",
        group=EXTENSION_GROUP,
        tool=tool,
    )


@pytest.mark.asyncio
async def test_tools_run_side_by_side_and_learn_that_they_were_cancelled(
    tmp_path: Path,
) -> None:
    api = ExtensionAPI("jobs", tmp_path)
    released = asyncio.Event()
    stopped: list[str] = []
    looked = threading.Event()

    async def wait(call: ToolInvocation, session: SessionContext) -> str:
        await released.wait()
        return "released"

    async def release(call: ToolInvocation, session: SessionContext) -> str:
        released.set()
        return "done"

    async def sleep(call: ToolInvocation, session: SessionContext) -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.append("async")
            raise
        return ""

    def work(call: ToolInvocation, session: SessionContext) -> str:
        if call.cancelled.wait(60):
            stopped.append("thread")
            looked.set()
        return ""

    for tool in (wait, release, sleep, work):
        api.register_tool(Tool(tool.__name__, "", {}, tool, timeout_s=None))
    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)
    run = host.tool_runner("one")

    async with asyncio.timeout(30):
        waiting = asyncio.ensure_future(run(_call("jobs__wait")))
        await asyncio.sleep(0)
        assert await run(_call("jobs__release")) == ToolSucceeded(text="done")
        assert await waiting == ToolSucceeded(text="released")

        interrupted = [
            asyncio.ensure_future(run(_call(f"jobs__{name}")))
            for name in ("sleep", "work")
        ]
        await asyncio.sleep(0.1)
        for task in interrupted:
            task.cancel()
        await asyncio.gather(*interrupted, return_exceptions=True)
        await asyncio.to_thread(looked.wait, 30)

    assert sorted(stopped) == ["async", "thread"]


_COMMAND = """
from vibe.extensions import Command

def extension(vibe):
    vibe.register_command(Command("{name}", "", lambda args, session: None))
"""

_NOTES = """
from vibe.extensions import Tool

def extension(vibe):
    def version(call, session):
        session.entries.append({{"by": "{version}"}}, call_id=call.call_id)
        return "{version} " + str([e.data["by"] for e in session.entries.entries()])
    vibe.register_tool(Tool("version", "", {{}}, version))

    @vibe.on("context")
    def context(event, session):
        pass

    def log(session, what):
        with open(session.cwd / "log.txt", "a") as file:
            file.write("{version} " + what + "\\n")

    vibe.on("session_start")(lambda event, session: log(session, "start"))
    vibe.on("session_end")(lambda event, session: log(session, event.reason))
"""


@pytest.mark.asyncio
async def test_a_reload_replaces_extensions_under_an_open_session(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "extensions"
    folder.mkdir()
    notes, extra = folder / "notes.py", folder / "extra.py"
    notes.write_text(_NOTES.format(version="first"))
    host = ExtensionHost.installed(tmp_path)
    sessions = _Sessions(tmp_path)
    host.serve(sessions.facts)
    run = host.tool_runner("one")
    await _project(host, _MESSAGES)
    first = await run(_call("notes__version"))

    notes.write_text("this is not Python")
    extra.write_text(_NOTES.format(version="extra"))
    await host.reload()
    kept = await run(_call("notes__version"))
    added = await run(_call("extra__version"))
    problems = [issue.message for issue in host.issues]

    notes.write_text(_NOTES.format(version="second"))
    (tmp_path / "config.toml").write_text('[extensions]\ndisabled = ["extra"]\n')
    await host.reload()
    # At once, and not at the next event: it may have work to go on with.
    begun = (tmp_path / "log.txt").read_text()
    second = await run(_call("notes__version"))
    disabled = await run(_call("extra__version"))
    await host.end_session("one")

    assert first == ToolSucceeded(text="first ['first']")
    assert kept == ToolSucceeded(text="first ['first', 'first']")
    assert added == ToolSucceeded(text="extra ['extra']")
    assert len(problems) == 1 and "its earlier version goes on" in problems[0]
    assert second == ToolSucceeded(text="second ['first', 'first', 'second']")
    assert isinstance(disabled, ToolFailed)
    assert host.issues == []
    assert "second start" in begun
    assert sorted((tmp_path / "log.txt").read_text().splitlines()) == [
        "extra reload",
        "extra start",
        "first reload",
        "first start",
        "second closed",
        "second start",
    ]


@pytest.mark.parametrize(
    ("depth", "loaded"), [("0", ["guard", "notes"]), ("1", ["guard"])]
)
def test_a_subagent_goes_without_some_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, depth: str, loaded: list[str]
) -> None:
    folder = tmp_path / "extensions"
    folder.mkdir()
    for name in ("guard", "notes"):
        (folder / f"{name}.py").write_text(_COMMAND.format(name=name))
    (tmp_path / "config.toml").write_text(
        '[extensions]\ndisabled_in_subagents = ["notes"]\n'
    )
    monkeypatch.setenv("VIBE_SUBAGENT_DEPTH", depth)

    host = ExtensionHost.installed(tmp_path)

    assert [command.name for command in host.commands] == loaded

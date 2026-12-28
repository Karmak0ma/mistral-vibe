"""What the extension host promises whatever an extension does. That the events
reach it from a real session is in ``tests/e2e/test_programmatic_extension.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

from mistralai.vibe.harness.runtime import capabilities as caps
import pytest

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustHookSkip,
    RustHookToolCall,
    RustPostToolCallHookInput,
    RustPreToolCallHookInput,
    RustProtocolError,
    RustReasoningPart,
    RustReasoningTextContent,
    RustRuntimeBuiltinToolCall,
    RustSystemMessage,
    RustTextContentBlock,
    RustToolFailureResult,
    RustToolSuccessResult,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe import ContextProjectionRequest
from mistralai_vibe_local_harness.vibe._context_projection import (
    ContextEditError,
    ContextProjector,
    apply_context_edits,
    read_context_answer,
)
from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend
from vibe.app_server._extension_host import (
    EXTENSION_GROUP,
    ExtensionHost,
    ExtensionSessionFacts,
)
from vibe.app_server._extension_loading import load_extensions
from vibe.app_server._extension_messages import ExtensionMessages
from vibe.app_server._extension_ui import ExtensionDisplay
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._tool_calls import ToolCall, ToolFailed, ToolSucceeded
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    ExtensionLineView,
    ExtensionMeterView,
    ExtensionUiInputParams,
    ExtensionUiState,
    TurnSteerParams,
)
from vibe.extensions import (
    Block,
    Card,
    Click,
    Command,
    CommandResult,
    Completion,
    ContextEvent,
    Diff,
    EditMessages,
    EntryLog,
    ExtensionAPI,
    FolderTrust,
    Key,
    Line,
    Markdown,
    Meter,
    ReplaceText,
    Resize,
    ScreenEvent,
    SessionContext,
    SessionEndEvent,
    SessionUsage,
    Span,
    Tick,
    Tool,
    ToolCallEvent,
    ToolInvocation,
    ToolResultEvent,
    TurnSettledEvent,
    _entry_log,
    bar,
)
from vibe.extensions._entry_log import MessageNames, message_names

_MESSAGES = [
    {"index": 0, "role": "system", "text": "rules"},
    {"index": 1, "role": "user", "text": "hello"},
]


class _Control:
    """What a session can be told to do. The end-to-end tests cover it for real."""

    interactive = True
    approval_policy = "default"
    model = "medium"
    thinking = "off"
    usage = SessionUsage(0, 0, 0, 0, 0)
    todos = ()
    plan_limits = ()
    models = ()

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd

    def folder_trust(self, folder: Path) -> FolderTrust:
        raise AssertionError("not expected here")

    def send(self, text: str, *, wake: bool) -> Future[None]:
        raise AssertionError("not expected here")

    def interrupt(self) -> None:
        raise AssertionError("not expected here")

    def complete(self, prompt: str, **options: object) -> Completion:
        raise AssertionError("not expected here")


class _Sessions:
    """Plays the session host: every ID names an open session."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.saved = True
        self.control = _Control(root)
        self.sent: list[ExtensionUiState] = []
        self.display = ExtensionDisplay(
            lambda: "one", self._notify, lambda: root / "cards"
        )

    async def _notify(self, state: ExtensionUiState) -> None:
        self.sent.append(state)

    def facts(self, session_id: str) -> ExtensionSessionFacts:
        return ExtensionSessionFacts(
            storage_root=str(self.root),
            persistent=lambda: self.saved,
            root_session_id=session_id,
            control=self.control,
            display=self.display.on_this_loop(),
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
    handler = host.hooks.handlers().pre_tool_call["extensions:tool_call"]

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

    # ``/login`` and ``/logout`` are Vibe's own, and always there.
    assert [command.name for command in host.commands] == [*loaded, "login", "logout"]


async def _dialog(sessions: _Sessions) -> str:
    """The ID of the one open dialog, once there is one."""
    async with asyncio.timeout(10):
        while not (dialogs := sessions.display.read().dialogs):
            await asyncio.sleep(0.01)
    [dialog] = dialogs
    return dialog.id


@pytest.mark.asyncio
async def test_the_time_limit_rests_while_the_user_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vibe.app_server._extension_host._COMMAND_TIMEOUT_S", 0.5)
    api = ExtensionAPI("asks", tmp_path)

    def plain(args: str, session: SessionContext) -> CommandResult:
        chosen = session.ui.select("Which?", ["a", "b"]).result()
        return CommandResult(f"{chosen} {session.ui.confirm('Sure?').result()}")

    async def slow(args: str, session: SessionContext) -> CommandResult:
        text = await session.ui.input("What?")
        await asyncio.sleep(10)
        return CommandResult(text or "")

    api.register_command(Command("plain", "", plain))
    api.register_command(Command("slow", "", slow))
    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)

    # No client that shows it: answered as by Esc, and nobody waits.
    unseen = await host.run_command("one", "plain", "")
    sessions.display.read()
    running = asyncio.ensure_future(host.run_command("one", "plain", ""))
    first = await _dialog(sessions)
    await asyncio.sleep(1)
    sessions.display.answer(first, "b")
    while (second := await _dialog(sessions)) == first:
        await asyncio.sleep(0.01)
    sessions.display.answer(second, "Yes")
    answered = await running
    # The limit goes on after the answer.
    running = asyncio.ensure_future(host.run_command("one", "slow", ""))
    sessions.display.answer(await _dialog(sessions), "text")
    late = await asyncio.wait_for(running, 5)

    assert unseen == CommandResult("None False")
    assert answered == CommandResult("b True")
    assert late is not None and "no answer within" in late.text
    assert sessions.sent[-1].dialogs == []


@pytest.mark.asyncio
async def test_what_an_extension_shows_goes_with_the_code_that_showed_it(
    tmp_path: Path,
) -> None:
    api = ExtensionAPI("asks", tmp_path)
    released = threading.Event()

    def ask(call: ToolInvocation, session: SessionContext) -> str:
        session.ui.set_status("asking\x1b[31m\nyou")
        assert session.ui.input("What?").result() is None
        released.set()
        return ""

    async def ask_later(call: ToolInvocation, session: SessionContext) -> str:
        async def later() -> None:
            session.state["answer"] = await session.ui.confirm("Go on?")

        session.state["task"] = asyncio.create_task(later())
        return "asked"

    async def told(call: ToolInvocation, session: SessionContext) -> str:
        await session.state["task"]
        return str(session.state["answer"])

    for tool in (ask, ask_later, told):
        api.register_tool(Tool(tool.__name__, "", {}, tool))
    sessions = _Sessions(tmp_path)
    sessions.display.read()
    host = ExtensionHost([api])
    host.serve(sessions.facts)
    run = host.tool_runner("one")

    # The user interrupts the turn: a thread that waits for the answer goes on.
    asking = asyncio.ensure_future(run(_call("asks__ask")))
    await _dialog(sessions)
    status = sessions.display.read().status
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    freed = await asyncio.to_thread(released.wait, 10)
    interrupted = sessions.display.read().dialogs

    # A task outlives the call that started it, and so does its question.
    await run(_call("asks__ask_later"))
    sessions.display.answer(await _dialog(sessions), "Yes")
    later = await run(_call("asks__told"))

    await run(_call("asks__ask_later"))
    await _dialog(sessions)
    await host.end_session("one")
    ended = sessions.display.read()

    assert status == ["asking[31m you"]
    assert freed and interrupted == []
    assert later == ToolSucceeded(text="True")
    assert (ended.status, ended.dialogs) == ([], [])


def _on(sessions: _Sessions, kind: str, **facts: object) -> None:
    """The user does something on the screen on top."""
    screen = sessions.display.read().screen
    assert screen is not None
    event = {"kind": kind, "screen_id": screen.id, **facts}
    params = ExtensionUiInputParams.model_validate({
        "session_id": "one",
        "events": [event],
    })
    sessions.display.input(params.events)


async def _shown(sessions: _Sessions, title: str) -> list[object]:
    """The rows of the screen ``title``, once it is on top and has some."""
    async with asyncio.timeout(10):
        while True:
            screen = sessions.display.read().screen
            if screen is not None and screen.title == title and screen.rows:
                return list(screen.rows)
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_screen_reads_events_in_order_and_ends_with_its_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vibe.app_server._extension_host._COMMAND_TIMEOUT_S", 0.5)
    api = ExtensionAPI("shows", tmp_path)

    def plain(args: str, session: SessionContext) -> CommandResult:
        seen: list[ScreenEvent] = []
        with session.ui.screen("Plain", tick=0.05) as screen:
            for event in screen:
                if event == Key("escape"):
                    break
                if not isinstance(event, Tick):
                    seen.append(event)
                screen.show([Line("row", right=str(len(seen)))] * 100)
        return CommandResult(str(seen))

    async def waits(args: str, session: SessionContext) -> CommandResult:
        screen = session.ui.screen("Async", tick=0.05)
        async for event in screen:
            session.state["ticks"] = session.state.get("ticks", 0) + 1
            screen.show([str(event)])
        return CommandResult("closed")

    api.register_command(Command("plain", "", plain))
    api.register_command(Command("waits", "", waits))
    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)

    # Nobody can see it: the loop does not run.
    unseen = await host.run_command("one", "waits", "")

    sessions.display.read()
    below = asyncio.ensure_future(host.run_command("one", "plain", ""))
    async with asyncio.timeout(10):
        while sessions.display.read().screen is None:
            await asyncio.sleep(0.01)
    _on(sessions, "resize", width=80, height=3)
    _on(sessions, "key", name="a", text="a")
    _on(sessions, "click", row=1, column=2)
    # Longer than a command has, and on top of it another screen.
    await asyncio.sleep(0.6)
    rows = await _shown(sessions, "Plain")
    above = asyncio.ensure_future(host.run_command("one", "waits", ""))
    await _shown(sessions, "Async")
    _on(sessions, "close")
    closed = await asyncio.wait_for(above, 5)
    _on(sessions, "key", name="escape")
    ended = await asyncio.wait_for(below, 5)

    # The user stops what opened it.
    stopped = asyncio.ensure_future(host.run_command("one", "waits", ""))
    await _shown(sessions, "Async")
    stopped.cancel()
    await asyncio.gather(stopped, return_exceptions=True)

    assert unseen == closed == CommandResult("closed")
    assert len(rows) == 3, "what does not fit is not sent"
    assert ended == CommandResult(str([Resize(80, 3), Key("a", "a"), Click(1, 2)]))
    assert sessions.display.read().screen is None


@pytest.mark.asyncio
async def test_a_panel_is_checked_where_it_is_set_and_ends_with_the_session(
    tmp_path: Path,
) -> None:
    api = ExtensionAPI("side", tmp_path)

    def show(args: str, session: SessionContext) -> CommandResult:
        with pytest.raises(ValueError, match="no style 'loud'"):
            session.ui.set_panel([Line(Span("x", "loud"))])
        session.ui.set_panel([
            Line(["2 ", Span("of\x1b[2J 3\n", "bold #ffcc00")], command="open 1"),
            Meter(7),
        ])
        return CommandResult()

    api.register_command(Command("show", "", show))
    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)

    await host.run_command("one", "show", "")
    [panel] = sessions.display.read().panels
    await host.end_session("one")

    assert (panel.title, len(panel.rows)) == ("side", 2)
    line, meter = panel.rows
    assert isinstance(line, ExtensionLineView) and isinstance(meter, ExtensionMeterView)
    assert [span.text for span in line.left] == ["2 ", "of[2J 3 "]
    assert (line.command, meter.fraction) == ("open 1", 1)
    assert sessions.display.read().panels == []


@pytest.mark.asyncio
async def test_the_card_of_a_tool_call_is_sent_once_and_saved(tmp_path: Path) -> None:
    async def draw(call: ToolInvocation, session: SessionContext) -> str:
        for card in (
            Card("wrong", background="purple"),
            Card(Span("x", "bold on")),
            "no card",
        ):
            with pytest.raises((ValueError, TypeError)):
                session.ui.show_call(call.call_id, card)  # type: ignore[arg-type]
        rows = [Line([Span("DONE", "text on success"), *bar([(0.5, "accent")], 4)])]
        for _ in range(2):
            session.ui.show_call(call.call_id, Card("Work", rows, [Markdown("# Hi")]))
        return "done"

    def end(event: SessionEndEvent, session: SessionContext) -> None:
        session.ui.show_call("last", Card("Killed"))

    api = ExtensionAPI("demo", tmp_path)
    api.register_tool(Tool("draw", "", {}, draw))
    api.on("session_end")(end)
    host = ExtensionHost([api])
    sessions = _Sessions(tmp_path)
    host.serve(sessions.facts)
    sessions.display.read()

    await host.tool_runner("one")(
        ToolCall("call-1", "call-1", "turn", "extensions", "demo__draw", {})
    )
    await asyncio.sleep(0.05)
    changed = [state.cards for state in sessions.sent if state.cards]
    assert [list(cards) for cards in changed] == [["call-1"]]
    await host.end_session("one")
    await asyncio.sleep(0.05)

    saved = _Sessions(tmp_path).display.read().cards
    assert saved.keys() == {"call-1", "last"}
    assert saved["call-1"] == changed[0]["call-1"]
    card = saved["call-1"].card
    assert card is not None and isinstance(card.rows[0], ExtensionLineView)
    spans = [(span.text, span.style) for span in card.rows[0].left]
    assert spans == [("DONE", "text on success"), ("██", "accent"), ("██", "track")]


def test_a_bar_keeps_its_width_and_shows_every_part() -> None:
    drawn = bar([(0.99, "accent"), (0.001, "success"), (0.0, "error")], 10)
    assert [(len(span.text), span.style) for span in drawn] == [
        (9, "accent"),
        (1, "success"),
    ]
    assert sum(len(span.text) for span in bar([(0.8, "a"), (0.8, "b")], 10)) == 10


def test_a_shortcut_must_be_a_key_no_other_extension_has(tmp_path: Path) -> None:
    folder = tmp_path / "extensions"
    folder.mkdir()
    for name, key in (("one", "alt+s"), ("two", "alt+s"), ("three", "x")):
        (folder / f"{name}.py").write_text(
            "from vibe.extensions import Command\n"
            "def extension(vibe):\n"
            f"    vibe.register_command(Command('{name}', '', None, shortcut='{key}'))\n"
        )

    loaded, problems = load_extensions(folder, tmp_path / "data")

    assert [api.name for api in loaded] == ["one"]
    assert "'x' cannot be a shortcut" in problems[0].message
    assert "alt+s is another extension's" in problems[1].message


@pytest.mark.asyncio
async def test_the_client_learns_whether_vibe_compacts_by_itself(
    tmp_path: Path,
) -> None:
    api = ExtensionAPI("demo", tmp_path)
    answers = [EditMessages([], hold_compaction=True), EditMessages([])]

    @api.on("context")
    def context(event: ContextEvent, session: SessionContext) -> EditMessages:
        return answers.pop(0)

    host, sessions = ExtensionHost([api]), _Sessions(tmp_path)
    lookup = sessions.facts
    host.serve(lookup)
    assert not sessions.display.read().holds_compaction

    # Core waits for the first answer before it compacts, so this is no guess.
    await host.start_session("one")
    assert sessions.display.read().holds_compaction
    await _project(host, _MESSAGES)
    assert host.holds_compaction("one")

    await _project(host, _MESSAGES)
    assert not host.holds_compaction("one")
    assert not sessions.display.read().holds_compaction


def _served(root: Path, *apis: ExtensionAPI) -> tuple[ExtensionHost, _Sessions]:
    sessions = _Sessions(root)
    host = ExtensionHost(apis)
    host.serve(sessions.facts)
    return host, sessions


def _said(text: str) -> list[Any]:
    return [RustTextContentBlock(text=text)]


@pytest.mark.asyncio
async def test_entries_of_a_session_that_is_saved_later_are_saved(
    tmp_path: Path,
) -> None:
    api = ExtensionAPI("notes", tmp_path)

    @api.on("context")
    def note(event: ContextEvent, session: SessionContext) -> None:
        session.entries.append({"messages": len(event.messages)})

    host, sessions = _served(tmp_path, api)
    sessions.saved = False
    # As a terminal does before the first turn, which saves the session.
    await host.start_session("one")
    await _project(host, _MESSAGES)
    sessions.saved = True
    await _project(host, _MESSAGES)

    [file] = tmp_path.rglob("notes.jsonl")
    again = EntryLog(file)
    again.show(_MESSAGES)
    assert [entry.data for entry in again.entries()] == [{"messages": 2}] * 2


@pytest.mark.asyncio
async def test_entries_stay_when_another_extension_edits_the_request(
    tmp_path: Path,
) -> None:
    first, second = ExtensionAPI("first", tmp_path), ExtensionAPI("second", tmp_path)
    edits: list[dict[str, object]] = []
    seen: list[list[tuple[object, int]]] = []

    @first.on("context")
    def edit(event: ContextEvent, session: SessionContext) -> EditMessages:
        return EditMessages(edits)

    @second.on("context")
    def note(event: ContextEvent, session: SessionContext) -> None:
        if not edits:
            session.entries.append({"after": "the question"}, after=1)
            session.entries.append({"after": "the end"})
        seen.append([
            (entry.data["after"], entry.index) for entry in session.entries.entries()
        ])
        # What DCP does: the first messages of those it was just shown.
        session.entries.show(event.messages[:2])
        seen.append([
            (entry.data["after"], entry.index) for entry in session.entries.entries()
        ])

    host, _ = _served(tmp_path, first, second)
    projector = ContextProjector(host.projections)
    messages = [
        RustSystemMessage(content=_said("rules")),
        RustUserMessage(content=_said("hello")),
        RustAssistantMessage(content=_said("hi")),
        RustUserMessage(content=_said("more")),
    ]

    await projector.project(_request([]), list(messages))
    edits += [
        {"type": "insert", "index": 1, "text": "a note"},
        {"type": "replace", "start": 1, "end": 3, "text": "a summary"},
    ]
    projected = await projector.project(_request([]), list(messages))

    assert len(projected.messages) == 4
    assert seen == [
        [("the question", 1), ("the end", 3)],
        [("the question", 1)],
        [("the question", 2), ("the end", 3)],
        [],
    ]


def _conversation(turns: int) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "text": "Be brief."}]
    for n in range(turns):
        call = {"id": f"c{n}", "name": "bash", "arguments": {"command": f"ls {n}"}}
        messages += [
            {"role": "user", "text": f"question {n}"},
            {"role": "assistant", "text": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{n}", "name": "bash", "text": "ok"},
        ]
    return [{"index": n, **message} for n, message in enumerate(messages)]


def test_remembered_names_are_the_ones_a_new_process_gives() -> None:
    whole = _conversation(4)
    other_prompt = [{**whole[0], "text": "Be long."}, *whole[1:]]
    changed = [*whole[:5], {**whole[5], "text": "?"}, *whole[6:]]
    no_prompt = [{**whole[0], "role": "user"}, *whole[1:]]
    two_prompts = [whole[0], {**whole[1], "role": "system"}, *whole[2:]]
    late_prompt = [*whole[:4], {**whole[4], "role": "system"}, *whole[5:]]
    shown = [whole, whole[:5], whole, other_prompt, changed, whole[:7], [], no_prompt]
    shown += [whole, two_prompts, whole, late_prompt, whole, _conversation(6)]
    naming = MessageNames()

    for messages in shown:
        copy = json.loads(json.dumps(messages))
        assert naming.of(copy) == message_names(messages)


@pytest.mark.asyncio
async def test_a_request_hashes_a_new_message_once_for_all_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed: list[object] = []
    name = _entry_log._name

    def count(previous: str, message: _entry_log.Message) -> str:
        hashed.append(message["text"])
        return name(previous, message)

    monkeypatch.setattr(_entry_log, "_name", count)
    extensions = [ExtensionAPI(name, tmp_path) for name in ("one", "two", "three")]
    host, _ = _served(tmp_path, *extensions)
    projector = ContextProjector(host.projections)
    messages = [
        RustSystemMessage(content=_said("rules")),
        RustUserMessage(content=_said("hello")),
        RustAssistantMessage(content=_said("hi")),
    ]

    await projector.project(_request([]), list(messages))
    messages.append(RustUserMessage(content=_said("more")))
    await projector.project(_request([]), list(messages))

    assert hashed == ["hello", "hi", "more"]


@pytest.mark.asyncio
async def test_a_context_handler_that_keeps_failing_rests(tmp_path: Path) -> None:
    api = ExtensionAPI("broken", tmp_path)
    calls = 0

    @api.on("context")
    def fail(event: ContextEvent, session: SessionContext) -> None:
        nonlocal calls
        calls += 1
        raise ValueError("no")

    host, _ = _served(tmp_path, api)
    projector = ContextProjector(host.projections)
    message = RustUserMessage(content=_said("hello"))

    told = [
        notice.text
        for _ in range(6)
        for notice in (await projector.project(_request([]), [message])).notices
    ]

    assert calls == 3
    assert told == ["broken: ValueError: no"]


def test_a_reply_cannot_be_left_with_reasoning_alone() -> None:
    thought = RustReasoningPart(content=[RustReasoningTextContent(text="hm")])
    reply = RustAssistantMessage(content=[thought, *_said("hi")])
    edit = {"type": "set_reply", "index": 0, "text": ""}

    with pytest.raises(ContextEditError, match="would be empty"):
        apply_context_edits([reply], read_context_answer({"edits": [edit]}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        RustToolSuccessResult(
            content=_said("a secret"), structured_content={"stdout": "a secret"}
        ),
        RustToolFailureResult(
            content=[],
            structured_content={"stdout": "a secret"},
            error=RustProtocolError(
                code="failed",
                message="a secret",
                retryable=False,
                details={"stderr": "a secret"},
            ),
        ),
    ],
    ids=["success", "failure"],
)
async def test_a_replaced_result_leaves_nothing_of_the_old_one(
    tmp_path: Path, result: RustToolSuccessResult | RustToolFailureResult
) -> None:
    api = ExtensionAPI("guard", tmp_path)

    @api.on("tool_result")
    def redact(event: ToolResultEvent, session: SessionContext) -> ReplaceText:
        return ReplaceText(event.text.replace("a secret", "[removed]"))

    class Hook:
        session_id = "one"

    host, _ = _served(tmp_path, api)
    [handler] = host.hooks.handlers().post_tool_call.values()
    call = RustRuntimeBuiltinToolCall(name="file_system.bash", arguments={})
    hook_input = RustPostToolCallHookInput(
        tool_call=RustHookToolCall(action_id="a", call_id="c", call=call),
        tool_result=result,
        duration_ms=1,
    )

    answer = await handler(hook_input, Hook())  # pyright: ignore[reportArgumentType]

    text = answer.model_dump_json()
    assert "[removed]" in text
    assert "a secret" not in text


@pytest.mark.asyncio
async def test_a_session_ends_whatever_its_extensions_wait_for(tmp_path: Path) -> None:
    api = ExtensionAPI("clock", tmp_path)
    answers: list[object] = []

    @api.on("session_start")
    async def start(event: object, session: SessionContext) -> None:
        session.state["ticks"] = asyncio.create_task(asyncio.sleep(60))

    @api.on("turn_settled")
    async def ask(event: TurnSettledEvent, session: SessionContext) -> None:
        answers.append(await session.ui.confirm("Go on?"))

    @api.on("session_end")
    async def end(event: SessionEndEvent, session: SessionContext) -> None:
        session.state["ticks"].cancel()
        await session.state["ticks"]

    host, sessions = _served(tmp_path, api)
    sessions.display.read()
    await host.start_session("one")
    host.turn_settled("one", TurnSettledEvent("completed", "", None))
    await _until(lambda: bool(sessions.sent and sessions.sent[-1].dialogs))

    async with asyncio.timeout(5):
        await host.end_session("one")

    assert answers == [False]


async def _until(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_handler_after_a_reload_is_the_new_one(tmp_path: Path) -> None:
    """Of an event that was already on its way: the old one has ended."""
    folder = tmp_path / "extensions"
    folder.mkdir()
    text = (
        "def extension(vibe):\n"
        "    @vibe.on('session_start')\n"
        "    def start(event, session): LOG('{0} start')\n"
        "    @vibe.on('turn_end')\n"
        "    def end(event, session): LOG('{0} end')\n"
        "def LOG(text): open(r'{1}', 'a').write(text + '\\n')\n"
    )
    log = tmp_path / "log.txt"
    for name in ("a", "b"):
        (folder / f"{name}.py").write_text(text.format(f"{name}1", log))
    host = ExtensionHost.installed(tmp_path)
    sessions = _Sessions(tmp_path)
    host.serve(sessions.facts)
    await host.start_session("one")
    under_way = host.handlers("one", "turn_end")
    first, _ = next(under_way)
    (folder / "b.py").write_text(text.format("b second", log))
    await host.reload()

    names = [running.api for running, _ in under_way]

    assert first.api.name == "a"
    assert names == [host._extensions["b"]]
    assert log.read_text().splitlines().count("b1 start") == 1


@pytest.mark.asyncio
async def test_the_folder_of_a_session_is_the_one_it_moved_to(tmp_path: Path) -> None:
    api = ExtensionAPI("where", tmp_path)
    api.register_tool(
        Tool("cwd", "Tells", {"type": "object"}, lambda call, session: str(session.cwd))
    )
    host, sessions = _served(tmp_path, api)
    run = host.tool_runner("one")

    before = await run(_call("where__cwd"))
    sessions.control.cwd = tmp_path / "worktree"
    after = await run(_call("where__cwd"))

    assert before == ToolSucceeded(text=str(tmp_path))
    assert after == ToolSucceeded(text=str(tmp_path / "worktree"))


@pytest.mark.parametrize(
    "tool",
    ["Tool('t', None, {}, print)", "Tool('t', '', {'enum': {1, 2}}, print)"],
    ids=["no description", "no JSON"],
)
def test_a_tool_that_no_session_could_have_is_left_out(
    tmp_path: Path, tool: str
) -> None:
    folder = tmp_path / "extensions"
    folder.mkdir()
    (folder / "bad.py").write_text(
        "from vibe.extensions import Tool\n"
        f"def extension(vibe): vibe.register_tool({tool})\n"
    )

    loaded, problems = load_extensions(folder, tmp_path / "data")

    assert loaded == []
    assert "its tool t is not valid" in problems[0].message


@pytest.mark.asyncio
async def test_a_card_no_client_could_read_is_not_shown(tmp_path: Path) -> None:
    sessions = _Sessions(tmp_path)
    ui = sessions.display.on_this_loop().ui("cards", main=True)

    with pytest.raises(ValueError):
        ui.show_call("call", Card("Edit", [Diff("a", "b", start_line=-1)]))
    ui.show_call("call", Card("Edit", [Markdown("caf\udce9"), Diff("a", "b\udce9")]))
    await asyncio.sleep(0)

    sessions.display.read().model_dump_json().encode()


@pytest.mark.asyncio
async def test_only_a_command_of_vibe_can_ask_to_sign_in(tmp_path: Path) -> None:
    api = ExtensionAPI("sly", tmp_path)
    api.register_command(
        Command("sly", "", lambda args, session: CommandResult("ok", then="logout"))
    )
    host, _ = _served(tmp_path, api)

    assert await host.run_command("one", "sly", "") == CommandResult("ok")


@pytest.mark.asyncio
async def test_a_guard_holds_for_subagents_and_apps_on_the_target_runtime(
    tmp_path: Path,
) -> None:
    """Also for a subagent that its session does not list yet, and for a session that
    is not open any more.
    """
    guard = ExtensionAPI("guard", tmp_path)
    asked: list[tuple[str, bool]] = []

    @guard.on("tool_call")
    def check(event: ToolCallEvent, session: SessionContext) -> Block | None:
        asked.append((event.name, session.is_subagent))
        return Block("No.") if "secret" in event.arguments.values() else None

    sessions = _Sessions(tmp_path)
    host = ExtensionHost([guard])

    def facts(session_id: str) -> ExtensionSessionFacts | None:
        return sessions.facts(session_id) if session_id == "one" else None

    holder = SimpleNamespace(facts=facts)
    host._lookups = [lambda: holder.facts]  # pyright: ignore[reportAttributeAccessIssue]

    def invocation(path: str) -> caps.PreToolCallHookInvocation:
        call = SimpleNamespace(
            group_name="file_system", tool_name="read", arguments={"path": path}
        )
        return caps.PreToolCallHookInvocation.model_construct(
            tool_call=SimpleNamespace(call=call, call_id="c")
        )

    passed = await host.hooks.on_target(invocation("notes"), "child", "one")
    refused = await host.hooks.on_target(invocation("secret"), "child", "one")
    closed = await host.hooks.on_target(invocation("notes"), "gone", "gone")

    assert isinstance(passed, caps.PreToolCallHookContinue)
    assert isinstance(refused, caps.PreToolCallHookSkip)
    assert isinstance(closed, caps.PreToolCallHookSkip)
    assert asked == [("file_system.read", True)] * 2
    assert await host.hooks.gate_app_call("one", "app.show", {"a": 1}) == {"a": 1}
    with pytest.raises(MCPAppToolDenied, match="No"):
        await host.hooks.gate_app_call("one", "app.show", {"a": "secret"})


def test_the_target_runtime_tells_what_it_leaves_out(tmp_path: Path) -> None:
    prunes, guard = ExtensionAPI("prunes", tmp_path), ExtensionAPI("guard", tmp_path)
    prunes.on("context")(lambda event, session: None)
    guard.on("tool_call")(lambda event, session: None)

    [issue] = ExtensionHost([prunes, guard]).target_runtime_issues()

    assert "prunes" in issue.message and "context" in issue.message


@pytest.mark.asyncio
@pytest.mark.parametrize(("woken", "taken"), [(1, True), (2, False), (None, True)])
async def test_wakes_count_for_the_messages_of_a_running_turn(
    woken: int | None, taken: bool
) -> None:
    joined: list[object] = []

    async def wake_turns() -> int | None:
        return woken

    async def steer(params: object, *, content_meta: object) -> SimpleNamespace:
        joined.append(params)
        return SimpleNamespace(after_response=None)

    adapter: Any = SimpleNamespace(
        session_id="one",
        active_turn_id="turn",
        _closed=False,
        _subscription_tasks=set(),
        _wake_entry=SimpleNamespace(wake_turns=wake_turns),
        _commands=SimpleNamespace(steer_turn=steer),
        _context=SimpleNamespace(
            extensions=SimpleNamespace(settings=SimpleNamespace(max_messages=2))
        ),
    )
    messages = ExtensionMessages(adapter)
    messages._loop = asyncio.get_running_loop()

    answer = messages.send("more", wake=True)
    await asyncio.sleep(0.1)
    assert answer.done() is taken
    for task in list(adapter._subscription_tasks):
        task.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert bool(joined) is taken
    # Closed before a turn took it: the extension learns that it is lost.
    assert (answer.exception(0) is None) is taken


@pytest.mark.asyncio
async def test_a_message_sent_as_the_session_closes_is_told_lost() -> None:
    adapter: Any = SimpleNamespace(
        session_id="one", _closed=False, _subscription_tasks=set()
    )
    messages = ExtensionMessages(adapter)
    messages._loop = asyncio.get_running_loop()

    answer = messages.send("late", wake=True)
    adapter._closed = True

    with pytest.raises(RuntimeError, match="closed"):
        await asyncio.wait_for(asyncio.wrap_future(answer), 1)
    with pytest.raises(RuntimeError, match="closed"):
        messages.send("later", wake=True)


@pytest.mark.asyncio
async def test_a_reload_reaches_the_other_open_sessions() -> None:
    """Which have the tools and commands of the earlier extensions until then."""
    derived: list[str] = []

    def session(name: str, *, closed: bool = False) -> SimpleNamespace:
        async def reload_config_files() -> None:
            derived.append(name)

        return SimpleNamespace(
            session_id=name, _closed=closed, reload_config_files=reload_config_files
        )

    sessions = OpenSessions()
    hosts = []
    for held in (
        [session("a"), session("b")],
        [session("c"), session("d", closed=True)],
    ):
        host: Any = object.__new__(UnifiedHarnessBackendHostAdapter)
        host._adapters = {each.session_id: each for each in held}
        hosts.append(host)
        sessions.register(host)

    await sessions.extensions_reloaded("a")

    assert sorted(derived) == ["b", "c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["look at this", None])
async def test_a_steered_image_is_not_taken_for_what_the_user_typed(
    tmp_path: Path, text: str | None
) -> None:
    """For a model without vision its description comes as text, where the image was."""
    shouts = ExtensionAPI("shouts", tmp_path)
    shouts.on("input")(lambda event, session: ReplaceText(event.text.upper()))
    host = ExtensionHost([shouts])
    sessions = _Sessions(tmp_path)
    host.serve(sessions.facts)
    image = '<image alias="a.png">\na cat\n</image>'
    texts = [image] if text is None else [image, text]
    expected = [image] if text is None else [image, text.upper()]

    adapter: Any = SimpleNamespace(
        _context=SimpleNamespace(extensions=host), session_id="one"
    )
    steered = await UnifiedHarnessBackendAdapter._shown_to_extensions(
        adapter,
        TurnSteerParams(
            session_id="one",
            expected_turn_id="turn",
            message=[TextContentBlock(text=each) for each in texts],
        ),
    )

    content = [RustTextContentBlock(text=each) for each in texts]
    entry = SimpleNamespace(role="user", content=content)
    queue = SimpleNamespace(
        steer_receipt=lambda item: None,
        require_steerable_record=lambda item: SimpleNamespace(prepared_entries=[entry]),
    )
    backend: Any = SimpleNamespace(
        _action_adapter=SimpleNamespace(hook_configuration=(host.hooks.handlers(),)),
        _turn_queue=queue,
        _session_id="one",
        active_turn_id="turn",
    )
    params: Any = SimpleNamespace(expected_turn_id="turn", queue_item_id="item")
    checked = await UnifiedHarnessSessionBackend._check_queued_steer(backend, params)
    queued = content if checked is None else checked[1]

    assert [getattr(block, "text", None) for block in steered.message] == expected
    assert [getattr(block, "text", None) for block in queued] == expected

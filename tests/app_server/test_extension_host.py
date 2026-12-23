"""What the extension host promises whatever an extension does. That the events
reach it from a real session is in ``tests/e2e/test_programmatic_extension.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustHookSkip,
    RustHookToolCall,
    RustPreToolCallHookInput,
    RustRuntimeBuiltinToolCall,
)
from mistralai_vibe_local_harness.vibe import ContextProjectionRequest
from vibe.app_server._extension_host import (
    ExtensionHost,
    ExtensionSessionFacts,
    load_extensions,
)
from vibe.extensions import (
    CommandResult,
    ContextEvent,
    EditMessages,
    ExtensionAPI,
    SessionContext,
    ToolCallEvent,
)

_MESSAGES = [
    {"index": 0, "role": "system", "text": "rules"},
    {"index": 1, "role": "user", "text": "hello"},
]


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

    assert first == {"edits": [], "notices": ["sick: KeyError: 'oops'"]}
    assert second == {"edits": [], "notices": []}


@pytest.mark.asyncio
async def test_a_failing_guard_refuses_the_tool_call(tmp_path: Path) -> None:
    api = ExtensionAPI("guard", tmp_path)

    @api.on("tool_call")
    def check(event: ToolCallEvent, session: SessionContext) -> None:
        raise RuntimeError("cannot tell")

    sessions = _Sessions(tmp_path)
    host = ExtensionHost([api])
    host.serve(sessions.facts)
    handler = host.hook_handlers().pre_tool_call["extension:guard:tool_call"]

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

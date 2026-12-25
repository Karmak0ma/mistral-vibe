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
from vibe.app_server._extension_ui import ExtensionDisplay
from vibe.app_server._tool_calls import ToolCall, ToolFailed, ToolSucceeded
from vibe.app_server.protocol import (
    ExtensionLineView,
    ExtensionMeterView,
    ExtensionUiInputParams,
    ExtensionUiState,
)
from vibe.extensions import (
    Card,
    Click,
    Command,
    CommandResult,
    ContextEvent,
    EditMessages,
    ExtensionAPI,
    FolderTrust,
    Key,
    Line,
    Markdown,
    Meter,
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
    bar,
)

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

    def folder_trust(self, folder: Path) -> FolderTrust:
        raise AssertionError("not expected here")

    def send(self, text: str, *, wake: bool) -> None:
        raise AssertionError("not expected here")

    def interrupt(self) -> None:
        raise AssertionError("not expected here")


class _Sessions:
    """Plays the session host: every ID names an open session."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sent: list[ExtensionUiState] = []
        self.display = ExtensionDisplay(
            lambda: "one", self._notify, lambda: root / "cards"
        )

    async def _notify(self, state: ExtensionUiState) -> None:
        self.sent.append(state)

    def facts(self, session_id: str) -> ExtensionSessionFacts:
        return ExtensionSessionFacts(
            storage_root=str(self.root),
            persistent=True,
            cwd=self.root,
            root_session_id=session_id,
            control=_Control(),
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

"""What a Python extension does to a session of the terminal UI: messages,
interruptions, and hearing how each turn ended.

One session for the whole story, because each step starts from the state the one
before it left: idle, running, stopped by the extension, stopped by the user.
"""

from __future__ import annotations

import os
from pathlib import Path
import time

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import (
    SpawnedVibeProcessFixture,
    drain_child_output,
    run_vibe_headless,
    wait_for_rendered_text,
    wait_for_session_ready,
    write_e2e_config,
)
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

_MAX_MESSAGES = 4
# Enter in an empty prompt sends the oldest queued message to the running turn.
_STEER = "\r"

_EXTENSION = """
import asyncio
import json
from vibe.extensions import Block, Command, CommandResult, ReplaceText, Tool

def extension(vibe):
    vibe.replaces_subagents = True

    def log(session, *parts):
        with open(session.cwd / "log.txt", "a") as file:
            file.write(json.dumps(parts) + "\\n")

    @vibe.on("turn_settled")
    def settled(event, session):
        log(session, event.outcome, event.text)
        if session.state.get("endless"):
            session.send("and again")

    @vibe.on("input")
    def on_input(event, session):
        if event.joins_turn:
            log(session, "joins", event.text)
        if event.joins_turn and "never" in event.text:
            return Block("Not now.")
        if "colour" in event.text:
            return ReplaceText(event.text.replace("colour", "color"))

    async def hold(call, session):
        log(session, "holding", "")
        while not (session.cwd / "go").exists():
            await asyncio.sleep(0.05)

    async def wait(call, session):
        log(session, "waiting", "")
        await asyncio.sleep(120)

    def tell(call, session):
        session.send("news for the running turn")
        return "told"

    vibe.register_tool(Tool("hold", "Holds.", {"type": "object"}, hold))
    vibe.register_tool(Tool("wait", "Waits.", {"type": "object"}, wait))
    vibe.register_tool(Tool("tell", "Tells.", {"type": "object"}, tell))

    def command(name, act):
        def run(args, session):
            act(session)
            return CommandResult(f"ran {name}")
        vibe.register_command(Command(name, name, run))

    def restart(session):
        session.interrupt()
        session.send("start over")

    command("wake", lambda session: session.send("woken up"))
    command("leave", lambda session: session.send("left behind", wake=False))
    command("restart", restart)
    command("endless", lambda session: (
        session.state.update(endless=True), session.send("first of many")))
    command("facts", lambda session: log(
        session, "facts", session.interactive, session.approval_policy, session.model,
        [session.folder_trust(session.cwd / name) for name in ("ours", "yours", "no")]))
"""


def _content(message: object) -> str:
    return str(message.get("content", "")) if isinstance(message, dict) else ""


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    messages = payload.get("messages", [])
    asked = next((m for m in reversed(messages) if m.get("role") == "user"), {})
    last = messages[-1] if messages else {}
    for word in ("wait", "tell", "hold"):
        if f"please {word}" in _content(asked) and last.get("role") == "user":
            return single_tool_call_chunks(
                call_id=f"call_{request_index}", tool_name=f"demo__{word}", arguments={}
            )
    return assistant_text_chunks(f"Reply to: {_content(asked)[-30:]}")


# The app server has a queue of its own for the Session API, and the harness one.
@pytest.mark.parametrize("session_api", ["true", "false"])
@pytest.mark.timeout(400)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_an_extension_controls_an_open_session(
    session_api: str,
    streaming_mock_server: StreamingMockServer,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
) -> None:
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_EXTENSION)
    config_file = folder.parent / "config.toml"
    setting = f"experimental_local_runtime_session_api = {session_api}\n"
    config_file.write_text(setting + config_file.read_text())
    with config_file.open("a") as config:
        config.write(f"\n[extensions]\nmax_messages = {_MAX_MESSAGES}\n")
    # One the user trusted, one with something to ask about, and one without.
    for name in ("ours", "yours", "no"):
        (e2e_workdir / name).mkdir()
    for name in ("ours", "yours"):
        (e2e_workdir / name / "AGENTS.md").write_text("Be brief.")
    (folder.parent / "trusted_folders.toml").write_text(
        f'trusted = ["{(e2e_workdir / "ours").resolve()}"]\nuntrusted = []\n'
    )
    log = e2e_workdir / "log.txt"
    requests = streaming_mock_server.requests

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def send(text: str) -> None:
            child.send(text)
            # Lets the completion list for `/` settle, so Enter sends the text.
            wait_for_rendered_text(
                child, captured, needle=text.removeprefix("/"), timeout=30
            )
            child.send("\r")

        def lines() -> list[str]:
            return log.read_text().splitlines() if log.exists() else []

        def logged(text: str, times: int = 1) -> None:
            deadline = time.monotonic() + 60
            while sum(text in line for line in lines()) < times:
                assert time.monotonic() < deadline, f"{text!r} not in {lines()}"
                # A terminal nobody reads fills up, and then Vibe stands still.
                drain_child_output(child, timeout=0.05)

        def steer(text: str) -> None:
            send(text)
            deadline = time.monotonic() + 60
            while f'["joins", "{text}"]' not in lines():
                assert time.monotonic() < deadline, f"{text!r} did not join"
                # Without effect until the message is in the queue.
                child.send(_STEER)
                drain_child_output(child, timeout=0.5)

        wait_for_session_ready(child, captured, timeout=60)
        send("hello there")
        logged('["completed", "Reply to: hello there"]')

        # Idle: a message starts a turn, or waits in the history for the next one.
        send("/wake")
        logged('["completed", "Reply to: woken up"]')
        send("/leave")
        send("anything new?")
        logged("Reply to: anything new?")
        assert "left behind" in str(requests[-1].get("messages"))
        assert not any("Reply to: left behind" in line for line in lines())

        # A turn runs: the message joins it, and the turn goes on to answer it.
        send("please tell")
        logged("Reply to: news for the running turn")

        # So does one of the user's, which the extension sees and changes. One it
        # blocks stays in the queue, for a turn of its own.
        send("please hold")
        logged("holding")
        steer("in colour")
        steer("never mind")
        (e2e_workdir / "go").touch()
        logged("Reply to: in color")
        logged("Reply to: never mind")
        asked = [_content(r.get("messages", [{}])[-1]) for r in requests]
        assert asked.index("in color") < asked.index("never mind")

        # The extension stops a turn and may go on by itself, once it has ended.
        send("please wait")
        logged("waiting")
        send("/restart")
        logged("interrupted")
        logged("Reply to: start over")

        # The user stops a turn: a message no longer wakes the session.
        send("please wait")
        logged("waiting", 2)
        child.send("\x1b")
        logged("interrupted", 2)
        before = len(requests)
        send("/wake")
        wait_for_rendered_text(child, captured, needle="you stopped a turn", timeout=60)
        assert len(requests) == before
        send("back again")
        logged("Reply to: back again")
        assert str(requests[-1].get("messages")).count("woken up") > 1

        # An extension that answers every turn does not go on for ever.
        send("/facts")
        logged("facts")
        before = len(requests)
        send("/endless")
        wait_for_rendered_text(
            child, captured, needle="extensions sent it", timeout=120
        )
        assert len(requests) - before == _MAX_MESSAGES

    trust = '["trusted", "undecided", "untrusted"]'
    assert f'["facts", true, "accept-edits", "mock-model", {trust}]' in lines()
    # Vibe's own subagents are off, the extension's tools are there.
    assert "demo__wait" in str(requests[0].get("tools"))
    assert "tools.agents" not in str(requests[0])


@pytest.mark.timeout(120)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_the_end_of_a_run_without_a_terminal_is_reported(
    streaming_mock_server: StreamingMockServer, setup_e2e_env: None, e2e_workdir: Path
) -> None:
    """The process ends with the turn, so the report must hold it up."""
    vibe_home = Path(os.environ["VIBE_HOME"])
    write_e2e_config(vibe_home, streaming_mock_server.api_base)
    folder = vibe_home / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(
        "import time\n"
        "def extension(vibe):\n"
        "    @vibe.on('turn_settled')\n"
        "    def settled(event, session):\n"
        "        time.sleep(1)\n"
        "        (session.cwd / 'log.txt').write_text('|'.join([\n"
        "            str(session.interactive), event.outcome, event.text,\n"
        "            str(event.error)]))\n"
    )
    # Told of the session although it listens to nothing that happens in it.
    (folder / "early.py").write_text(
        "def extension(vibe):\n"
        "    vibe.on('session_start')(\n"
        "        lambda event, session: (session.cwd / 'early.txt').touch())\n"
    )

    run_vibe_headless(e2e_workdir, ["-p", "hello there"])

    assert (e2e_workdir / "early.txt").exists()

    assert (e2e_workdir / "log.txt").read_text() == (
        "False|completed|Reply to: hello there|None"
    )
    # What the test above looks for is there when nobody turned it off.
    assert "tools.agents" in str(streaming_mock_server.requests[0])

    streaming_mock_server._status_factory = lambda index, payload: 400
    run_vibe_headless(e2e_workdir, ["-p", "hello again"])

    settled = (e2e_workdir / "log.txt").read_text()
    assert settled.startswith("False|failed||") and "mock status 400" in settled

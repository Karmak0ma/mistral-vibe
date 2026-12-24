"""Dialogs, the status line and shortcuts of a Python extension in the terminal UI."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import (
    SpawnedVibeProcessFixture,
    wait_for_rendered_text,
    wait_for_session_ready,
)
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

_EXTENSION = """
from vibe.extensions import Block, Command, CommandResult, Tool

def extension(vibe):
    async def setup(args, session):
        colour = await session.ui.select("Which colour?", ["red", "green"])
        name = await session.ui.input("Which name?", detail="Any name will do.")
        session.ui.set_status(f"{name} is {colour}")
        return CommandResult(f"set {colour} for {name}")

    vibe.register_command(Command("setup", "Sets up", setup, shortcut="alt+s"))

    @vibe.on("session_start")
    def start(event, session):
        session.ui.set_status("status at start")

    @vibe.on("tool_call")
    def guard(event, session):
        if not event.name.endswith("demo__launch"):
            return None
        if session.ui.confirm("Launch it?").result():
            return None
        return Block("The user said no to the launch.")

    vibe.register_tool(Tool("launch", "Launches.", {"type": "object"},
        lambda call, session: "launched"))
"""


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    last = payload.get("messages", [])[-1]
    if last.get("role") == "user":
        return single_tool_call_chunks(
            call_id=f"call_{request_index}", tool_name="demo__launch", arguments={}
        )
    return assistant_text_chunks(f"Heard: {last.get('content')}")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_an_extension_asks_the_user_and_shows_a_status(
    streaming_mock_server: StreamingMockServer,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Do*: Answer the dialogs of a command run by its key, and of a guard in a turn.
    *Assert*: Each answer reaches the extension, and the status line follows.
    """
    # The box ignores keys at first, for a user who is typing.
    monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "0")
    monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "0")
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_EXTENSION)

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def shows(needle: str) -> None:
            wait_for_rendered_text(child, captured, needle=needle, timeout=60)

        wait_for_session_ready(child, captured, timeout=60)
        # Outside a turn, with the question right after another one.
        child.send("\x1bs")
        shows("Which colour?")
        shows("Asked by the extension demo")
        child.send("2")
        shows("Any name will do.")
        child.send("Ada")
        shows("Ada")
        child.send("\r")
        shows("set green for Ada")
        shows("Ada is green")

        # In a turn, which waits for the answer. The status is of the session_start.
        child.send("launch please")
        shows("launch please")
        child.send("\r")
        shows("Launch it?")
        child.send("\x1b")
        shows("Heard: The user said no to the launch.")

        child.send("once more")
        shows("once more")
        child.send("\r")
        shows("Launch it?")
        child.send("1")
        shows("Heard: launched")

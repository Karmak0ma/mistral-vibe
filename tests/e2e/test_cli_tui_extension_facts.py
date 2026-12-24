"""What a Python extension knows of a session that the terminal just opened."""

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

# Two extensions: one tells the other something.
_TELLS = """
def extension(vibe):
    @vibe.on("session_start")
    def start(event, session):
        session.shared["word"] = "hello"
"""
_SHOWS = """
import asyncio

def extension(vibe):
    async def follow(session):
        while True:
            usage = session.usage
            session.ui.set_status(" ".join([
                session.shared.get("word", ""),
                "used" if 0 < usage.context_tokens < usage.context_window else "new",
                *(f"{todo.text}:{todo.status}" for todo in session.todos),
            ]))
            await asyncio.sleep(0.1)

    @vibe.on("session_start")
    async def start(event, session):
        session.state["task"] = asyncio.create_task(follow(session))

    @vibe.on("session_end")
    async def end(event, session):
        session.state["task"].cancel()
"""


def _model(index: int, payload: ChatCompletionsRequestPayload):
    if index == 0:
        todos = [{"id": "1", "content": "dig", "status": "in_progress"}]
        return single_tool_call_chunks(
            call_id="call_todo",
            tool_name="todo",
            arguments={"action": "write", "todos": todos},
        )
    return assistant_text_chunks("Planned it.")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_the_facts_are_there_before_the_first_message(
    streaming_mock_server: StreamingMockServer,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
) -> None:
    """*Do*: Open a session, let the model write a plan, and open it in a new Vibe.
    *Assert*: The extensions begin without a message, and the second Vibe knows the
    plan and the tokens from the saved session.
    """
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "tells.py").write_text(_TELLS)
    (folder / "shows.py").write_text(_SHOWS)

    with spawned_vibe_process(e2e_workdir) as (child, captured):
        wait_for_session_ready(child, captured, timeout=60)
        wait_for_rendered_text(child, captured, needle="hello new", timeout=60)
        child.send("make a plan\r")
        wait_for_rendered_text(child, captured, needle="Planned it.", timeout=60)
        told = "hello used dig:in_progress"
        wait_for_rendered_text(child, captured, needle=told, timeout=60)

    with spawned_vibe_process(e2e_workdir, extra_args=["--continue"]) as (
        child,
        captured,
    ):
        wait_for_rendered_text(child, captured, needle=told, timeout=60)

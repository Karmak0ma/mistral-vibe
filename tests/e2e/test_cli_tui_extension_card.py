"""What an extension shows for a tool call, in the terminal UI."""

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
import threading
from vibe.extensions import Card, Line, Span

def extension(vibe):
    @vibe.on("tool_call")
    def running(event, session):
        session.ui.show_call(event.call_id, Card("Looking around"))

    @vibe.on("tool_result")
    def done(event, session):
        def later():
            row = Line([Span(" OK ", "text on success"), f" {event.arguments['command']}"])
            session.ui.show_call(event.call_id, Card("Looked around", [row]))
        # After the call has ended, as a background job would.
        threading.Timer(1, later).start()
"""


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    if request_index == 0:
        return single_tool_call_chunks(
            call_id="call_1", tool_name="bash", arguments={"command": "sleep 2; ls"}
        )
    return assistant_text_chunks("All done.")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_a_card_for_a_tool_of_vibe_changes_and_comes_back(
    streaming_mock_server: StreamingMockServer,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
) -> None:
    """*Do*: Let an extension draw Vibe's own ``bash``, and open the session anew.
    *Assert*: The card shows while the call runs, changes after it, and is saved.
    """
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_EXTENSION)
    options = ["--auto-approve"]
    with spawned_vibe_process(e2e_workdir, extra_args=options) as (child, captured):
        wait_for_session_ready(child, captured, timeout=60)
        child.send("go\r")
        wait_for_rendered_text(child, captured, needle="Looking around", timeout=60)
        wait_for_rendered_text(child, captured, needle="All done.", timeout=60)
        wait_for_rendered_text(child, captured, needle="OK  sleep 2; ls", timeout=60)

    with spawned_vibe_process(e2e_workdir, extra_args=["--continue"]) as (
        child,
        captured,
    ):
        wait_for_rendered_text(child, captured, needle="OK  sleep 2; ls", timeout=60)

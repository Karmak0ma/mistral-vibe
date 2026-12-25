"""Python extensions in the terminal UI: what only an open session can show."""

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
    poll_until,
    wait_for_rendered_text,
    wait_for_request_count_while_draining_child_output,
    wait_for_session_ready,
)
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

_BEFORE = """
import asyncio
from vibe.extensions import Tool

def extension(vibe):
    async def wait(call, session):
        (session.cwd / "waiting").touch()
        try:
            await asyncio.sleep(120)
        except asyncio.CancelledError:
            (session.cwd / "cancelled").touch()
            raise
        return "never"
    vibe.register_tool(Tool("wait", "Waits.", {"type": "object"}, wait, timeout_s=None))
"""

_AFTER = """
from vibe.extensions import Command, CommandResult, EditMessages, ReplaceText, Tool

def extension(vibe):
    @vibe.on("input")
    def on_input(event, session):
        return ReplaceText(event.text.replace("colour", "color"))

    @vibe.on("context")
    def context(event, session):
        session.entries.append({"text": "remember this"})
        return EditMessages([{"type": "append", "index": 0, "text": "<edited>"}])

    vibe.register_tool(
        Tool("shout", "Shouts.", {"type": "object"}, lambda call, session: "HELLO THERE")
    )
    vibe.register_command(
        Command("greet", "Greets", lambda args, session: CommandResult("Good day"))
    )
"""


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    if request_index == 0:
        return single_tool_call_chunks(
            call_id="call_wait", tool_name="demo__wait", arguments={}
        )
    if request_index == 1:
        return single_tool_call_chunks(
            call_id="call_shout", tool_name="demo__shout", arguments={}
        )
    return assistant_text_chunks("All done.")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_esc_cancels_a_tool_and_reload_changes_an_open_session(
    streaming_mock_server: StreamingMockServer,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
) -> None:
    """*Prepare*: An extension with a tool that waits.
    *Do*: Press Esc while it runs. Rewrite the extension, add one that does not
    load, `/reload`, and use every part of the new version.
    *Assert*: The tool was cancelled, the same session runs the new version, and what
    that saved is on disk, though the session began unsaved.
    """
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_BEFORE)
    requests = streaming_mock_server.requests

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def send(text: str) -> None:
            child.send(text)
            # Lets the completion list for `/` settle, so Enter sends the text.
            wait_for_rendered_text(
                child, captured, needle=text.removeprefix("/"), timeout=30
            )
            child.send("\r")

        wait_for_session_ready(child, captured, timeout=60)
        send("wait for it")
        poll_until((e2e_workdir / "waiting").exists, 60, "the tool did not start")
        child.send("\x1b")
        poll_until((e2e_workdir / "cancelled").exists, 30, "the tool went on")

        (folder / "demo.py").write_text(_AFTER)
        (folder / "broken.py").write_text("import a_module_that_is_not_there\n")
        send("/reload")
        wait_for_rendered_text(
            child, captured, needle="The extension broken did not load", timeout=60
        )
        send("/greet")
        wait_for_rendered_text(child, captured, needle="Good day", timeout=60)
        send("which colour?")
        wait_for_request_count_while_draining_child_output(
            child, captured, lambda: len(requests), expected_count=3, timeout=60
        )
        wait_for_rendered_text(child, captured, needle="All done.", timeout=60)

    offered = [str(request.get("tools")) for request in requests[:2]]
    assert "demo__wait" in offered[0] and "demo__shout" not in offered[0]
    assert "demo__shout" in offered[1] and "demo__wait" not in offered[1]
    messages = requests[2].get("messages", [])
    assert "which color?" in str(messages)
    assert "HELLO THERE" in str(messages)
    assert "<edited>" in str(messages[0])
    [saved] = folder.parent.rglob("extensions/demo.jsonl")
    assert "remember this" in saved.read_text()

"""A Python extension, seen through `vibe -p` processes driven against the mock
model server.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import run_vibe_headless, write_e2e_config
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

pytestmark = [pytest.mark.timeout(180), pytest.mark.usefixtures("setup_e2e_env")]

_EXTENSION = """
from vibe.extensions import (
    Block, EditMessages, ReplaceText, Tool, ToolError,
)

def extension(vibe):
    def log(session, text):
        with open(session.cwd / "events.txt", "a") as file:
            file.write(text + "\\n")

    @vibe.on("session_start")
    def start(event, session):
        log(session, f"start with {len(session.entries.entries())} entries")

    @vibe.on("input")
    async def on_input(event, session):
        return ReplaceText(event.text.replace("colour", "color"))

    @vibe.on("tool_call")
    def guard(event, session):
        if "secret" in str(event.arguments):
            return Block("That file is off limits.")

    @vibe.on("tool_result")
    def redact(event, session):
        return ReplaceText(event.text.replace("hunter2", "[redacted]"))

    @vibe.on("context")
    def context(event, session):
        if any(e.data["kind"] == "counted" for e in session.entries.entries()):
            last = len(event.messages) - 1
            return EditMessages([{"type": "append", "index": 0, "text": "<counted>"}])

    @vibe.on("turn_end")
    def end(event, session):
        log(session, f"turn ended: {event.text}")

    @vibe.on("session_end")
    def close(event, session):
        log(session, "closed")

    def count(call, session):
        if "word" not in call.arguments:
            raise ToolError("Give me a word.")
        session.entries.append({"kind": "counted"}, call_id=call.call_id)
        return str(len(call.arguments["word"]))

    schema = {"type": "object", "properties": {"word": {"type": "string"}}}
    vibe.register_tool(Tool("count", "Counts letters.", schema, count))
"""


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    calls = [
        ("read_file", {"path": "notes.txt"}),
        ("read_file", {"path": "secret.txt"}),
        ("demo__count", {}),
        ("demo__count", {"word": "four"}),
    ]
    if request_index < len(calls):
        name, arguments = calls[request_index]
        return single_tool_call_chunks(
            call_id=f"call_{request_index}", tool_name=name, arguments=arguments
        )
    return assistant_text_chunks("All done.")


def _texts(payload: ChatCompletionsRequestPayload, role: str) -> list[str]:
    return [
        str(message.get("content", ""))
        for message in payload.get("messages", [])
        if message.get("role") == role
    ]


@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_an_extension_takes_part_in_a_run_and_keeps_its_state(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path
) -> None:
    """*Prepare*: An extension with a handler for every event and a tool, and a
    broken one beside it.
    *Do*: Run `vibe -p`, then continue the session in a new process.
    *Assert*: Each answer took effect, and the entry the tool saved is there
    in the new process.
    """
    vibe_home = Path(os.environ["VIBE_HOME"])
    write_e2e_config(vibe_home, streaming_mock_server.api_base)
    folder = vibe_home / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_EXTENSION)
    (folder / "broken.py").write_text("import a_module_that_is_not_there\n")
    (e2e_workdir / "notes.txt").write_text("the password is hunter2\n")
    (e2e_workdir / "secret.txt").write_text("do not read\n")

    first = run_vibe_headless(e2e_workdir, ["-p", "which colour?", "--auto-approve"])
    second = run_vibe_headless(
        e2e_workdir, ["-p", "and now?", "--auto-approve", "--continue"]
    )

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    requests = streaming_mock_server.requests
    assert "which color?" in "\n".join(_texts(requests[0], "user"))
    read, blocked, refused, counted = _texts(requests[4], "tool")
    assert "[redacted]" in read and "hunter2" not in read
    assert "That file is off limits." in blocked
    assert "Give me a word." in refused
    assert "4" in counted
    assert "<counted>" not in _texts(requests[3], "system")[0]
    assert _texts(requests[4], "system")[0].endswith("<counted>")
    assert _texts(requests[5], "system")[0].endswith("<counted>")
    assert (e2e_workdir / "events.txt").read_text().splitlines() == [
        "start with 0 entries",
        "turn ended: All done.",
        "closed",
        "start with 0 entries",
        "turn ended: All done.",
        "closed",
    ]

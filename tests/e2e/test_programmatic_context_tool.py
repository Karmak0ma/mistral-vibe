"""An MCP server's `context_tool`, seen through `vibe -p` processes driven
against the mock model server: with the example context manager, and with a
server that does not work.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import run_vibe_headless, write_e2e_config
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("setup_e2e_env")]

_EXAMPLE = (
    Path(__file__).parents[2] / "docs/examples/context-manager/context_manager.py"
)
_SECRET = "the exact port is 48213"


def _write_config(api_base: str, command: list[str]) -> None:
    vibe_home = Path(os.environ["VIBE_HOME"])
    write_e2e_config(vibe_home, api_base)
    with (vibe_home / "config.toml").open("a", encoding="utf-8") as config:
        config.write(
            "\n\n[[mcp_servers]]\n"
            'name = "context"\n'
            'transport = "stdio"\n'
            f"command = {command!r}\n"
            'context_tool = "transform_context"\n'
        )


def _texts(payload: ChatCompletionsRequestPayload, *roles: str) -> str:
    return "\n".join(
        str(message.get("content", ""))
        for message in payload.get("messages", [])
        if message.get("role") in roles
    )


def _read_compress_search_answer(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    if request_index == 0:
        return single_tool_call_chunks(
            call_id="call_read", tool_name="read_file", arguments={"path": "notes.txt"}
        )
    if request_index == 1:
        # The label the model would copy from the end of the tool result.
        label = re.findall(r"\[(m\d+)\]", _texts(payload, "tool"))[-1]
        return single_tool_call_chunks(
            call_id="call_compress",
            tool_name="mcp_context__compress",
            arguments={
                "ranges": [
                    {
                        "start": label,
                        "end": label,
                        "topic": "Reading the notes",
                        "summary": "notes.txt names a port.",
                    }
                ]
            },
        )
    if request_index == 2:
        return single_tool_call_chunks(
            call_id="call_search",
            tool_name="mcp_context__search_compressed",
            arguments={"query": "exact port"},
        )
    return assistant_text_chunks("All done.")


@pytest.mark.parametrize(
    "streaming_mock_server", [_read_compress_search_answer], indirect=True
)
def test_context_manager_compresses_searches_and_survives_a_restart(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path
) -> None:
    """*Prepare*: The example context manager, and a model that reads a file,
    compresses the read, searches it, then answers.
    *Do*: Run `vibe -p`, then continue the session in a new process.
    *Assert*: The file's text leaves the requests once it is compressed and its
    summary takes its place, the search still finds it, and the new process
    sends the same summary: the session itself kept the original.
    """
    # Prepare
    filler = "\n".join(f"line {number} of the notes" for number in range(200))
    (e2e_workdir / "notes.txt").write_text(f"{filler}\n{_SECRET}\n")
    _write_config(streaming_mock_server.api_base, [sys.executable, str(_EXAMPLE)])

    # Do
    first = run_vibe_headless(e2e_workdir, ["-p", "read the notes", "--auto-approve"])
    second = run_vibe_headless(
        e2e_workdir, ["-p", "and now?", "--auto-approve", "--continue"]
    )

    # Assert
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    before, compressed, searched, resumed = streaming_mock_server.requests[1:5]
    offered = {
        tool["function"]["name"]
        for tool in before["tools"]  # pyright: ignore[reportGeneralTypeIssues]
    }
    assert {"mcp_context__compress", "mcp_context__search_compressed"} <= offered
    assert "mcp_context__transform_context" not in offered

    assert _SECRET in _texts(before, "tool")
    for request in (compressed, searched, resumed):
        everything = _texts(request, "user", "tool")
        assert "line 100 of the notes" not in everything
        assert "summary of earlier work, Reading the notes]" in everything
        assert "notes.txt names a port." in everything
    assert "Stored block b1" in _texts(compressed, "tool")
    assert _SECRET in _texts(searched, "tool")

    # What the restarted session sends starts exactly as the last request did,
    # so the provider's prompt cache still holds. The system prompt is Vibe's.
    sent = [m for m in searched["messages"] if m["role"] != "system"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
    again = [m for m in resumed["messages"] if m["role"] != "system"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
    assert again[: len(sent)] == sent


def test_a_broken_context_tool_does_not_stop_the_run(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path
) -> None:
    """*Prepare*: A context tool whose server exits at once.
    *Do*: Run `vibe -p`.
    *Assert*: The run finishes and the request holds the prompt as it was.
    """
    _write_config(
        streaming_mock_server.api_base, [sys.executable, "-c", "raise SystemExit(1)"]
    )

    result = run_vibe_headless(e2e_workdir, ["-p", "hello there", "--auto-approve"])

    assert result.returncode == 0, result.stderr
    assert "hello there" in _texts(streaming_mock_server.requests[0], "user")

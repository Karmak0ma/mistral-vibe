"""A GitHub Copilot plan, seen through `vibe -p` against the mock model server."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import run_vibe_headless, write_e2e_config
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

pytestmark = [pytest.mark.timeout(180), pytest.mark.usefixtures("setup_e2e_env")]


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    if request_index:
        return assistant_text_chunks("All done.")
    thinking: dict[str, object] = {
        "role": "assistant",
        "reasoning_text": "Look first",
        "reasoning_opaque": "sealed",
    }
    return [
        StreamingMockServer.build_chunk(created=1, delta=thinking, finish_reason=None),
        *single_tool_call_chunks(
            call_id="call", tool_name="read_file", arguments={"path": "notes.txt"}
        ),
    ]


@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_a_copilot_model_calls_a_tool_and_goes_on(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path
) -> None:
    """*Do*: Ask Gemini, which calls a tool.
    *Assert*: Copilot is asked by the name it knows, and gets the sealed thinking back.
    """
    home = Path(os.environ["VIBE_HOME"])
    write_e2e_config(home, streaming_mock_server.api_base)
    with (home / "config.toml").open("a") as config:
        config.write(
            '\n[[providers]]\nname = "copilot-chat"\napi_style = "copilot-chat"\n'
            f'api_base = "{streaming_mock_server.api_base}"\n'
        )
    account = {
        "type": "oauth",
        "domain": None,
        "refresh": "gho",
        # It names no address, so that of the configuration counts.
        "access": "copilot-token",
        "expires": time.time() + 3600,
        "models": [{"id": "gemini-4-neon"}],
    }
    (home / "accounts.json").write_text(json.dumps({"copilot": account}))
    (e2e_workdir / "notes.txt").write_text("hello\n")

    ran = run_vibe_headless(
        e2e_workdir,
        ["-p", "read it", "--auto-approve", "--model", "copilot/gemini-4-neon"],
    )

    assert ran.returncode == 0, ran.stderr
    _, worked = streaming_mock_server.requests
    assert worked.get("model") == "gemini-4-neon"
    assert streaming_mock_server.authorizations == ["Bearer copilot-token"] * 2
    agents = {headers["user-agent"] for headers in streaming_mock_server.headers}
    assert agents == {"GitHubCopilotChat/0.35.0"}
    assert [headers["x-initiator"] for headers in streaming_mock_server.headers] == [
        "user",
        "agent",
    ]
    assert '"reasoning_opaque": "sealed"' in json.dumps(worked)

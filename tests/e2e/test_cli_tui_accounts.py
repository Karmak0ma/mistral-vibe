from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from tests.e2e.common import (
    SpawnedVibeProcessFixture,
    drain_child_output,
    rendered_screen,
    wait_for_rendered_text,
    wait_for_session_ready,
)
from tests.stubs.claude_code_stand_in import install_claude_code_stand_in


class _Anthropic(BaseHTTPRequestHandler):
    """Anthropic's Messages API: always the same answer."""

    asked: list[dict[str, Any]]

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        self.asked.append(json.loads(body))
        usage = {"input_tokens": 10, "output_tokens": 1}
        text = f"Hello from {self.asked[-1]['model']}"
        events = [
            {
                "type": "message_start",
                "message": {"id": "m", "role": "assistant", "usage": usage},
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]
        answer = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.mark.timeout(240)
def test_login_makes_the_models_of_an_account_usable(
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """*Do*: Sign in to a Claude subscription and with an Anthropic key, pick a model
    of the plan, ask it, then sign out.
    *Assert*: The answer comes through Claude Code, the key is not in the accounts
    file, and signing out takes the models away.
    """
    monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "0")
    monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    program = tmp_path / "claude"
    install_claude_code_stand_in(program)
    monkeypatch.setenv("VIBE_CLAUDE_CODE_COMMAND", str(program))
    asked: list[dict[str, Any]] = []
    handler = type("Handler", (_Anthropic,), {"asked": asked})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    home = Path(os.environ["VIBE_HOME"])
    with (home / "config.toml").open("a") as config:
        config.write(
            '\n[[providers]]\nname = "claude-code"\napi_style = "claude-code"\n'
            f'api_base = "http://127.0.0.1:{server.server_port}"\n'
        )

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def shows(needle: str) -> None:
            wait_for_rendered_text(child, captured, needle=needle, timeout=60)

        def types(text: str) -> None:
            child.send(text)
            # The prompt draws the slash of a command apart.
            shows(text.removeprefix("/"))
            child.send("\r")

        def reloads(times: int) -> None:
            """Wait for the reload: Vibe takes no command while it runs."""
            for _ in range(600):
                drain_child_output(child, timeout=0.1)
                if rendered_screen(captured).count("reloaded") == times:
                    return
            raise AssertionError(rendered_screen(captured))

        wait_for_session_ready(child, captured, timeout=60)
        types("/login")
        shows("Claude subscription")
        child.send("2")
        shows("your Claude max plan")
        reloads(1)
        types("/login anthropic")
        shows("Paste the key")
        child.send("1")
        shows("API key for anthropic")
        child.send("sk-ant-made-up")
        child.send("\r")
        reloads(2)
        types("/model")
        shows("Claude Opus 5.5")
        child.send("/Sonnet 5.5 (Claude")
        shows("Esc leave search")
        child.send("\x1b[B")
        shows("Claude Sonnet 5.5 (Claude plan)")
        child.send("\r")
        shows("Select Thinking Level")
        child.send("\r")
        shows("Claude Sonnet 5.5 (Claude plan)[high]")
        types("hello there")
        shows("Hello from claude-sonnet-5-5")
        accounts = json.loads((home / "accounts.json").read_text())
        types("/logout claude")
        shows("Signed out: Claude subscription")

    server.shutdown()
    assert [model["id"] for model in accounts["claude-code"]["models"]] == [
        "claude-sonnet-5-5",
        "claude-new-9[1m]",
    ]
    assert accounts["anthropic"] == {"type": "api_key"}
    assert any("hello there" in json.dumps(body["messages"]) for body in asked)
    assert "claude-code" not in json.loads((home / "accounts.json").read_text())


@pytest.mark.timeout(240)
def test_a_new_model_of_a_plan_reaches_an_open_session(
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """*Do*: Open a session with a known plan; Claude Code answers only after that.
    *Assert*: ``/model`` has the model it names, without a sign-in or a reload.
    """
    stand_in, program, go = tmp_path / "real", tmp_path / "claude", tmp_path / "go"
    install_claude_code_stand_in(stand_in)
    program.write_text(
        f'#!/bin/sh\nwhile [ ! -e {go} ]; do sleep 0.1; done\nexec {stand_in} "$@"\n'
    )
    program.chmod(0o755)
    monkeypatch.setenv("VIBE_CLAUDE_CODE_COMMAND", str(program))
    accounts = Path(os.environ["VIBE_HOME"]) / "accounts.json"
    known = [{"id": "claude-opus-5-5", "name": "Opus"}]
    account = {"type": "claude-code", "plan": "max", "models": known}
    accounts.write_text(json.dumps({"claude-code": account}))

    with spawned_vibe_process(e2e_workdir) as (child, captured):
        wait_for_session_ready(child, captured, timeout=60)
        go.touch()
        for _ in range(300):
            drain_child_output(child, timeout=0.1)
            if "claude-new-9" in accounts.read_text():
                break
        # The session takes the list just after the file has it.
        drain_child_output(child, timeout=1)
        child.send("/model")
        wait_for_rendered_text(child, captured, needle="model", timeout=30)
        child.send("\r")
        wait_for_rendered_text(child, captured, needle="New (Claude plan)", timeout=30)

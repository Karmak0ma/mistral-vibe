"""A program that speaks Claude Code's protocol, for tests without Claude Code.

It asks the provider twice, as Claude Code does after a tool call, adds to the
conversation what Claude Code adds, and joins user messages in a row. ``STAND_IN_SAYS`` makes it end with that error, and
``STAND_IN_OVERAGE`` report a charge beyond the plan.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlsplit


def install_claude_code_stand_in(program: Path) -> None:
    program.write_text(
        f'#!/bin/sh\nexec {sys.executable} {__file__} "$@"\n', encoding="utf-8"
    )
    program.chmod(0o755)


def _say(event: dict[str, Any]) -> None:
    print(json.dumps(event), flush=True)


def _models(request_id: str) -> None:
    models = [
        {"value": "default", "resolvedModel": "claude-opus-5-5[1m]"},
        {
            "value": "sonnet",
            "resolvedModel": "claude-sonnet-5-5",
            "displayName": "Sonnet",
        },
        {
            "value": "new",
            "resolvedModel": "claude-new-9[1m]",
            "displayName": "New",
            "description": "New 9 with 1M context",
            "supportedEffortLevels": ["low", "high"],
        },
    ]
    answer = {
        "subtype": "success",
        "request_id": request_id,
        "response": {"models": models},
    }
    _say({"type": "control_response", "response": answer})


def _argument(name: str) -> str:
    return sys.argv[sys.argv.index(name) + 1]


def _joined(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    joined: list[dict[str, Any]] = []
    for message in messages:
        if joined and joined[-1]["role"] == message["role"] == "user":
            joined[-1]["content"] += message["content"]
        else:
            joined.append(message)
    return joined


def _ask(messages: list[dict[str, Any]]) -> None:
    messages = _joined(messages)
    messages[-1]["content"].append({"type": "text", "text": "a reminder"})
    messages.append({
        "role": "system",
        "content": [{"type": "text", "text": "# Environment"}],
        "output_config": {"effort": "medium"},
    })
    settings = json.loads(Path(_argument("--settings")).read_text())
    system = Path(_argument("--system-prompt-file")).read_text()
    body = {
        "model": _argument("--model"),
        "messages": messages,
        "stream": True,
        "system": [{"type": "text", "text": system}],
        **json.loads(settings["env"]["CLAUDE_CODE_EXTRA_BODY"]),
    }
    headers = {
        "authorization": "Bearer own-login",
        "x-entry": os.environ["CLAUDE_CODE_ENTRYPOINT"],
    }
    base = urlsplit(os.environ["ANTHROPIC_BASE_URL"])
    assert base.hostname is not None
    for _ in range(2):
        link = http.client.HTTPConnection(base.hostname, base.port)
        link.request(
            "POST", f"{base.path}/v1/messages?beta=true", json.dumps(body), headers
        )
        link.getresponse().read()


def main() -> None:
    if sys.argv[1:] == ["auth", "status"]:
        _say({"loggedIn": True, "subscriptionType": "max"})
        return
    if said := os.environ.get("STAND_IN_SAYS"):
        _say({"type": "result", "is_error": True, "num_turns": 1, "result": said})
        sys.exit(1)
    messages: list[dict[str, Any]] = []
    for line in sys.stdin:
        frame = json.loads(line)
        if frame["type"] == "control_request":
            _models(frame["request_id"])
            continue
        content = frame["message"]["content"]
        messages.append({
            "role": frame["type"],
            "content": [block for block in content if block["type"] != "thinking"],
        })
        if frame["type"] == "assistant":
            continue
        if frame.get("shouldQuery") is False:
            _say({"type": "result", "num_turns": 0, "is_error": False})
            continue
        _ask(messages)
        overage = bool(os.environ.get("STAND_IN_OVERAGE"))
        _say({
            "type": "rate_limit_event",
            "rate_limit_info": {"isUsingOverage": overage},
        })
        _say({"type": "result", "num_turns": 1, "is_error": False})
        return


if __name__ == "__main__":
    main()

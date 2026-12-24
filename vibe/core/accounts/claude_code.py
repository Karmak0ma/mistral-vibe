"""What the user's Claude Code says about its login and its models."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
from typing import Any

from mistralai_vibe_local_harness.vibe.adapters.generic._claude_code import (
    LOGIN_HINT,
    ClaudeCodeError,
    claude_code_arguments,
    claude_code_environment,
    claude_code_program,
    stop_claude_code,
)

_TIMEOUT_S = 30
_REQUEST_ID = "vibe-models"


async def claude_code_account(environ: Mapping[str, str]) -> dict[str, Any]:
    """The account of the signed-in Claude Code; ClaudeCodeError when there is none."""
    status = _object(await _run(environ, "auth", "status"))
    if status is None:
        raise ClaudeCodeError("Claude Code did not say whether it is signed in.")
    if status.get("loggedIn") is not True:
        raise ClaudeCodeError(LOGIN_HINT)
    plan = status.get("subscriptionType")
    if not plan:
        # Its answers would be charged by the token, which nobody expects here.
        raise ClaudeCodeError(
            "Claude Code is signed in without a Claude subscription. Run "
            "`claude auth login` with your plan, or use /login anthropic for a key."
        )
    return {"type": "claude-code", "plan": plan, "models": await _models(environ)}


async def _models(environ: Mapping[str, str]) -> list[dict[str, Any]]:
    """The models of the plan. Claude Code only answers; it asks no model.

    Unlike in a model call, Claude Code may use the network as it likes here: without
    its feature flags it leaves models out.
    """
    question = {
        "type": "control_request",
        "request_id": _REQUEST_ID,
        "request": {"subtype": "initialize"},
    }
    # Claude Code stays until its input ends, and wants one message before that.
    message = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "models"}]},
        "shouldQuery": False,
    }
    output = await _run(
        environ,
        *claude_code_arguments(),
        "--mcp-config",
        '{"mcpServers": {}}',
        given=f"{json.dumps(question)}\n{json.dumps(message)}\n",
    )
    models: dict[str, dict[str, Any]] = {}
    for line in output.splitlines():
        event = _object(line)
        answer = (event or {}).get("response")
        if not isinstance(answer, dict) or answer.get("request_id") != _REQUEST_ID:
            continue
        for model in (answer.get("response") or {}).get("models") or []:
            # The default is one of the others.
            if model.get("value") == "default":
                continue
            route = model.get("resolvedModel") or model["value"]
            models[route.removesuffix("[1m]")] = {
                "id": route,
                "name": model.get("displayName") or route,
                "large": "1M context" in (model.get("description") or ""),
                "levels": model.get("supportedEffortLevels"),
            }
    if not models:
        raise ClaudeCodeError("Claude Code did not name its models.")
    return list(models.values())


async def _run(environ: Mapping[str, str], *arguments: str, given: str = "") -> str:
    process = await asyncio.create_subprocess_exec(
        claude_code_program(environ),
        *arguments,
        env=claude_code_environment(environ),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        output, _ = await asyncio.wait_for(
            process.communicate(given.encode()), _TIMEOUT_S
        )
    except TimeoutError:
        raise ClaudeCodeError("Claude Code did not answer in time.") from None
    finally:
        stop_claude_code(process)
    return output.decode(errors="replace")


def _object(text: str) -> dict[str, Any] | None:
    # It can print a notice before its answer.
    start = text.find("{")
    if start < 0:
        return None
    try:
        value = json.loads(text[start:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


__all__ = ["claude_code_account"]

"""Model calls through Claude Code, against a local provider.

Claude Code is a small stand-in that speaks its protocol, so the tests need no
installation. With ``VIBE_TEST_CLAUDE_CODE=1`` the installed program runs instead;
the token is made up and the provider is still the local one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from typing import Any

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustAssistantPart,
    RustJsonToolArguments,
    RustModelToolCallPart,
    RustReasoningPart,
    RustReasoningTextContent,
    RustSystemMessage,
    RustTextContentBlock,
    RustToolDefinition,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe._credentials import ProviderCredentialSnapshot
from mistralai_vibe_local_harness.vibe._runtime_config import (
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    SessionWorkspace,
)
from mistralai_vibe_local_harness.vibe.adapters.generic import (
    execute_generic_completion,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._claude_code import (
    LOGIN_HINT,
    ClaudeCodeError,
)
from tests.stubs.claude_code_stand_in import install_claude_code_stand_in

REAL = os.environ.get("VIBE_TEST_CLAUDE_CODE") == "1"
LONG_TOOL = "a_server_with_a_long_name__a_tool_with_an_even_longer_name"


def events(*blocks: tuple[dict[str, Any], list[dict[str, Any]]], stop: str) -> bytes:
    sent: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5",
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            },
        }
    ]
    for index, (block, deltas) in enumerate(blocks):
        sent.append({
            "type": "content_block_start",
            "index": index,
            "content_block": block,
        })
        sent += [
            {"type": "content_block_delta", "index": index, "delta": delta}
            for delta in deltas
        ]
        sent.append({"type": "content_block_stop", "index": index})
    sent.append({
        "type": "message_delta",
        "delta": {"stop_reason": stop},
        "usage": {"output_tokens": 5},
    })
    sent.append({"type": "message_stop"})
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in sent
    ).encode()


ANSWER = events(
    ({"type": "text", "text": ""}, [{"type": "text_delta", "text": "Hello"}]),
    stop="end_turn",
)


class Provider:
    def __init__(self) -> None:
        self.url = ""
        self.bodies: list[dict[str, Any]] = []
        self.heads: list[str] = []
        self.answers: list[tuple[int, bytes]] = [(200, ANSWER)]
        self.holds = False
        self.left = asyncio.Event()

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        size = next(
            int(line.split(":")[1])
            for line in head.split("\r\n")
            if line.lower().startswith("content-length")
        )
        self.bodies.append(json.loads(await reader.readexactly(size)))
        self.heads.append(head)
        if self.holds:
            await reader.read()
            self.left.set()
            writer.close()
            return
        status, body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        kind = "text/event-stream" if status == 200 else "application/json"
        writer.write(
            f"HTTP/1.1 {status} X\r\ncontent-type: {kind}\r\nretry-after: 0\r\n"
            f"content-length: {len(body)}\r\nconnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()


@asynccontextmanager
async def provider() -> AsyncIterator[Provider]:
    served = Provider()
    server = await asyncio.start_server(served.handle, "127.0.0.1", 0)
    served.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        yield served
    finally:
        server.close()


@pytest.fixture
def environ(tmp_path: Path) -> dict[str, str]:
    kept = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("ANTHROPIC_", "CLAUDE"))
    }
    if REAL:
        return {
            **kept,
            "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-made-up",
            "CLAUDE_CONFIG_DIR": str(tmp_path),
        }
    program = tmp_path / "claude"
    install_claude_code_stand_in(program)
    return {**kept, "VIBE_CLAUDE_CODE_COMMAND": str(program)}


def text(value: str) -> list[Any]:
    return [RustTextContentBlock(text=value)]


@pytest.fixture
def ask(tmp_path: Path) -> Callable[..., Any]:
    async def run(served: Provider, environ: dict[str, str], messages: Any = None):
        config = LocalRuntimeAdapterConfig(
            provider="claude-code",
            backend="generic",
            api_style="claude-code",
            base_url=served.url,
            workspace=SessionWorkspace(cwd=tmp_path),
            base_env=lambda: environ,
        )
        return await execute_generic_completion(
            messages
            or [
                RustSystemMessage(content=text("Be Vibe")),
                RustUserMessage(content=text("Hi")),
            ],
            [
                RustToolDefinition(
                    name=name,
                    description="Runs",
                    parameters={
                        "type": "object",
                        "properties": {"command": {"type": ["string", "null"]}},
                    },
                )
                for name in ("bash", LONG_TOOL)
            ],
            config,
            ProviderCredentialSnapshot(token=None, headers={}, revision="none"),
            LocalModelRoute(model="claude-sonnet-5", thinking="high"),
        )

    return run


@pytest.mark.asyncio
async def test_the_provider_gets_vibes_conversation_and_vibe_its_tool_names(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    thinking: JsonValue = {"type": "thinking", "thinking": "hm", "signature": "c2ln"}
    said: list[RustAssistantPart] = [
        RustReasoningPart(
            content=[RustReasoningTextContent(text="hm")],
            _meta={"vibe_reasoning_payloads": [thinking]},
        ),
        RustModelToolCallPart(
            id="toolu_1",
            name=LONG_TOOL,
            arguments=RustJsonToolArguments(
                value={"command": "pwd"}, raw='{"command": "pwd"}'
            ),
        ),
    ]
    history = [
        RustSystemMessage(content=text("Be Vibe")),
        RustUserMessage(content=text("first")),
        RustAssistantMessage(content=said),
        RustToolMessage(
            tool_call_id="toolu_1",
            name=LONG_TOOL,
            content=text("/x"),
            outcome="success",
        ),
    ]
    async with provider() as served:
        served.answers = [(200, ANSWER)]
        await ask(served, environ, history)
        alias = served.bodies[0]["tools"][1]["name"]
        call = {"type": "tool_use", "id": "toolu_2", "name": alias, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": '{"command":"ls"}'}
        served.answers = [(200, events((call, [delta]), stop="tool_use"))]
        result = await ask(served, environ, history)

    # The second request Claude Code makes on its own never leaves the computer.
    assert len(served.bodies) == 2
    body = served.bodies[0]
    assert [message["role"] for message in body["messages"]] == [
        "user",
        "system",
        "assistant",
        "user",
    ]
    first, notes, reply, last = body["messages"]
    assert [block["text"] for block in first["content"]] == ["first"]
    assert "# Environment" in notes["content"][0]["text"]
    assert "output_config" not in notes
    assert reply["content"][0] == thinking
    assert reply["content"][1]["name"] == alias
    assert [block["type"] for block in last["content"]] == ["tool_result"]
    assert body["output_config"] == {"effort": "high"}
    assert body["system"][-1]["text"] == "Be Vibe"
    assert json.dumps(body).count('"cache_control"') <= 4
    assert len(alias) <= 64
    [part] = [part for part in result.parts if part.type == "tool_call"]
    assert (part.name, part.arguments_json) == (LONG_TOOL, '{"command":"ls"}')
    assert result.usage.output_tokens == 5
    assert "vibe-agent" in served.heads[0]


@pytest.mark.asyncio
async def test_an_overloaded_provider_is_asked_again(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    async with provider() as served:
        served.answers = [(529, b"{}"), (200, ANSWER)]
        result = await ask(served, environ)

    assert result.parts[0].text == "Hello"
    assert len(served.bodies) == 2


@pytest.mark.asyncio
async def test_stopping_the_turn_stops_the_request(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    async with provider() as served:
        served.holds = True
        asking = asyncio.create_task(ask(served, environ))
        async with asyncio.timeout(20):
            while not served.bodies:
                await asyncio.sleep(0.02)
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        await asyncio.wait_for(served.left.wait(), 5)


@pytest.mark.asyncio
async def test_a_variable_that_moves_the_request_elsewhere_is_refused(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    async with provider() as served:
        with pytest.raises(ClaudeCodeError, match="ANTHROPIC_BASE_URL"):
            await ask(served, {**environ, "ANTHROPIC_BASE_URL": "https://x.example"})

    assert served.bodies == []


@pytest.mark.skipif(REAL, reason="only the stand-in can be told what to answer")
@pytest.mark.asyncio
async def test_a_missing_login_and_a_charge_beyond_the_plan_are_explained(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    async with provider() as served:
        with pytest.raises(ClaudeCodeError) as signed_out:
            await ask(
                served,
                {**environ, "STAND_IN_SAYS": "Not logged in · Please run /login"},
            )
        with pytest.raises(ClaudeCodeError, match="usage credits"):
            await ask(served, {**environ, "STAND_IN_OVERAGE": "1"})
        allowed = {"STAND_IN_OVERAGE": "1", "VIBE_CLAUDE_CODE_ALLOW_USAGE_CREDITS": "1"}
        result = await ask(served, {**environ, **allowed})

    assert str(signed_out.value) == LOGIN_HINT
    assert result.parts[0].text == "Hello"


def said(value: str) -> RustUserMessage:
    return RustUserMessage(content=text(value))


def worked(call: str, answer: str) -> list[Any]:
    """A tool call and its result."""
    arguments = RustJsonToolArguments(value={}, raw="{}")
    return [
        RustAssistantMessage(
            content=[RustModelToolCallPart(id=call, name="bash", arguments=arguments)]
        ),
        RustToolMessage(
            tool_call_id=call, name="bash", content=text(answer), outcome="success"
        ),
    ]


def shape(message: dict[str, Any]) -> list[str]:
    return [block.get("text", block["type"]) for block in message["content"]]


@pytest.mark.asyncio
async def test_user_messages_in_a_row_are_sent_as_one(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    system = RustSystemMessage(content=text("Be Vibe"))
    steered = [system, said("first"), *worked("toolu_1", "/x"), said("steer")]
    async with provider() as served:
        await ask(served, environ, steered)
        # The same later, with context that an extension adds after a user message.
        reply = RustAssistantMessage(content=text("done"))
        await ask(served, environ, [*steered, reply, said("next"), said("context")])

    now, later = (
        [shape(each) for each in body["messages"] if each["role"] == "user"]
        for body in served.bodies
    )
    assert now == [["first"], ["tool_result", "steer"]]
    assert later == [*now, ["next", "context"]]
    marked = [
        block.get("text")
        for message in served.bodies[1]["messages"]
        for block in message["content"]
        if "cache_control" in block
    ]
    assert marked == ["steer", "context"]

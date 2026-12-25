"""Model calls through Claude Code, against a local provider.

Claude Code is a small stand-in that speaks its protocol, so the tests need no
installation. With ``VIBE_TEST_CLAUDE_CODE=1`` the installed program runs instead;
the token is made up and the provider is still the local one.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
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
from mistralai_vibe_local_harness.vibe.adapters.generic._anthropic import (
    AnthropicAdapter,
    bound_to,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._bedrock import (
    BedrockAnthropicAdapter,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._claude_code import (
    LOGIN_HINT,
    ClaudeCodeError,
    _reaching_loopback,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._model import (
    LLMChunk,
    LLMMessage,
    Role,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._provider import ProviderView
from mistralai_vibe_local_harness.vibe.adapters.generic._vertex import (
    VertexAnthropicAdapter,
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
        self.signs = False

    def signed(self, body: dict[str, Any]) -> tuple[int, bytes]:
        """An answer with thinking bound to ``body``, or Anthropic's refusal.

        https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks
        The signature says what came before the block: the content, and which other
        thinking block. Each block after the first must follow the same one again.
        """
        before = [body["system"], body.get("tools")]
        last: str | None = None
        for message in body["messages"]:
            for block in message["content"]:
                if block["type"] != "thinking":
                    before.append([message["role"], block])
                    continue
                assert block.keys() == {"type", "thinking", "signature"}
                content, previous = block["signature"].split(":")
                if content != _fingerprint(before) or last not in {None, previous}:
                    return (
                        400,
                        b'{"error": {"message": "bound to a different conversation"}}',
                    )
                last = _fingerprint(block["signature"])
        signature = f"{_fingerprint(before)}:{last or ''}"
        thinking = {"type": "thinking", "thinking": "", "signature": ""}
        return 200, events(
            (
                thinking,
                [
                    {"type": "thinking_delta", "thinking": "hm"},
                    {"type": "signature_delta", "signature": signature},
                ],
            ),
            ({"type": "text", "text": ""}, [{"type": "text_delta", "text": "Hello"}]),
            stop="end_turn",
        )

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
        if self.signs:
            status, body = self.signed(self.bodies[-1])
        else:
            status, body = (
                self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            )
        kind = "text/event-stream" if status == 200 else "application/json"
        writer.write(
            f"HTTP/1.1 {status} X\r\ncontent-type: {kind}\r\nretry-after: 0\r\n"
            f"content-length: {len(body)}\r\nconnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()


def _fingerprint(value: Any) -> str:
    def plain(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items() if k != "cache_control"}
        return [plain(v) for v in value] if isinstance(value, list) else value

    text = json.dumps(plain(value), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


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
    async def run(
        served: Provider,
        environ: dict[str, str],
        messages: Any = None,
        model: str = "claude-sonnet-5",
        style: str = "claude-code",
    ):
        config = LocalRuntimeAdapterConfig(
            provider=style,
            backend="generic",
            api_style=style,
            region="eu-west-3",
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
            LocalModelRoute(model=model, thinking="high"),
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


@pytest.mark.asyncio
async def test_a_message_that_is_a_command_of_claude_code_reaches_the_model(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    system = RustSystemMessage(content=text("Be Vibe"))
    async with provider() as served:
        served.signs = True
        first = [system, said("/compact the list")]
        answer = await ask(served, environ, first, "claude-opus-5-6")
        reply = RustAssistantMessage(content=answer.parts)
        for last in ([said("/cost")], [*worked("toolu_1", "/x"), said("/compact")]):
            await ask(served, environ, [*first, reply, *last], "claude-opus-5-6")

    assert [shape(body["messages"][-1])[-1] for body in served.bodies[1:]] == [
        "/cost",
        "/compact",
    ]
    assert shape(served.bodies[0]["messages"][0]) == ["/compact the list"]
    # Claude Code still counts it as the same conversation, so the thinking is valid.
    assert served.bodies[1]["system"] == served.bodies[0]["system"]
    assert "thinking" in shape(served.bodies[1]["messages"][2])


@pytest.mark.asyncio
async def test_a_proxy_never_sees_what_goes_to_the_relay(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    async with provider() as served, provider() as proxy:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            environ[name] = proxy.url
        environ.pop("no_proxy", None)
        environ["NO_PROXY"] = "corp.example"
        result = await ask(served, environ)

    assert result.parts[0].text == "Hello"
    assert (len(served.bodies), proxy.heads) == (1, [])


def test_the_users_own_proxy_exceptions_stay() -> None:
    loopback = "127.0.0.1,localhost"
    for given, expected in (
        ({}, loopback),
        ({"no_proxy": "a.example, localhost"}, "a.example,localhost,127.0.0.1"),
        ({"NO_PROXY": "a", "no_proxy": "b"}, f"a,b,{loopback}"),
        ({"NO_PROXY": "*"}, "*"),
    ):
        assert _reaching_loopback(given) == {"NO_PROXY": expected, "no_proxy": expected}


@pytest.mark.timeout(60)
@pytest.mark.parametrize("style", ["claude-code", "bedrock-anthropic"])
@pytest.mark.asyncio
async def test_only_thinking_after_a_changed_history_is_left_out(
    environ: dict[str, str], ask: Callable[..., Any], style: str
) -> None:
    history: list[Any] = [RustSystemMessage(content=text("Be Vibe")), said("one")]
    kept: list[list[int]] = []

    async def turn(served: Provider, messages: list[Any]) -> Any:
        """The answer, as a saved session has it. Notes whose thinking was sent."""
        result = await ask(served, environ, messages, "claude-opus-5-6", style)
        replies = [
            each
            for each in served.bodies[-1]["messages"]
            if each["role"] == "assistant"
        ]
        kept.append([
            index for index, each in enumerate(replies) if "thinking" in shape(each)
        ])
        saved = RustAssistantMessage(content=result.parts).model_dump_json(
            by_alias=True
        )
        return RustAssistantMessage.model_validate_json(saved)

    async with provider() as served:
        # Refuses a stale block with HTTP 400, which fails the call.
        served.signs = True
        for question in ("two", "three", "four"):
            history += [await turn(served, history), said(question)]
        # An extension replaces the second question, from now on.
        edited = [*history[:3], said("2"), *history[4:]]
        answer = await turn(served, edited)
        edited += [answer, said("five")]
        history += [answer, said("five")]
        await turn(served, edited)
        # Without the edit the older thinking is right again, and the newer one not.
        await turn(served, history)

    assert kept == [[], [0], [0, 1], [0], [0, 3], [0, 1, 2]]
    assert "vibe_prefix" not in json.dumps(served.bodies)


@pytest.mark.skipif(REAL, reason="only the stand-in can be told the date")
@pytest.mark.asyncio
async def test_thinking_is_left_out_when_claude_code_tells_another_date(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    history = [RustSystemMessage(content=text("Be Vibe")), said("one")]
    async with provider() as served:
        served.signs = True
        answer = await ask(served, environ, history, "claude-opus-5-6")
        reply = RustAssistantMessage(content=answer.parts)
        environ["STAND_IN_TODAY"] = "Tuesday"
        await ask(served, environ, [*history, reply, said("two")], "claude-opus-5-6")

    assert shape(served.bodies[1]["messages"][2]) == ["Hello"]


@pytest.mark.asyncio
async def test_thinking_without_a_digest_is_sent_as_before(
    environ: dict[str, str], ask: Callable[..., Any]
) -> None:
    thinking: JsonValue = {"type": "thinking", "thinking": "hm", "signature": "c2ln"}
    reasoning = RustReasoningPart(
        content=[RustReasoningTextContent(text="hm")],
        _meta={"vibe_reasoning_payloads": [thinking]},
    )
    reply = RustAssistantMessage(content=[reasoning, *text("Hello")])
    async with provider() as served:
        history = [said("one"), reply, said("two")]
        await ask(served, environ, history, "claude-opus-5-6")

    [sent] = [
        each for each in served.bodies[0]["messages"] if each["role"] == "assistant"
    ]
    assert sent["content"][0] == thinking


ASKED = [LLMMessage(role=Role.user, content="one")]
ANSWERED = LLMMessage(role=Role.user, content="two")


def reply(adapter: AnthropicAdapter, *blocks: dict[str, Any]) -> LLMMessage:
    """What Vibe keeps of an answer to ``ASKED`` with ``blocks``."""
    chunk = LLMChunk(message=LLMMessage(role=Role.assistant))
    for index, block in enumerate(blocks):
        for event in (
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_stop", "index": index},
        ):
            chunk += adapter.parse_response(event)
    said = "".join(block.get("text", "") for block in blocks)
    message = chunk.message.model_copy(update={"content": said or None})
    _, prefix = replayed(adapter, ASKED)
    message = adapter.finish_message(message)
    return message if prefix is None else bound_to(message, prefix)


def replayed(
    adapter: AnthropicAdapter, messages: list[LLMMessage]
) -> tuple[list[dict[str, Any]], str | None]:
    request = adapter.prepare_request(
        model_name="claude-opus-5-6",
        messages=messages,
        temperature=1.0,
        tools=None,
        max_tokens=1000,
        tool_choice=None,
        enable_streaming=True,
        provider=ProviderView(
            name="p", api_base="", region="eu-west-3", project_id="project"
        ),
        thinking="high",
    )
    assert b"vibe_prefix" not in request.body
    return json.loads(request.body)["messages"], request.prefix


def thought(value: str, *, narrates: bool = False) -> dict[str, Any]:
    header = b"\x42\x09narration" if narrates else b"\x42\x08thinking"
    signature = base64.b64encode(header + value.encode()).decode()
    return {"type": "thinking", "thinking": value, "signature": signature}


def test_narration_that_was_edited_is_not_sent_from_the_thinking() -> None:
    adapter = AnthropicAdapter()
    hidden, narration = thought("hm"), thought("I look. ", narrates=True)
    kept = reply(adapter, hidden, narration, {"type": "text", "text": "Done."})
    assert kept.content == "I look. Done."

    messages, _ = replayed(adapter, [*ASKED, kept, ANSWERED])
    assert messages[1]["content"] == [
        hidden,
        narration,
        {"type": "text", "text": "Done."},
    ]

    edited = kept.model_copy(update={"content": "pruned"})
    messages, _ = replayed(adapter, [*ASKED, edited, ANSWERED])
    assert messages[1]["content"] == [{"type": "text", "text": "pruned"}]

    # Never shown as text, so nothing says that it was edited.
    apart = kept.model_copy(
        update={"content": "Done.", "reasoning_content": "hmI look. "}
    )
    messages, _ = replayed(adapter, [*ASKED, apart, ANSWERED])
    assert messages[1]["content"][:2] == [hidden, narration]


def test_narration_after_a_changed_history_is_sent_as_text() -> None:
    adapter = BedrockAnthropicAdapter()
    narration = thought("I look. ", narrates=True)
    kept = reply(adapter, thought("hm"), narration, {"type": "text", "text": "Done."})

    changed = LLMMessage(role=Role.user, content="1")
    messages, _ = replayed(adapter, [changed, kept, ANSWERED])

    assert [block.get("text") for block in messages[1]["content"]] == [
        "I look. ",
        "Done.",
    ]


def test_thinking_that_came_after_text_is_not_sent_before_it() -> None:
    adapter = BedrockAnthropicAdapter()
    first, second = thought("hm"), thought("so")
    kept = reply(adapter, first, {"type": "text", "text": "Done."}, second)

    messages, _ = replayed(adapter, [*ASKED, kept, ANSWERED])

    assert messages[1]["content"] == [first, {"type": "text", "text": "Done."}]


def test_vertex_leaves_stale_thinking_out_too(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = VertexAnthropicAdapter()
    monkeypatch.setattr(adapter, "credentials", SimpleNamespace(access_token="token"))
    kept = reply(adapter, thought("hm"), {"type": "text", "text": "Done."})

    same, _ = replayed(adapter, [*ASKED, kept, ANSWERED])
    changed, _ = replayed(adapter, [ANSWERED, kept, ANSWERED])

    assert shape(same[1]) == ["thinking", "Done."]
    assert shape(changed[1]) == ["Done."]

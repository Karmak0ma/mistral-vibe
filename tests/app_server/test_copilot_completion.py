"""The requests for a GitHub Copilot plan: what pi sends, and nothing Copilot refuses."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
import json
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustReasoningPart,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe._credentials import ProviderCredentialSnapshot
from mistralai_vibe_local_harness.vibe.adapters._tool_call_finish import (
    CompletionSource,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._copilot import (
    CopilotChatAdapter,
    CopilotMessagesAdapter,
    CopilotResponsesAdapter,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._execute import (
    _to_completion_result,
    _to_llm_message,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._model import (
    FunctionCall,
    ImageAttachment,
    InlineImageSource,
    LLMChunk,
    LLMMessage,
    Role,
    StopInfo,
    ToolCall,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._provider import ProviderView
from mistralai_vibe_local_harness.vibe.completion_profile import WireFormat

_TOKEN = "tid=1;exp=2;proxy-ep=proxy.business.githubcopilot.com;st=dotcom"
_PROVIDER = ProviderView(
    name="copilot",
    api_base="https://api.individual.githubcopilot.com",
    reasoning_field_name="reasoning_text",
)
_ASKED = [
    LLMMessage(role=Role.system, content="Be Vibe"),
    LLMMessage(role=Role.user, content="Hi"),
]
_WORKING = [
    *_ASKED,
    LLMMessage(
        role=Role.assistant,
        reasoning_content="Hm",
        reasoning_payloads=[{"type": "reasoning_opaque", "data": "sealed"}],
        tool_calls=[
            ToolCall(id="1", index=0, function=FunctionCall(name="ls", arguments="{}"))
        ],
    ),
    LLMMessage(role=Role.tool, content="a.py", name="ls", tool_call_id="1"),
]


def _send(
    adapter: Any, model: str, messages: Sequence[LLMMessage], thinking: str = "high"
) -> tuple[str, dict[str, str], dict[str, Any]]:
    request = adapter.prepare_request(
        model_name=model,
        messages=messages,
        temperature=1.0,
        tools=None,
        max_tokens=64_000,
        tool_choice=None,
        enable_streaming=True,
        provider=_PROVIDER,
        api_key=_TOKEN,
        thinking=thinking,
    )
    headers = adapter.sign(
        url="",
        headers={**request.headers, "user-agent": "Mistral-Vibe"},
        body=request.body,
        credential=ProviderCredentialSnapshot(token=_TOKEN, headers={}, revision="r"),
        provider=_PROVIDER,
        now=datetime.now(UTC),
    )
    return (
        f"{request.base_url}{request.endpoint}",
        {name.lower(): value for name, value in headers.items()},
        json.loads(request.body),
    )


@pytest.mark.parametrize(
    ("adapter", "model", "path"),
    [
        (CopilotMessagesAdapter, "claude-opus-5.5", "/v1/messages"),
        (CopilotResponsesAdapter, "gpt-6.2-sol", "/responses"),
        (CopilotChatAdapter, "gemini-4-neon", "/chat/completions"),
    ],
)
def test_each_api_is_asked_at_the_address_and_by_the_name_copilot_knows(
    adapter: type, model: str, path: str
) -> None:
    url, headers, body = _send(adapter(), model, _ASKED)

    assert url == f"https://api.business.githubcopilot.com{path}"
    assert headers["authorization"] == f"Bearer {_TOKEN}"
    assert "x-api-key" not in headers
    assert headers["user-agent"] == "GitHubCopilotChat/0.35.0"
    assert headers["copilot-integration-id"] == "vscode-chat"
    assert headers["x-initiator"] == "user"
    assert "copilot-vision-request" not in headers
    assert body["model"] == model

    seen = LLMMessage(
        role=Role.tool,
        tool_call_id="1",
        images=[
            ImageAttachment(source=InlineImageSource(data="AA"), mime_type="image/png")
        ],
    )
    _, headers, _ = _send(adapter(), model, [*_WORKING, seen])
    assert headers["x-initiator"] == "agent"
    assert headers["copilot-vision-request"] == "true"


def test_claude_gets_the_thinking_of_its_kind_and_no_foreign_beta() -> None:
    _, headers, body = _send(CopilotMessagesAdapter(), "claude-opus-5.5", _ASKED)
    assert body["thinking"]["type"] == "adaptive"
    assert body["thinking"]["block_binding"]
    assert headers["anthropic-beta"] == "thinking-binding-controls-2026-08-01"

    _, headers, body = _send(CopilotMessagesAdapter(), "claude-haiku-4.5", _ASKED)
    assert body["thinking"]["type"] == "enabled"
    assert headers["anthropic-beta"] == "interleaved-thinking-2025-05-14"

    _, headers, _ = _send(CopilotMessagesAdapter(), "claude-sonnet-5", _ASKED)
    assert "anthropic-beta" not in headers


def test_gpt_shows_its_thinking_and_off_sends_no_effort() -> None:
    _, _, body = _send(CopilotResponsesAdapter(), "gpt-6-sol", _ASKED)
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    assert body["input"][0]["role"] == "developer"

    _, _, body = _send(CopilotResponsesAdapter(), "gpt-6-sol", _ASKED, "off")
    assert "reasoning" not in body


def test_gemini_gets_its_sealed_thinking_back() -> None:
    adapter = CopilotChatAdapter()
    chunks = [
        {"reasoning_text": "Let me ", "reasoning_opaque": "first"},
        {"reasoning_text": "look", "reasoning_opaque": "last"},
        {"content": "Done"},
    ]
    first, *rest = [
        adapter.parse_response({"choices": [{"delta": delta}]}, _PROVIDER).message
        for delta in chunks
    ]
    for chunk in rest:
        first += chunk
    answer = adapter.finish_message(first)
    assert answer.reasoning_content == "Let me look"

    _, _, body = _send(CopilotChatAdapter(), "gemini-4-neon", [*_ASKED, answer])
    assert body["messages"][-1] == {
        "role": "assistant",
        "content": "Done",
        "reasoning_text": "Let me look",
        "reasoning_opaque": "last",
    }
    assert "temperature" not in body


def test_sealed_thinking_goes_back_only_to_the_model_it_came_from() -> None:
    """Another one refuses the request, which would end a conversation at a change
    of model.
    """
    sealed = {"type": "reasoning_opaque", "data": "sealed"}
    result = _to_completion_result(
        LLMChunk(
            message=LLMMessage(
                role=Role.assistant, reasoning_content="Hm", reasoning_payloads=[sealed]
            ),
            stop=StopInfo(reason="stop"),
        ),
        wire=WireFormat.OPENAI_CHAT,
        usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        source=CompletionSource(provider="copilot-chat", model="gemini-4-neon"),
    )
    [thinking] = result.parts
    assert isinstance(thinking, RustReasoningPart)
    answer = RustAssistantMessage(content=[thinking])

    same = _to_llm_message(answer, "copilot-chat", "gemini-4-neon")
    other = _to_llm_message(answer, "copilot-chat", "gemini-4-hydrogen")

    assert same.reasoning_payloads == [sealed]
    assert other.reasoning_payloads is None
    assert other.reasoning_content == "Hm"

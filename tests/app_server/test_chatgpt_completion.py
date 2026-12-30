"""The request for a ChatGPT subscription, which takes less than the public API."""

from __future__ import annotations

import json
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustMessage,
    RustTextContentBlock,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe import (
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    ProviderCredentialSnapshot,
)
from mistralai_vibe_local_harness.vibe.adapters.generic import _execute
from mistralai_vibe_local_harness.vibe.adapters.generic._model import (
    AvailableFunction,
    AvailableTool,
    LLMMessage,
    Role,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._openai_chatgpt import (
    OpenAIChatGPTAdapter,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._provider import ProviderView


def test_the_request_has_only_what_a_subscription_takes() -> None:
    tool = AvailableTool(
        function=AvailableFunction(name="bash", description="Runs", parameters={})
    )

    request = OpenAIChatGPTAdapter().prepare_request(
        model_name="gpt-6.2-sol",
        messages=[
            LLMMessage(role=Role.system, content="Be Vibe"),
            LLMMessage(role=Role.user, content="Hi"),
        ],
        temperature=1.0,
        top_p=0.9,
        tools=[tool],
        max_tokens=100,
        tool_choice=None,
        enable_streaming=True,
        provider=ProviderView(name="chatgpt", api_base="https://api.openai.com/v1"),
        api_key="token",
        thinking="high",
    )

    body = json.loads(request.body)
    assert body.keys() == {"model", "input", "store", "include", "reasoning", "stream"}
    assert (body["store"], body["stream"]) == (False, True)
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    [tools, system, user] = body["input"]
    assert tools["type"] == "additional_tools"
    assert [each["name"] for each in tools["tools"]] == ["bash"]
    assert [system["role"], user["role"]] == ["developer", "user"]
    assert request.headers["Authorization"] == "Bearer token"


async def _sent(
    monkeypatch: pytest.MonkeyPatch, metadata: dict[str, str] | None
) -> tuple[dict[str, str], dict[str, Any]]:
    """The headers and the body of one completion, which is not sent."""
    sent: dict[str, Any] = {}

    class _NotSentError(Exception):
        pass

    async def capture(**request: Any) -> None:
        sent.update(request)
        raise _NotSentError

    monkeypatch.setattr(_execute, "_complete_once", capture)
    messages: list[RustMessage] = [
        RustUserMessage(content=[RustTextContentBlock(text="Hi")])
    ]
    with pytest.raises(_NotSentError):
        await _execute.execute_generic_completion(
            messages,
            [],
            LocalRuntimeAdapterConfig(
                provider="chatgpt",
                backend="generic",
                api_style="openai-chatgpt",
                base_url="https://api.openai.com/v1",
                active_model=LocalModelRoute(model="gpt-6.2-sol"),
            ),
            ProviderCredentialSnapshot(token="token", headers={}, revision="a"),
            metadata=metadata,
        )
    return sent["headers"], json.loads(sent["body"])


@pytest.mark.asyncio
async def test_the_requests_of_a_session_share_a_prompt_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = "s" * 70

    headers, body = await _sent(monkeypatch, {"session_id": session})

    # OpenAI refuses a longer key.
    assert body["prompt_cache_key"] == "s" * 64
    assert headers["session-id"] == headers["x-client-request-id"] == session


@pytest.mark.asyncio
async def test_a_request_without_a_session_names_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers, body = await _sent(monkeypatch, None)

    assert "prompt_cache_key" not in body
    assert not {"session-id", "x-client-request-id"} & headers.keys()

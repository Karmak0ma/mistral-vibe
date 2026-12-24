"""The request for a ChatGPT subscription, which takes less than the public API."""

from __future__ import annotations

import json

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

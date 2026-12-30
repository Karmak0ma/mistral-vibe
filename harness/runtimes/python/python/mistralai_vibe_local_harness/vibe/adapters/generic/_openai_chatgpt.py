"""OpenAI's Responses API as it is for a ChatGPT subscription.

"Sign in with ChatGPT" reaches the public API, but not all of it:
https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations.
"""

from __future__ import annotations

import json
from typing import Any

from mistralai_vibe_local_harness.vibe.adapters.generic._base import PreparedRequest
from mistralai_vibe_local_harness.vibe.adapters.generic._openai_responses import (
    OpenAIResponsesAdapter,
    name_session,
)

_REFUSED_FIELDS = ("max_output_tokens", "temperature", "top_p")


class OpenAIChatGPTAdapter(OpenAIResponsesAdapter):
    def prepare_request(self, **request: Any) -> PreparedRequest:
        prepared = super().prepare_request(**request)
        payload = json.loads(prepared.body)
        for field in _REFUSED_FIELDS:
            payload.pop(field, None)
        items = [
            {**item, "role": "developer"} if item.get("role") == "system" else item
            for item in payload["input"]
        ]
        if tools := payload.pop("tools", None):
            # Functions are refused in ``tools`` itself.
            items.insert(
                0, {"type": "additional_tools", "role": "developer", "tools": tools}
            )
        payload["input"] = items
        if "reasoning" in payload:
            # Without it the user sees nothing of the model's thinking.
            payload["reasoning"]["summary"] = "auto"
        headers = prepared.headers | name_session(
            payload, request["provider"].session_id
        )
        body = json.dumps(payload, ensure_ascii=False).encode()
        return prepared._replace(headers=headers, body=body)


__all__ = ["OpenAIChatGPTAdapter"]

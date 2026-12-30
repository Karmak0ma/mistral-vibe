"""The models of a GitHub Copilot plan, as pi asks for them.

Copilot has one address and three APIs, and each model answers on one: Anthropic's
Messages, OpenAI's Responses or Chat Completions. GitHub gives no other program access
to them, so these requests carry the identity of Copilot Chat in VS Code, as pi's do.
The user chose this knowing it; see docs/adr/0026-provider-accounts.md.

Follows ``github-copilot.ts`` and ``github-copilot-headers.ts`` of pi (MIT). Keep to
what pi sends: it is known to work, and Copilot refuses some of what the vendors take.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import re
from typing import Any

from mistralai_vibe_local_harness.vibe.adapters.generic._anthropic import (
    THINKING_BINDING_BETA,
    AnthropicAdapter,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._base import (
    APIAdapter,
    PreparedRequest,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._model import LLMMessage, Role
from mistralai_vibe_local_harness.vibe.adapters.generic._openai_chat import (
    OpenAIAdapter,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._openai_responses import (
    OpenAIResponsesAdapter,
    name_session,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._provider import ProviderView
from mistralai_vibe_local_harness.vibe.completion_profile.known_models import (
    find_known_model,
)

COPILOT_HEADERS = {
    "User-Agent": "GitHubCopilotChat/0.35.0",
    "Editor-Version": "vscode/1.107.0",
    "Editor-Plugin-Version": "copilot-chat/0.35.0",
    "Copilot-Integration-Id": "vscode-chat",
}

_INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"
_OPAQUE = "reasoning_opaque"


def copilot_api_base(token: str) -> str | None:
    """The address for this account, which its token names; it differs per plan."""
    named = re.search(r"proxy-ep=(?:proxy\.)?([A-Za-z0-9.-]+)", token)
    return f"https://api.{named[1]}" if named else None


class _CopilotAdapter(APIAdapter):
    """What the three APIs have in common. Goes before the adapter of the API."""

    def prepare_request(self, **request: Any) -> PreparedRequest:
        messages: list[LLMMessage] = request["messages"]
        token = request.get("api_key") or ""
        prepared = super().prepare_request(**request)  # type: ignore[safe-super]
        payload = json.loads(prepared.body)
        self._adjust(payload)
        headers = {
            name: value
            for name, value in prepared.headers.items()
            if name.lower() not in {"x-api-key", "authorization"}
        }
        headers |= {
            "Authorization": f"Bearer {token}",
            # Copilot counts what a user asked apart from what the agent goes on with.
            "X-Initiator": "user" if messages[-1].role == Role.user else "agent",
            "Openai-Intent": "conversation-edits",
        }
        if any(message.images for message in messages):
            headers["Copilot-Vision-Request"] = "true"
        return prepared._replace(
            headers=headers,
            body=json.dumps(payload, ensure_ascii=False).encode(),
            base_url=copilot_api_base(token) or "",
        )

    def _adjust(self, payload: dict[str, Any]) -> None:
        raise NotImplementedError

    def sign(self, *, headers: Mapping[str, str], **_: Any) -> dict[str, str]:
        # Here and not in ``prepare_request``: Vibe puts its own User-Agent and session
        # headers on after that, and Copilot answers by who asks.
        replaced = {"x-affinity", *(name.lower() for name in COPILOT_HEADERS)}
        kept = {
            name: value
            for name, value in headers.items()
            if name.lower() not in replaced and not name.lower().startswith("x-vibe-")
        }
        return kept | COPILOT_HEADERS


class CopilotMessagesAdapter(_CopilotAdapter, AnthropicAdapter):
    def prepare_request(self, **request: Any) -> PreparedRequest:
        # Copilot writes ``claude-opus-5.5``; what Vibe knows of the models is under
        # Anthropic's ``claude-opus-5-5``.
        model = request["model_name"]
        plain = model.replace(".", "-")
        known = find_known_model(plain)
        if known is not None and known.reasoning is not None:
            request["reasoning_support"] = known.reasoning
        prepared = super().prepare_request(**{**request, "model_name": plain})
        payload = json.loads(prepared.body)
        payload["model"] = model
        # Copilot refuses a request with a beta it does not have.
        thinking = payload.get("thinking", {})
        betas = []
        if thinking.get("type") == "enabled":
            betas.append(_INTERLEAVED_THINKING_BETA)
        if "block_binding" in thinking:
            betas.append(THINKING_BINDING_BETA)
        headers = dict(prepared.headers)
        del headers["anthropic-beta"]
        if betas:
            headers["anthropic-beta"] = ",".join(betas)
        return prepared._replace(
            headers=headers, body=json.dumps(payload, ensure_ascii=False).encode()
        )

    def _adjust(self, payload: dict[str, Any]) -> None:
        pass


class CopilotResponsesAdapter(_CopilotAdapter, OpenAIResponsesAdapter):
    def prepare_request(self, **request: Any) -> PreparedRequest:
        prepared = super().prepare_request(**request)
        payload = json.loads(prepared.body)
        session = name_session(payload, request["provider"].session_id)
        return prepared._replace(
            headers=prepared.headers | session,
            body=json.dumps(payload, ensure_ascii=False).encode(),
        )

    def _adjust(self, payload: dict[str, Any]) -> None:
        for item in payload["input"]:
            if item.get("role") == "system":
                item["role"] = "developer"
        reasoning = payload.get("reasoning")
        if reasoning is None:
            return
        if reasoning["effort"] == "none":
            # Copilot has no such effort: without the field it takes its own.
            del payload["reasoning"]
        else:
            # Without it the user sees nothing of the model's thinking.
            reasoning["summary"] = "auto"


class CopilotChatAdapter(_CopilotAdapter, OpenAIAdapter):
    """Gemini's thinking comes with an opaque value, which goes back with its text."""

    def _adjust(self, payload: dict[str, Any]) -> None:
        payload.pop("temperature", None)
        payload.pop("top_p", None)

    def _convert_message(
        self, msg: LLMMessage, provider: ProviderView, *, replay_thinking: bool
    ) -> dict[str, Any]:
        converted = super()._convert_message(msg, provider, replay_thinking=False)
        converted.pop(provider.reasoning_field_name, None)
        converted.pop("name", None)
        for call in converted.get("tool_calls", []):
            call.pop("index", None)
        for payload in msg.reasoning_payloads or []:
            if payload.get("type") == _OPAQUE:
                converted[provider.reasoning_field_name] = msg.reasoning_content or ""
                converted[_OPAQUE] = payload["data"]
        return converted

    def _reasoning_from_api(
        self, msg_dict: dict[str, Any], field_name: str
    ) -> dict[str, Any]:
        opaque = msg_dict.pop(_OPAQUE, None)
        msg_dict = super()._reasoning_from_api(msg_dict, field_name)
        if opaque:
            msg_dict["reasoning_payloads"] = [{"type": _OPAQUE, "data": opaque}]
        return msg_dict

    def finish_message(self, message: LLMMessage) -> LLMMessage:
        # One value per piece of thinking; the last one stands for all, as in VS Code.
        return message.model_copy(
            update={
                "reasoning_payloads": (message.reasoning_payloads or [])[-1:] or None
            }
        )


__all__ = [
    "COPILOT_HEADERS",
    "CopilotChatAdapter",
    "CopilotMessagesAdapter",
    "CopilotResponsesAdapter",
    "copilot_api_base",
]

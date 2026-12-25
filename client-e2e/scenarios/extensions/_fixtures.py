"""Server state and events of a runtime with Python extensions."""

from __future__ import annotations

from typing import Any

from e2e.app_server.events import SESSION_ID
from e2e.app_server.scenario import AppServerEvent

ALT_S = "\x1bs"
CTRL_C = "\x03"
ESCAPE = "\x1b[27u"
DOWN = "\x1b[B"


def extensions(
    *commands: dict[str, Any],
    shown: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Handshake of a server with these extension commands, showing `shown` from the start."""
    runtime = {"extensionsActive": True, "extensionCommands": list(commands)}
    return {
        "runtime/read": {"runtime": {**runtime, "config": config or {}}},
        "extensions/ui/read": shown or state(),
        "extensions/ui/answer": {},
        "extensions/ui/input": {},
    }


def state(**parts: Any) -> dict[str, Any]:
    """All that extensions show; `parts` name what is there."""
    empty = {"status": [], "dialogs": [], "panels": [], "screen": None}
    return {"sessionId": SESSION_ID, **empty, **parts}


def updated(**parts: Any) -> AppServerEvent:
    return {"method": "extensions/ui/updated", "params": state(**parts)}


def span(text: str, style: str = "") -> dict[str, str]:
    return {"text": text, "style": style}


def line(*left: dict[str, str] | str, right: str = "", **more: Any) -> dict[str, Any]:
    """A row of spans; `more` is `selected` or `command`."""
    spans = [span(part) if isinstance(part, str) else part for part in left]
    return {
        "kind": "line",
        "left": spans,
        "right": [span(right, "muted")] if right else [],
        **more,
    }


def meter(fraction: float, style: str) -> dict[str, Any]:
    return {"kind": "meter", "fraction": fraction, "style": style}


def card(revision: int, title: str, **parts: Any) -> dict[str, Any]:
    """The change that gives a tool call this card; `parts` are `rows`, `expanded` and `background`."""
    shown = {"title": [span(f"[{title}]", "bold accent"), span(" to staging")]}
    return {"revision": revision, "card": {**shown, "rows": [], **parts}}


def with_call(call_id: str, effect: AppServerEvent) -> AppServerEvent:
    """`effect` as the tool call `call_id`, which a card names."""
    effect["params"]["entry"]["toolCallId"] = call_id
    return effect

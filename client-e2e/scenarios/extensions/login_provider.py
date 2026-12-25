"""`/login` asks which provider to sign in to, and says which models it brought."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from scenarios.extensions._fixtures import DOWN, extensions, updated

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}

_DIALOG = {
    "id": "dialog-1",
    "extension": "accounts",
    "title": "Sign in to",
    "detail": "",
    "options": [
        "Mistral",
        "Claude subscription (through Claude Code)",
        "ChatGPT subscription",
        "GitHub Copilot subscription",
        "Anthropic API key",
        "OpenAI API key",
    ],
}

handshake = {
    **extensions({"name": "login", "description": "Sign in to a model provider"}),
    "extensions/command": {
        "deferUntil": "extensions/ui/answer",
        "text": "Vibe can use your Claude max plan now. /model has its 4 models (claude-code/...).",
        "then": "reload",
    },
}
on_request = {
    "extensions/command": [updated(dialogs=[_DIALOG])],
    "extensions/ui/answer": [updated()],
}
request_methods = {"extensions/command", "extensions/ui/answer", "config/reload"}
screen_contains = (
    "Vibe can use your Claude max plan now.",
    "Configuration reloaded",
)

# A dialog takes no key for its first half second.
timeline: Timeline = ["/login", "\r", take_snapshot(), advance(500), DOWN, "\r"]

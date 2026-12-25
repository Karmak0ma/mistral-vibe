"""A command's dialog takes the place of the prompt, and the command goes on with the answer."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from scenarios.extensions._fixtures import DOWN, extensions, updated

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}

_DIALOG = {
    "id": "dialog-1",
    "extension": "deploy",
    "title": "Where to?",
    "detail": "Production takes 10 minutes.",
    "options": ["staging", "production"],
}

handshake = {
    **extensions({"name": "deploy", "description": "Deploy the project"}),
    "extensions/command": {
        "deferUntil": "extensions/ui/answer",
        "text": "Deployed to production.",
    },
}
on_request = {
    "extensions/command": [updated(dialogs=[_DIALOG])],
    "extensions/ui/answer": [updated()],
}
request_methods = {"extensions/command", "extensions/ui/answer"}
screen_contains = ("Deployed to production.",)
screen_excludes = ("Where to?",)

# A dialog takes no key for its first half second.
timeline: Timeline = ["/deploy now", "\r", take_snapshot(), advance(500), DOWN, "\r"]

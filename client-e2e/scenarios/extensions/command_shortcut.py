"""A shortcut runs its extension's command, which shows a text and sends a prompt; the popup names the key."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.extensions._fixtures import ALT_S, ESCAPE, extensions

handshake = {
    **extensions(
        {
            "name": "summary",
            "description": "Summarize the work",
            "inputHint": "[words]",
            "shortcut": "alt+s",
        }
    ),
    "extensions/command": {
        "text": "Asked for a summary.",
        "prompt": "Summarize what you did.",
    },
}
request_methods = {"extensions/command"}
screen_contains = ("Asked for a summary.", "Summarize what you did.")

timeline: Timeline = ["/summ", take_snapshot(), ESCAPE * 3, ALT_S]

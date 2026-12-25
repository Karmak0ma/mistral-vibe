"""An extension's status text stands in the footer and its panel beside the conversation, where a click on a row runs a command."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import click
from scenarios.extensions._fixtures import extensions, line, meter, span, state

_PANELS = [
    {
        "extension": "agents",
        "title": "Agents",
        "rows": [
            line(
                span("● ", "success"),
                "explore reads the documentation of the project",
                command="agents open 3",
            ),
            line("tokens", right="12k of 200k"),
            meter(0.35, "warning"),
        ],
    },
    {"extension": "todo", "title": "Files", "rows": [line("app.py", right="+10 -2")]},
]

handshake = {
    **extensions(
        {"name": "agents", "description": "Show the agents"},
        shown=state(status=["2 agents", "saved 40k"], panels=_PANELS),
    ),
    "extensions/command": {"text": "Opened agent 3."},
}
request_methods = {"extensions/ui/read", "extensions/command"}
screen_contains = ("Opened agent 3.", "2 agents · saved 40k")

# The second row of the panel, where the text of its first line wraps.
timeline: Timeline = [take_snapshot(), click(90, 3)]

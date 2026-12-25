"""A terminal under 100 columns hides the panels of extensions, and the status text stays."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from scenarios.extensions._fixtures import extensions, line, state

_PANEL = {"extension": "agents", "title": "Agents", "rows": [line("explore")]}

handshake = extensions(shown=state(status=["2 agents"], panels=[_PANEL]))
screen_contains = ("2 agents",)
screen_excludes = ("Agents", "explore")
timeline: Timeline = [resize(40, 99)]

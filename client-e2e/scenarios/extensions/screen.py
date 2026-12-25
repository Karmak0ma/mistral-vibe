"""An extension's screen takes the place of the conversation and hears its size, keys and clicks; Ctrl+C closes it."""

from __future__ import annotations

from typing import Any

from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import click
from scenarios.extensions._fixtures import CTRL_C, DOWN, extensions, line, updated

_FILES = ("app.py", "README.md", "tests/test_app.py")


def _screen(chosen: int) -> dict[str, Any]:
    rows = [
        line(name, right="+10", selected=index == chosen)
        for index, name in enumerate(_FILES)
    ]
    return {"id": "screen-1", "extension": "browser", "title": "Files", "rows": rows}


handshake = {
    **extensions({"name": "files", "description": "Browse the files"}),
    "extensions/command": {},
}
on_request = {
    "extensions/command": [updated(screen=_screen(0))],
    # Its size, the key and the click.
    "extensions/ui/input": {
        "calls": [[], [updated(screen=_screen(1))], [updated(screen=_screen(2))], []]
    },
}
request_methods = {"extensions/ui/input"}
screen_contains = ("Type /help for more information",)
screen_excludes = ("README.md",)

timeline: Timeline = ["/files", "\r", DOWN, take_snapshot(), click(4, 5), CTRL_C]

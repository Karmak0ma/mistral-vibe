"""An extension's card stands for a tool call: its rows while closed, more after a click on it."""

from __future__ import annotations

from e2e.app_server.events import bash, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import click
from scenarios.extensions._fixtures import (
    card,
    extensions,
    line,
    meter,
    span,
    updated,
    with_call,
)

_DONE = line(span(" DONE ", "bold text on success"), " 3 files", right="12 s")
_CARD = card(
    1,
    "deploy",
    rows=[_DONE, meter(1.0, "success")],
    expanded=[
        _DONE,
        {"kind": "markdown", "text": "Uploaded **three** files:\n\n- `app.py`"},
        {
            "kind": "diff",
            "old": "retries = 1\ntimeout = 5",
            "new": "retries = 3\ntimeout = 5",
            "path": "app.py",
            "startLine": 41,
        },
    ],
    background="surface",
)

handshake = extensions()
screen_contains = ("Uploaded three files:", "+ retries = 3")
# What the model reads shows nowhere, as the card has rows of its own for that.
screen_excludes = ("uploaded to host-3",)

timeline: Timeline = [
    "deploy it",
    "\r",
    turn_started(),
    user_msg("deploy it"),
    with_call("call-1", bash("deploy", "uploaded to host-3")),
    updated(cards={"call-1": _CARD}),
    turn_completed(),
    {"release": 6},
    take_snapshot("closed"),
    click(6, 11),
    take_snapshot("opened"),
]

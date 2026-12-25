"""A drag over a card copies the text of its diff without line numbers and signs."""

from __future__ import annotations

from e2e.app_server.events import bash, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline
from e2e.pty.mouse import drag
from scenarios.extensions._fixtures import (
    card,
    extensions,
    line,
    updated,
    with_call,
)

_DIFF = {
    "kind": "diff",
    "old": "retries = 1",
    "new": "retries = 3",
    "path": "app.py",
    "startLine": 41,
}
_CARD = card(1, "deploy", rows=[line("3 files"), _DIFF])

env = {"SSH_TTY": "/dev/pts/0"}
handshake = extensions()
expected_clipboard = "[deploy] to staging\n3 files\nretries = 1\nretries = 3"
screen_contains = ("41 - retries = 1",)

timeline: Timeline = [
    "deploy it",
    "\r",
    turn_started(),
    user_msg("deploy it"),
    with_call("call-1", bash("deploy")),
    updated(cards={"call-1": _CARD}),
    turn_completed(),
    {"release": 6},
    drag((1, 11), (60, 14)),
]

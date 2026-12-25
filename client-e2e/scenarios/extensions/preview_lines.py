"""With `transcript_preview_lines` each call shows some lines of its result, a command its last ones, and a click shows all."""

from __future__ import annotations

from e2e.app_server.events import (
    bash,
    read_file,
    reasoning,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import click
from scenarios.extensions._fixtures import card, extensions, line, updated, with_call

_OUTPUT = "\n".join(f"test {number} passed" for number in range(1, 10))
_SOURCE = "\n".join(f"value_{number} = {number}" for number in range(1, 9))
# A card starts closed here too.
_CARD = card(1, "deploy", rows=[line("3 files")], expanded=[line("app.py")])

handshake = extensions(
    config={"transcriptPreviewLines": 3, "showThinkingNodes": True}
)
screen_contains = ("test 1 passed", "test 9 passed", "3 files")
screen_excludes = ("app.py",)

timeline: Timeline = [
    "check it",
    "\r",
    turn_started(),
    user_msg("check it"),
    reasoning("The tests come first."),
    bash("make test", _OUTPUT),
    read_file("values.txt", _SOURCE, 8),
    with_call("call-1", bash("deploy", "uploaded")),
    updated(cards={"call-1": _CARD}),
    turn_completed(),
    {"release": 9},
    take_snapshot(),
    click(6, 14),
]

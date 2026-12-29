"""A theme of the user gives prompts, thinking and tool calls backgrounds of their own, with a blank row above and below a call's text, and its prompts a block in place of the line below and no `>`."""

from __future__ import annotations

import atexit
from pathlib import Path
import shutil
import tempfile

from e2e.app_server.config import MINIMAL_HOME_CONFIG
from e2e.app_server.events import (
    assistant_msg,
    bash,
    bash_failed,
    edit_file,
    reasoning,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.extensions._fixtures import card, extensions, line, updated, with_call

_THEME = """
extends = "textual-dark"

[colors]
prompt_mark = false

[blocks]
user = "#1f3a4d"
user_text = "#ffffff"
thinking = "#2a2233"
thinking_text = "#b0a0c0"
tool = "#1d3326"
tool_error = "#4a1f26"
"""


def _home() -> str:
    home = tempfile.mkdtemp(prefix="e2e_theme_blocks_")
    atexit.register(shutil.rmtree, home, True)
    Path(home, "config.toml").write_text(MINIMAL_HOME_CONFIG)
    Path(home, "themes").mkdir()
    Path(home, "themes", "mine.toml").write_text(_THEME)
    return home


env = {"VIBE_HOME": _home(), "VIBE_THEME": "mine"}
handshake = extensions(
    config={"transcriptPreviewLines": 3, "showThinkingNodes": True, "theme": "mine"}
)
screen_contains = ("Both tests pass now.",)

timeline: Timeline = [
    "fix the tests",
    "\r",
    turn_started(),
    user_msg("fix the tests"),
    reasoning("The tests come first."),
    bash("make test", "test 1 failed\ntest 2 passed"),
    bash_failed("make lint", "ruff: 2 errors"),
    edit_file("app.py", [(3, "retries = 1", "retries = 3")]),
    with_call("call-1", bash("deploy", "uploaded")),
    updated(
        cards={
            "call-1": card(1, "deploy", rows=[line("3 files")], background="surface")
        }
    ),
    assistant_msg("Both tests pass now.\n\n- `app.py` has the **fix**"),
    turn_completed(),
    {"release": 10},
    take_snapshot(),
]

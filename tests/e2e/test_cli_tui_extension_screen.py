"""A panel and a screen of a Python extension in the terminal UI."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.e2e.common import (
    SpawnedVibeProcessFixture,
    wait_for_rendered_text,
    wait_for_session_ready,
)

_EXTENSION = """
from vibe.extensions import Click, Command, CommandResult, Key, Line, Meter, Tick

def extension(vibe):
    def pick(args, session):
        names, chosen, typed, ticks = ["ada", "bob", "cyd"], 0, "", 0
        with session.ui.screen("People", tick=0.1) as screen:
            for event in screen:
                match event:
                    case Key("down"):
                        chosen += 1
                    case Click(row=row) if row < len(names):
                        chosen = row
                    case Key("enter"):
                        sure = session.ui.confirm(f"Take {names[chosen]}?").result()
                        if sure:
                            break
                    case Key(text=text) if text:
                        typed += text
                    case Tick():
                        ticks += 1
                screen.show([
                    *(Line(name, selected=i == chosen) for i, name in enumerate(names)),
                    Line(f"typed <{typed}>", right=f"{screen.width} wide"),
                    "it ticks" if ticks else "",
                ])
        if screen.closed and not typed:
            return CommandResult("gave up")
        session.ui.set_panel(
            [Line("taken", right=names[chosen], command="pick again"), Meter(0.5)],
            title="Choice",
        )
        return CommandResult(f"took {names[chosen]} with {typed}")

    vibe.register_command(Command("pick", "Picks", pick, shortcut="alt+p"))
"""


@pytest.mark.timeout(240)
def test_a_screen_is_used_and_a_panel_stays(
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Do*: Open a screen by its key, type, answer a dialog above it, and close one.
    *Assert*: Each event reaches the extension, and the conversation comes back with
    the panel beside it.
    """
    monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "0")
    monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "0")
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_EXTENSION)

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def shows(needle: str) -> None:
            wait_for_rendered_text(child, captured, needle=needle, timeout=60)

        wait_for_session_ready(child, captured, timeout=60)
        child.send("\x1bp")
        shows("People  demo")
        shows("118 wide")
        shows("it ticks")
        child.send("hi \x1b[B")
        shows("typed <hi >")
        child.send("\r")
        shows("Take bob?")
        child.send("1")
        shows("took bob with hi")
        shows("Choice")

        child.send("\x1bp")
        shows("typed <>")
        child.send("\x03")
        shows("gave up")

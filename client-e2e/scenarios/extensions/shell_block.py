"""With `transcript_preview_lines` a command shows its purpose, itself, how it ended and its last lines, each apart from the others; a click shows all."""

from __future__ import annotations

from e2e.app_server.events import (
    bash,
    bash_failed,
    bash_output_chunk,
    bash_started,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import AppServerEvent, Timeline, take_snapshot
from e2e.pty.mouse import click
from scenarios.extensions._fixtures import extensions

_TESTS = """cd /repo && uv run pytest -q \\
  tests/app "tests/my core" | tail -20
# then the types
uv run pyright
echo "done" > result.txt"""
_OUTPUT = "\n".join(f"test {number} passed" for number in range(1, 10))


def _described(
    effect: AppServerEvent, description: str, duration: float = 0.0
) -> AppServerEvent:
    entry = effect["params"]["entry"]
    entry["detail"]["input"]["description"] = description
    if duration:
        entry["state"]["durationMs"] = duration
    return effect


handshake = extensions(config={"transcriptPreviewLines": 3})
screen_contains = (
    "Run tests and types",
    "✓ 1m 12s",
    "test 1 passed",
    "✓ (no content)",
    "✗ failed",
    'echo "done" > result.txt',
)

timeline: Timeline = [
    "check it",
    "\r",
    turn_started(),
    user_msg("check it"),
    _described(bash(_TESTS, _OUTPUT), "Run tests and types", 72_000.0),
    bash("mkdir -p build"),
    _described(bash_failed("make lint", "ruff: 2 errors"), "Lint"),
    _described(bash_started("sleep 9; echo $HOME", "run-1"), "Wait for it"),
    bash_output_chunk("run-1", "one\ntwo\nthree\nfour\nfive\n"),
    {"release": 8},
    take_snapshot(),
    click(6, 11),
    take_snapshot(),
]

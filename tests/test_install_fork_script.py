"""That ``install-fork.sh`` does not replace the files of a running Vibe.

``uv`` is a stand-in, and the script a copy, so nothing is built or installed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-fork.sh"
BUILDS = 7

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/maps").exists(), reason="reads /proc, else needs lsof"
)


@pytest.fixture
def module(tmp_path: Path) -> Path:
    """A file of the installed tool."""
    file = tmp_path / "tools" / "mistral-vibe" / "lib" / "module.so"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"x" * 4096)
    return file


def install(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "checkout" / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(
        f'#!/bin/sh\n[ "$*" = "--color never tool dir" ] || exit {BUILDS}\necho "{tmp_path}/tools"\n'
    )
    uv.chmod(0o755)
    environ = {**os.environ, "PATH": f"{uv.parent}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(script)], env=environ, capture_output=True, text=True, timeout=30
    )


@contextmanager
def running(code: str, *arguments: str) -> Iterator[None]:
    process = subprocess.Popen(
        [sys.executable, "-c", f"{code}; print(flush=True); input()", *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        process.stdout.readline()
        yield
    finally:
        process.kill()
        process.communicate()


def test_a_python_process_of_the_installed_vibe_stops_the_install(
    tmp_path: Path, module: Path
) -> None:
    # Its program file is that of this Python, which says nothing of the tool.
    loads = (
        "import mmap, sys; file = open(sys.argv[1], 'rb'); "
        "held = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)"
    )
    with running(loads, str(module)):
        result = install(tmp_path)

    assert result.returncode == 1
    assert "A vibe is running" in result.stderr


def test_a_process_that_only_names_the_folder_does_not(
    tmp_path: Path, module: Path
) -> None:
    with running("pass", str(module)):
        result = install(tmp_path)

    assert result.returncode == BUILDS, result.stderr

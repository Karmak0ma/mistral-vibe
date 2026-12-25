#!/usr/bin/env bash
# Builds this checkout and installs it as the `vibe` command of this user.
#
# A wheel, and not an editable install: work in the checkout must not change the Vibe
# that is in use. Close every running vibe first, for its files are replaced.
# Needs uv and cargo in PATH. Takes about five minutes.
set -euo pipefail
cd "$(dirname "$0")/.."

# By the files each process has mapped: that is the program itself for the CLI, and for
# a Python process, whose program is the system's Python, the modules it has loaded. A
# command line can name the folder without being a vibe, and Vibe renames its processes.
# Not as a pipe in the condition: grep fails for the processes of others, which pipefail
# would take for "none is running".
tool="$(uv --color never tool dir)/mistral-vibe"
running=""
if [ -d "$tool" ]; then
  tool="$(cd "$tool" && pwd -P)/"
  if [ -d /proc/self ]; then
    running="$(grep -lF -- "$tool" /proc/[0-9]*/maps 2>/dev/null || true)"
  else
    running="$(lsof -nP -a -u "$(id -u)" -d txt 2>/dev/null | grep -F -- "$tool" || true)"
  fi
fi
if [ -n "$running" ]; then
  echo "A vibe is running. Close it first." >&2
  exit 1
fi
wheels="$(mktemp -d)"
# The build leaves the CLI in vibe/_bin, which the launcher prefers to a newer
# development build: tests would then run old code.
trap 'rm -rf "$wheels" vibe/_bin' EXIT
uv build --wheel -o "$wheels"
# Without --reinstall uv keeps the installed files, for the version stays the same.
uv tool install --python 3.12 --reinstall-package mistral-vibe --force "$wheels"/*.whl

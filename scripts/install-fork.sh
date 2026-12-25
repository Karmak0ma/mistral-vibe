#!/usr/bin/env bash
# Builds this checkout and installs it as the `vibe` command of this user.
#
# A wheel, and not an editable install: work in the checkout must not change the Vibe
# that is in use. Close every running vibe first, for its files are replaced.
# Needs uv and cargo in PATH. Takes about five minutes.
set -euo pipefail
cd "$(dirname "$0")/.."

# By the program file: a command line can name the folder without being a vibe.
# Not as a pipe in the condition: readlink fails for the processes of others, which
# pipefail would take for "none is running".
running="$(readlink /proc/[0-9]*/exe 2>/dev/null | grep '/uv/tools/mistral-vibe/' || true)"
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

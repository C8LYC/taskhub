#!/bin/sh
# TaskHub portal for macOS / Linux (experimental).
# Usage: sh TaskHub/portal.sh [list | add PATH [--name N] [--port P] | remove NAME]
here=$(cd "$(dirname "$0")" && pwd) || exit 1
PYTHONIOENCODING=utf-8
export PYTHONIOENCODING
exec python3 "$here/app/portal.py" "$@"

#!/bin/sh
# TaskHub launcher for macOS / Linux (experimental). Usage: sh TaskHub/taskhub.sh [open|mobile|agent ROLE [NAME]|agent-local ROLE|help]
here=$(cd "$(dirname "$0")" && pwd) || exit 1
cd "$here/.." || exit 1
PYTHONIOENCODING=utf-8
export PYTHONIOENCODING
exec python3 "$here/app/launcher.py" "$@"

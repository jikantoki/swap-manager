#!/bin/sh
# Development launcher (no install needed).
#   ./run.sh            # GUI; applying asks pkexec for the local helper
#   ./run.sh --dry-run  # GUI; applying only shows the plan, changes nothing
set -eu
SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$SRC/swap_manager.py" "$@"

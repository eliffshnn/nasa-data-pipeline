#!/bin/sh
# Called by cron (ops/crontab.txt). Kept as a script so the crontab line has no % to escape and the
# repository, the venv's Python and the log file are set in one place.
# cron starts with the home folder as working directory and a short PATH, so every path is absolute.
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO" || exit 1
mkdir -p logs
exec "$REPO/.venv/bin/python" src/run_pipeline.py --trigger schedule "$@" >> logs/pipeline.log 2>&1

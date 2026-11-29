#!/bin/sh
# Called by cron 60 minutes after each pipeline run starts (ops/crontab.txt): the dead man's switch.
# It runs on its own line, so it still reports when the pipeline's line or the pipeline itself breaks.
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO" || exit 1
mkdir -p logs
exec "$REPO/.venv/bin/python" src/monitor.py "$@" >> logs/monitor.log 2>&1

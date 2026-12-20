"""One command for the whole pipeline: ingest -> load -> clean -> build_serving -> build_training -> validate.

    python src/run_pipeline.py                         # fetch, load, clean, validate (run time = now)
    python src/run_pipeline.py --skip-ingest           # rebuild from landed raw data, no network
    python src/run_pipeline.py --run-time 2026-11-20T08:10Z

Contract (M5, section 2):
  * every step runs as its own process (a crash in a step cannot take the runner down);
  * the runner stops at the first non-zero exit code and exits with that code;
  * every step has a timeout; a step that runs out of time is stopped and counts as exit code 124;
  * every step that ran is written to pipeline_run in data/pipeline_log.db, a failed one too;
    a step that did not run is not written;
  * one clock: --run-time (default now) is passed to every step; datetime.now() is used here only for
    the started_at / finished_at wall-clock timestamps;
  * one run at a time: a second run while one is in progress prints a message and exits 75.

Exit codes: 0 success · the failing step's own code (1 = error, 2 = bad arguments, ...) · 75 another run
in progress · 124 a step timed out · 130 interrupted · 128+N a step killed by signal N.
"""
import argparse
import os
import signal
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from db import PROJECT_ROOT, format_run_time, parse_run_time

LOG_DB = PROJECT_ROOT / "data" / "pipeline_log.db"
LOCK_PATH = PROJECT_ROOT / "data" / "pipeline.lock"

# (step, timeout in seconds). Measured on 2026-11-28 with 360 raw files: load 3 s, clean 2 s, validate
# under 1 s. Raw data grows with every ingest and load/clean are full rebuilds, so their timeouts leave
# room for ~100x today's volume; ingest makes ~350 requests (browse pages, feed, lookups with 1 s pauses
# and up to 4 retries each), so an hour separates a slow API day from a hang.
STEPS = [
    ("src/ingest.py", 3600),
    ("src/load.py", 600),
    ("src/clean.py", 600),
    ("src/build_serving.py", 300),  # M6: serving layer, after cleaning and before validation (under 1 s today)
    ("src/build_training.py", 300),  # M7: training table from the serving layer, before validation (under 1 s)
    ("src/validate.py", 300),        # STOPs on the training table too, so a bad table never reaches training
]
INGEST_STEP = "src/ingest.py"

EXIT_ALREADY_RUNNING = 75  # EX_TEMPFAIL
EXIT_TIMEOUT = 124  # as GNU timeout(1)
DETAIL_MAX = 500  # characters of a step's summary kept in the log

CREATE_LOG_SQL = """
CREATE TABLE IF NOT EXISTS pipeline_run (
    run_id      TEXT NOT NULL,            -- one per run, uuid4().hex[:8]
    run_time    TEXT NOT NULL,            -- the pipeline's clock, ISO 8601 UTC
    step        TEXT NOT NULL,            -- e.g. 'src/load.py'
    started_at  TEXT NOT NULL,            -- wall clock, ISO 8601 UTC
    finished_at TEXT NOT NULL,
    exit_code   INTEGER NOT NULL,
    trigger     TEXT NOT NULL DEFAULT 'manual' CHECK (trigger IN ('schedule', 'manual')),
    detail      TEXT,                     -- the step's SUMMARY line, or its last output line
    PRIMARY KEY (run_id, step)
) STRICT
"""
INSERT_LOG_SQL = """
INSERT INTO pipeline_run (run_id, run_time, step, started_at, finished_at, exit_code, trigger, detail)
VALUES (:run_id, :run_time, :step, :started_at, :finished_at, :exit_code, :trigger, :detail)
"""


def wall_clock():
    """Wall-clock timestamp for the log only (never used for a pipeline decision)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def open_log():
    LOG_DB.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(LOG_DB)
    connection.execute(CREATE_LOG_SQL)
    return connection


def record(row):
    """Write one step's row; its own short transaction, so a crash later in the run cannot lose it."""
    with closing(open_log()) as connection, connection:
        connection.execute(INSERT_LOG_SQL, row)


# ---------------------------------------------------------------- lock

def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    return True


def acquire_lock(run_id):
    """Create the lock file atomically; None if another run holds it.

    A lock left behind by a run that was killed (power cut, kill -9) would block every later run, so a
    lock whose process no longer exists is removed once, loudly, and taken over.
    """
    for attempt in (1, 2):
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                holder = LOCK_PATH.read_text(encoding="utf-8").split()
                pid = int(holder[0])
            except (OSError, ValueError, IndexError):
                pid = None
            if attempt == 1 and pid is not None and not pid_alive(pid):
                print(f"[runner] removing stale lock of process {pid}, which is no longer running")
                LOCK_PATH.unlink(missing_ok=True)
                continue
            return None
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()} {run_id} {wall_clock()}\n")
        return LOCK_PATH
    return None


# ---------------------------------------------------------------- steps

def summary_of(output):
    """The step's 'SUMMARY ...' line if it printed one, else its last non-empty line."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("SUMMARY"):
            return line[:DETAIL_MAX]
    return lines[-1][:DETAIL_MAX] if lines else None


def as_text(data):
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


def run_step(step, timeout, run_time_text):
    """Run one step as a separate process; returns (exit_code, detail)."""
    command = [sys.executable, step, "--run-time", run_time_text]
    # PYTHONIOENCODING: steps write UTF-8 to the pipe, whatever the machine's locale (Windows uses cp1254
    # for a redirected stream), so the runner reads their output exactly as it was written.
    environment = dict(os.environ, PIPELINE_RUN_TIME=run_time_text, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    try:
        result = subprocess.run(command, cwd=PROJECT_ROOT, env=environment, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        output = as_text(expired.stdout) + as_text(expired.stderr)
        sys.stdout.write(output)
        return EXIT_TIMEOUT, f"timeout after {timeout} s" + (f"; last output: {summary_of(output)}" if output else "")
    output = result.stdout + result.stderr
    sys.stdout.write(output)
    code = result.returncode
    if code < 0:  # killed by a signal: report it the way a shell would
        code = 128 - code
    return code, summary_of(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run ingest -> load -> clean -> build_serving -> build_training -> validate.")
    parser.add_argument("--run-time", help="the pipeline's clock, ISO 8601 UTC, e.g. 2026-11-20T08:10Z (default: now)")
    parser.add_argument("--skip-ingest", action="store_true", help="rebuild from landed raw data, without the network")
    parser.add_argument("--trigger", choices=("schedule", "manual"), default="manual",
                        help="'schedule' is passed by ops/run_pipeline.sh; only those runs count as scheduled")
    args = parser.parse_args(argv)

    run_time_text = format_run_time(parse_run_time(args.run_time))
    run_id = uuid.uuid4().hex[:8]
    steps = [(s, t) for s, t in STEPS if not (args.skip_ingest and s == INGEST_STEP)]

    lock = acquire_lock(run_id)
    if lock is None:
        print(f"PIPELINE NOT STARTED: another run is in progress ({LOCK_PATH.relative_to(PROJECT_ROOT)} exists); "
              f"exit {EXIT_ALREADY_RUNNING}")
        return EXIT_ALREADY_RUNNING

    failed = None
    try:
        print(f"[runner] run {run_id} · run time {run_time_text} · trigger {args.trigger} · "
              f"steps: {', '.join(s for s, _ in steps)}", flush=True)
        for step, timeout in steps:
            print(f"[runner] >>> {step} (timeout {timeout} s)", flush=True)
            started_at = wall_clock()
            try:
                code, detail = run_step(step, timeout, run_time_text)
            except KeyboardInterrupt:  # Ctrl+C or SIGTERM while the step ran: record it, then stop
                code, detail = 130, "interrupted (SIGINT/SIGTERM) while the step was running"
            record({"run_id": run_id, "run_time": run_time_text, "step": step, "started_at": started_at,
                    "finished_at": wall_clock(), "exit_code": code, "trigger": args.trigger, "detail": detail})
            print(f"[runner] <<< {step} exit {code}", flush=True)
            if code != 0:
                failed = (step, code)
                break
    except KeyboardInterrupt:
        failed = ("runner", 130)
    finally:
        LOCK_PATH.unlink(missing_ok=True)

    if failed:
        step, code = failed
        print(f"PIPELINE FAILED at {step} with exit code {code} · run {run_id} · run time {run_time_text}")
        return code
    print(f"PIPELINE OK · {len(steps)} steps · run {run_id} · run time {run_time_text}")
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # a killed runner still removes its lock
    # Output redirected to a file or a pipe (cron, Task Scheduler) uses the locale's encoding; a character it
    # cannot encode must not crash the runner between running a step and logging it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())

"""Checks from outside the pipeline: is it still running, and is the data still complete and fresh?

    python src/monitor.py                          # now
    python src/monitor.py --now 2026-11-20T09:30Z

Reads data/pipeline_log.db and data/asteroids.db read-only (and the names of the landed feed files) and
never writes anything. Prints one line per check, PASS or ALARM, and exits 1 if any check raises an
ALARM (0 otherwise). It runs on its own cron line (ops/crontab.txt), 60 minutes after each run starts,
so a pipeline whose schedule broke is still reported: a pipeline that did not run cannot say so itself.
"""
import argparse
import re
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from db import DB_PATH, PROJECT_ROOT, format_run_time, parse_run_time
from load import retrieved_at_from_name  # the loader's own rule: file name -> retrieved_at
from run_pipeline import STEPS           # the runner's own step list

LOG_DB = PROJECT_ROOT / "data" / "pipeline_log.db"
RAW_DIR = PROJECT_ROOT / "data" / "raw"

# ---------------------------------------------------------------- thresholds (each with its reason)
# The schedule runs once a day at 05:00Z (08:00 Istanbul), so the normal wait between two runs is 24 h.
LAST_SUCCESS_MAX_HOURS = 48     # 2 x the daily interval: two missed runs in a row (a failed run alarms at once)
MAX_GAP_HOURS = 36              # 24 h interval + 12 h slack (late start, slow ingest); one missed run (a 48 h gap) alarms
GAP_WINDOW_DAYS = 7             # the evidence period the milestone asks for
COMPLETENESS_DAYS = 7           # one NeoWs feed request covers at most 7 days; every day of the last week must be fetched and loaded
FRESHNESS_MAX_HOURS = 36        # same as MAX_GAP: the newest retrieved row may be one interval + 12 h old
# A full run has a row for the first step (ingest: a --skip-ingest rebuild is not a successful *fetch*) and for the
# last step (validate), and every step exit 0. The runner stops at the first failure, so a validate row means every
# step ran. Taken from the runner, not counted: M6 added build_serving, and a fixed step count broke (4 -> 5).
FIRST_STEP, LAST_STEP = STEPS[0][0], STEPS[-1][0]

FEED_NAME = re.compile(r"^feed_\d{8}T\d+Z_(\d{4}-\d{2}-\d{2})_to_(\d{4}-\d{2}-\d{2})\.json$")

LAST_SUCCESS_SQL = """
SELECT MAX(run_time) AS last_success,
       ROUND((julianday(:now) - julianday(MAX(run_time))) * 24, 1) AS hours_ago
FROM (SELECT run_id, run_time FROM pipeline_run
      GROUP BY run_id
      HAVING SUM(step = :first_step) = 1 AND SUM(step = :last_step) = 1 AND MAX(exit_code) = 0
         AND julianday(MAX(finished_at)) < julianday(:now, '+1 minute'))
"""

# The newest failed scheduled run that no full successful run (scheduled or manual) has followed. A failure
# must not wait for the 48 h limit. (:now has no seconds, so times up to the end of that minute count.)
UNRECOVERED_FAILURE_SQL = """
SELECT f.run_id, f.run_time, f.step, f.exit_code
FROM pipeline_run f
WHERE f.trigger = 'schedule' AND f.exit_code <> 0
  AND julianday(f.finished_at) < julianday(:now, '+1 minute')
  AND NOT EXISTS (
      SELECT 1 FROM pipeline_run s
      GROUP BY s.run_id
      HAVING SUM(s.step = :first_step) = 1 AND SUM(s.step = :last_step) = 1 AND MAX(s.exit_code) = 0
         AND MIN(s.started_at) > f.started_at
         AND julianday(MAX(s.finished_at)) < julianday(:now, '+1 minute'))
ORDER BY f.started_at DESC
LIMIT 1
"""

GAPS_SQL = """
WITH runs AS (
    SELECT DISTINCT run_id, run_time FROM pipeline_run
    WHERE trigger = 'schedule'
      AND julianday(run_time) >= julianday(:now) - :window_days
      AND julianday(run_time) <= julianday(:now)
)
SELECT previous_run, run_time, hours_since FROM (
    SELECT LAG(run_time) OVER (ORDER BY run_time) AS previous_run, run_time,
           ROUND((julianday(run_time) - julianday(LAG(run_time) OVER (ORDER BY run_time))) * 24, 1) AS hours_since
    FROM runs)
WHERE hours_since > :max_gap_hours
ORDER BY run_time
"""

COUNT_SCHEDULED_SQL = """
SELECT COUNT(DISTINCT run_id) FROM pipeline_run
WHERE trigger = 'schedule'
  AND julianday(run_time) >= julianday(:now) - :window_days
  AND julianday(run_time) <= julianday(:now)
"""

COMPLETENESS_SQL = """
WITH RECURSIVE days(d) AS (
    SELECT date(:now, '-' || (:days - 1) || ' days')
    UNION ALL
    SELECT date(d, '+1 day') FROM days WHERE d < date(:now)
)
SELECT days.d AS missing_day
FROM days LEFT JOIN feed_day f ON f.d = days.d
GROUP BY days.d
HAVING COUNT(f.d) = 0
ORDER BY days.d
"""

NEWEST_LOADED_SQL = """
SELECT MAX(t) FROM (SELECT MAX(retrieved_at) AS t FROM asteroids
                    UNION ALL SELECT MAX(retrieved_at) FROM orbits
                    UNION ALL SELECT MAX(retrieved_at) FROM approaches)
"""

# One fixed statement per table; no table name is formatted into SQL.
FRESHNESS_SQL = [
    ("asteroids", "SELECT MAX(retrieved_at), ROUND((julianday(:now) - julianday(MAX(retrieved_at))) * 24, 1) FROM asteroids"),
    ("orbits", "SELECT MAX(retrieved_at), ROUND((julianday(:now) - julianday(MAX(retrieved_at))) * 24, 1) FROM orbits"),
    ("approaches", "SELECT MAX(retrieved_at), ROUND((julianday(:now) - julianday(MAX(retrieved_at))) * 24, 1) FROM approaches"),
]


def connect_ro(path):
    """Read-only connection; an absent file is an error, never a new empty database."""
    if not Path(path).exists():
        raise FileNotFoundError(path)
    return sqlite3.connect("file:" + quote(Path(path).as_posix()) + "?mode=ro", uri=True)


def report(status, name, detail):
    print(f"[{status}] {name}: {detail}")
    return status


def check_last_success(log, now):
    last, hours = log.execute(LAST_SUCCESS_SQL, {"now": now, "first_step": FIRST_STEP, "last_step": LAST_STEP}).fetchone()
    if last is None:
        return report("ALARM", "Last success", "no run has ever completed all steps")
    detail = f"last full successful run {last} ({hours} h before {now}; limit {LAST_SUCCESS_MAX_HOURS} h)"
    failed = log.execute(UNRECOVERED_FAILURE_SQL, {"now": now, "first_step": FIRST_STEP, "last_step": LAST_STEP}).fetchone()
    if failed:
        run_id, run_time, step, code = failed
        return report("ALARM", "Last success", f"scheduled run {run_id} ({run_time}) failed at {step} with exit code "
                                               f"{code} and no full run has succeeded since; {detail}")
    return report("ALARM" if hours > LAST_SUCCESS_MAX_HOURS else "PASS", "Last success", detail)


def check_gaps(log, now):
    params = {"now": now, "window_days": GAP_WINDOW_DAYS, "max_gap_hours": MAX_GAP_HOURS}
    gaps = log.execute(GAPS_SQL, params).fetchall()
    n_runs = log.execute(COUNT_SCHEDULED_SQL, params).fetchone()[0]
    if n_runs == 0:
        return report("ALARM", "Gaps", f"no scheduled run at all in the last {GAP_WINDOW_DAYS} days")
    if gaps:
        listed = "; ".join(f"{prev} -> {cur} ({hours} h)" for prev, cur, hours in gaps)
        return report("ALARM", "Gaps", f"{len(gaps)} gap(s) over {MAX_GAP_HOURS} h between scheduled runs "
                                        f"in the last {GAP_WINDOW_DAYS} days: {listed}")
    return report("PASS", "Gaps", f"{n_runs} scheduled runs in the last {GAP_WINDOW_DAYS} days, "
                                  f"none more than {MAX_GAP_HOURS} h apart")


def feed_days(raw_dir, newest_loaded):
    """(loaded, landed): calendar days covered by a loaded feed file, and by any landed feed file.

    The file name holds the requested range and the retrieval time. Every load reads every file on disk, so
    a file retrieved after the newest retrieved_at in the database has landed but has not been loaded.
    """
    loaded, landed = set(), set()
    for path in Path(raw_dir).glob("feed_*.json"):
        match = FEED_NAME.match(path.name)
        if not match:
            continue
        is_loaded = newest_loaded is not None and retrieved_at_from_name(path) <= newest_loaded
        start, end = (date.fromisoformat(x) for x in match.groups())
        while start <= end:
            landed.add(start.isoformat())
            if is_loaded:
                loaded.add(start.isoformat())
            start += timedelta(days=1)
    return loaded, landed


def check_completeness(db, now):
    newest_loaded = db.execute(NEWEST_LOADED_SQL).fetchone()[0]
    loaded, landed = feed_days(RAW_DIR, newest_loaded)
    with sqlite3.connect(":memory:") as calendar:
        calendar.execute("CREATE TABLE feed_day (d TEXT NOT NULL)")
        calendar.executemany("INSERT INTO feed_day (d) VALUES (?)", [(d,) for d in sorted(loaded)])
        missing = [row[0] for row in calendar.execute(COMPLETENESS_SQL, {"now": now, "days": COMPLETENESS_DAYS})]
    if missing:
        listed = ", ".join(f"{d} (landed, not loaded)" if d in landed else d for d in missing)
        return report("ALARM", "Completeness", f"{len(missing)} of the last {COMPLETENESS_DAYS} days have no feed "
                                               f"retrieval in the database: {listed}")
    return report("PASS", "Completeness", f"each of the last {COMPLETENESS_DAYS} days is covered by a loaded feed retrieval")


def check_freshness(db, now):
    stale, parts = [], []
    for table, sql in FRESHNESS_SQL:
        latest, hours = db.execute(sql, {"now": now}).fetchone()
        parts.append(f"{table} {latest} ({hours} h)")
        if latest is None or hours > FRESHNESS_MAX_HOURS:
            stale.append(table)
    detail = f"newest retrieved_at per table, limit {FRESHNESS_MAX_HOURS} h before {now}: " + "; ".join(parts)
    return report("ALARM" if stale else "PASS", "Freshness", detail)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the pipeline from outside; exit 1 on any ALARM.")
    parser.add_argument("--now", help="the time to check against, ISO 8601 UTC (default: now)")
    args = parser.parse_args(argv)
    now = format_run_time(parse_run_time(args.now))
    print(f"MONITOR at {now}")

    results = []
    try:
        log = connect_ro(LOG_DB)
    except FileNotFoundError:
        results.append(report("ALARM", "Last success", f"run log {LOG_DB.relative_to(PROJECT_ROOT)} not found: the pipeline never ran"))
        results.append(report("ALARM", "Gaps", "no run log"))
    else:
        with log:
            results.append(check_last_success(log, now))
            results.append(check_gaps(log, now))
        log.close()

    try:
        db = connect_ro(DB_PATH)
    except FileNotFoundError:
        results.append(report("ALARM", "Completeness", "no database"))
        results.append(report("ALARM", "Freshness", f"database {DB_PATH.relative_to(PROJECT_ROOT)} not found"))
    else:
        with db:
            results.append(check_completeness(db, now))
            results.append(check_freshness(db, now))
        db.close()

    alarms = results.count("ALARM")
    print(f"MONITOR {'ALARM' if alarms else 'OK'}: {alarms} of {len(results)} checks raised an ALARM")
    return 1 if alarms else 0


if __name__ == "__main__":
    sys.exit(main())

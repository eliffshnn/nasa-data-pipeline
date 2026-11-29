"""M5 failure drills for the load and clean steps: a step that fails, and an old file re-loaded after a newer one.

    python ops/drills/load_clean_drills.py            # both drills
    python ops/drills/load_clean_drills.py fail       # only: a step that fails
    python ops/drills/load_clean_drills.py oldfile    # only: an old file re-loaded

Safe by construction: each drill copies the repository (code, data/raw, data/mappings) to a temporary
folder and runs the real src/run_pipeline.py --skip-ingest there. The real data/asteroids.db,
data/pipeline_log.db and data/raw are never touched. The output (pasted into docs/pipeline.md, section 4)
shows the runner's exit code and closing line, the drill copy's run log, and the before/after queries.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
from load import retrieved_at_from_name  # noqa: E402  (the loader's own rule: file name -> retrieved_at)
RUN_TIME_1 = "2026-11-29T05:30Z"   # fixed clocks, so the drill is reproducible
RUN_TIME_2 = "2026-11-30T05:30Z"
RUN_TIME_3 = "2026-12-01T05:30Z"

# A failure injected into the database (as in M2-M3): clean.py aborts after writing 1,000 approaches,
# so the failure happens in the middle of its transaction.
INJECT_FAILURE_SQL = """
CREATE TRIGGER drill_fail BEFORE INSERT ON approach_clean
WHEN (SELECT COUNT(*) FROM approach_clean) >= 1000
BEGIN SELECT RAISE(ABORT, 'drill: injected failure in clean.py'); END
"""
LOG_ROWS_SQL = """
SELECT run_time, step, exit_code, detail FROM pipeline_run
WHERE run_time = :run_time ORDER BY started_at
"""
TABLES_SQL = {  # fixed statements, one per table, for a content fingerprint
    "asteroids": "SELECT * FROM asteroids ORDER BY asteroid_key",
    "orbits": "SELECT * FROM orbits ORDER BY orbit_key",
    "approaches": "SELECT * FROM approaches ORDER BY asteroid_key, epoch_date_close_approach, orbiting_body",
    "asteroid_clean": "SELECT * FROM asteroid_clean ORDER BY asteroid_key",
    "orbit_clean": "SELECT * FROM orbit_clean ORDER BY orbit_key",
    "approach_clean": "SELECT * FROM approach_clean ORDER BY asteroid_key, epoch_date_close_approach, orbiting_body_raw",
}
VALUE_SQL = "SELECT name, absolute_magnitude_h, retrieved_at FROM asteroids WHERE source_id = :sid"


def copy_repo(target):
    """Code, raw data and mappings only: never the real databases, logs or lock."""
    ignore = shutil.ignore_patterns(".git", ".venv", "venv", "logs", "__pycache__", "*.db", "pipeline.lock",
                                    "figures", "notebooks")
    shutil.copytree(REPO, target, ignore=ignore, dirs_exist_ok=True)
    return target


def run(repo, run_time):
    """The real runner, as a process, in the drill copy."""
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")  # the runner writes UTF-8 to our pipe, also on Windows
    result = subprocess.run([sys.executable, "src/run_pipeline.py", "--skip-ingest", "--run-time", run_time],
                            cwd=repo, env=environment, capture_output=True, text=True, encoding="utf-8",
                            errors="replace")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return result.returncode, lines[-1] if lines else ""


def log_rows(repo, run_time):
    with closing(sqlite3.connect(repo / "data" / "pipeline_log.db")) as log:
        return log.execute(LOG_ROWS_SQL, {"run_time": run_time}).fetchall()


def fingerprint(db):
    with closing(sqlite3.connect(db)) as con:
        out = {}
        for table, sql in TABLES_SQL.items():
            h = hashlib.sha256()
            for row in con.execute(sql):
                h.update(repr(row).encode("utf-8"))
            out[table] = h.hexdigest()[:16]
        return out


def show_log(repo, run_time):
    print("  run log (drill copy), run time", run_time)
    for rt, step, code, detail in log_rows(repo, run_time):
        print(f"    {step:<16} exit {code:<3} {(detail or '')[:90]}")


def drill_step_failure():
    print("=" * 78)
    print("DRILL: a step that fails (failure injected into the database, clean.py aborts mid-transaction)")
    print("=" * 78)
    with tempfile.TemporaryDirectory() as tmp:
        repo = copy_repo(Path(tmp) / "repo")
        db = repo / "data" / "asteroids.db"
        code, last = run(repo, RUN_TIME_1)
        print(f"1. baseline run {RUN_TIME_1}: exit {code} | {last}")
        before = fingerprint(db)

        with closing(sqlite3.connect(db)) as con, con:
            con.execute(INJECT_FAILURE_SQL)
        print("2. injected: trigger drill_fail on approach_clean (aborts after 1,000 rows)")

        code, last = run(repo, RUN_TIME_2)
        print(f"3. drill run {RUN_TIME_2}: runner exit {code} | {last}")
        show_log(repo, RUN_TIME_2)
        steps = [row[1] for row in log_rows(repo, RUN_TIME_2)]

        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DROP TRIGGER drill_fail")  # remove the injected failure from the drill copy
        after = fingerprint(db)
        changed = [t for t in before if before[t] != after[t]]
        print(f"4. tables after the failed run vs before it: {'identical' if not changed else 'CHANGED ' + str(changed)}")
        for table in before:
            print(f"    {table:<15} {before[table]}  {after[table]}")
        ok = code == 1 and "src/validate.py" not in steps and steps[-1:] == ["src/clean.py"] and not changed
        print(f"RESULT: {'as expected' if ok else 'NOT AS EXPECTED'} (runner exit 1 = clean.py's code, "
              "validate.py not run, database unchanged by the failed run)")
        return ok


def drill_old_file():
    print("=" * 78)
    print("DRILL: an old file re-loaded after a newer version of the same record")
    print("=" * 78)
    with tempfile.TemporaryDirectory() as tmp:
        repo = copy_repo(Path(tmp) / "repo")
        raw = repo / "data" / "raw"
        db = repo / "data" / "asteroids.db"

        old_file = sorted(raw.glob("browse_*.json"))[0]
        data = json.loads(old_file.read_text(encoding="utf-8"))
        record = data["near_earth_objects"][0]
        sid, old_h = record["id"], record["absolute_magnitude_h"]

        code, last = run(repo, RUN_TIME_1)
        with closing(sqlite3.connect(db)) as con:
            v1 = con.execute(VALUE_SQL, {"sid": sid}).fetchone()
        print(f"1. run {RUN_TIME_1} with the original files: exit {code}")
        print(f"   asteroid {sid}: name={v1[0]!r} H={v1[1]} retrieved_at={v1[2]}  (from {old_file.name})")

        # A newer version of the same record lands: same file, retrieved one day later, H revised by +0.50.
        record["absolute_magnitude_h"] = round(old_h + 0.5, 2)
        newer_name = old_file.name.replace(old_file.name.split("_")[1], "20261018T120000Z", 1)
        (raw / newer_name).write_text(json.dumps(data), encoding="utf-8")
        code, last = run(repo, RUN_TIME_2)
        with closing(sqlite3.connect(db)) as con:
            v2 = con.execute(VALUE_SQL, {"sid": sid}).fetchone()
        print(f"2. newer version landed as {newer_name}; run {RUN_TIME_2}: exit {code}")
        print(f"   asteroid {sid}: H={v2[1]} retrieved_at={v2[2]}  <- the newer value")
        show_log(repo, RUN_TIME_2)

        # The old file is re-landed (a backfill re-reading old data) and loaded again, after the newer one.
        relanded = raw / (old_file.stem + "_relanded.json")
        shutil.copy2(old_file, relanded)
        code, last = run(repo, RUN_TIME_3)
        with closing(sqlite3.connect(db)) as con:
            v3 = con.execute(VALUE_SQL, {"sid": sid}).fetchone()
        print(f"3. old file re-landed as {relanded.name} (retrieved_at {retrieved_at_from_name(relanded)}); "
              f"run {RUN_TIME_3}: exit {code}")
        print(f"   asteroid {sid}: H={v3[1]} retrieved_at={v3[2]}")
        show_log(repo, RUN_TIME_3)
        ok = code == 0 and v3[1] == v2[1] and v3[2] == v2[2] and v2[1] != v1[1]
        print(f"RESULT: {'as expected' if ok else 'NOT AS EXPECTED'} (the newer value {v2[1]} stays; "
              f"the old value {v1[1]} does not come back)")
        return ok


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):  # never crash on a character the console cannot show
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    results = []
    if which in ("all", "fail"):
        results.append(drill_step_failure())
    if which in ("all", "oldfile"):
        results.append(drill_old_file())
    sys.exit(0 if results and all(results) else 1)

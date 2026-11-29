"""Data-quality expectations as code: PASS / WARN / STOP (and INFO lines that are reported, not judged).

    python src/validate.py [--run-time 2026-11-20T08:10Z]     # exit 1 if any STOP
    python src/validate.py --self-test                         # makes each STOP fail on purpose

M5 changes: one connect() (db.py); freshness measured from the pipeline's run time; volume of this run
against typical scheduled runs (read from data/pipeline_log.db); no WARN that fires on every run
(missingness has a threshold; coverage and timing are INFO). Last line: SUMMARY pass=.. warn=.. stop=..
"""
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from db import DB_PATH, PROJECT_ROOT, connect, format_run_time, run_time_from_args

LOG_DB = PROJECT_ROOT / "data" / "pipeline_log.db"

# ---- thresholds (each justified in docs/pipeline.md, section 2)
MISSING_SHARE_WARN = 0.02     # WARN if a cleaned column is more than 2% NULL. Today's highest is designation,
                              # 0.66% (feed-only asteroids, M3 I-01); 2% is three times that, so only a real change fires.
FRESHNESS_LIMIT_HOURS = 36    # newest retrieved_at no older than one daily interval + 12 h slack (same as monitor.py)
VOLUME_HISTORY_RUNS = 14      # typical volume = median rows_added of the last 14 scheduled runs (two weeks, daily)
VOLUME_MIN_HISTORY = 3        # fewer earlier scheduled runs than this: volume is reported, not judged
VOLUME_FACTOR = 10            # WARN at zero rows added, or at ten times the typical run (M5 brief, 5.2)
LOAD_STEP = "src/load.py"
ROWS_ADDED = re.compile(r"\brows_added=(\d+)")

def print_result(status, name, detail):
    print(f"[{status}] {name}: {detail}")


# Fixed SQL only: no table or column name is ever formatted into a statement.
ROW_COUNT_SQL = [
    ("asteroids", "SELECT COUNT(*) FROM asteroids",
     "asteroid_clean", "SELECT COUNT(*) FROM asteroid_clean"),
    ("orbits", "SELECT COUNT(*) FROM orbits",
     "orbit_clean", "SELECT COUNT(*) FROM orbit_clean"),
    ("approaches", "SELECT COUNT(*) FROM approaches",
     "approach_clean", "SELECT COUNT(*) FROM approach_clean"),
]

# One fixed query per cleaned table: total rows, then NULL count per column (in the order of the names).
MISSINGNESS_SQL = [
    ("asteroid_clean",
     ["designation", "absolute_magnitude_h", "is_potentially_hazardous"],
     """SELECT COUNT(*),
               SUM(designation IS NULL),
               SUM(absolute_magnitude_h IS NULL),
               SUM(is_potentially_hazardous IS NULL)
        FROM asteroid_clean"""),
    ("orbit_clean",
     ["eccentricity", "inclination", "semi_major_axis",
      "minimum_orbit_intersection", "orbit_uncertainty"],
     """SELECT COUNT(*),
               SUM(eccentricity IS NULL),
               SUM(inclination IS NULL),
               SUM(semi_major_axis IS NULL),
               SUM(minimum_orbit_intersection IS NULL),
               SUM(orbit_uncertainty IS NULL)
        FROM orbit_clean"""),
    ("approach_clean",
     ["orbiting_body", "miss_distance_km", "relative_velocity_km_s"],
     """SELECT COUNT(*),
               SUM(orbiting_body IS NULL),
               SUM(miss_distance_km IS NULL),
               SUM(relative_velocity_km_s IS NULL)
        FROM approach_clean"""),
]


def check_row_counts(connection):
    problems = []

    for raw_table, raw_sql, clean_table, clean_sql in ROW_COUNT_SQL:
        raw_count = connection.execute(raw_sql).fetchone()[0]
        clean_count = connection.execute(clean_sql).fetchone()[0]

        print(
            f"  {raw_table}: {raw_count:,} | "
            f"{clean_table}: {clean_count:,}"
        )

        if raw_count != clean_count:
            problems.append(
                f"{raw_table}={raw_count}, {clean_table}={clean_count}"
            )

    if problems:
        print_result("STOP", "Row count equality", "; ".join(problems))
        return "STOP"

    print_result(
        "PASS",
        "Row count equality",
        "All raw and clean counts match",
    )
    return "PASS"


def check_impossible_values(connection):
    checks = {
        "asteroid_clean": """
            SELECT COUNT(*) FROM asteroid_clean
            WHERE
                (absolute_magnitude_h IS NOT NULL
                 AND (absolute_magnitude_h < 0
                      OR absolute_magnitude_h > 35))
                OR
                (is_potentially_hazardous IS NOT NULL
                 AND is_potentially_hazardous NOT IN (0, 1))
        """,
        "orbit_clean": """
            SELECT COUNT(*) FROM orbit_clean
            WHERE
                (eccentricity IS NOT NULL
                 AND (eccentricity < 0 OR eccentricity >= 1))
                OR
                (inclination IS NOT NULL
                 AND (inclination < 0 OR inclination > 180))
                OR
                (semi_major_axis IS NOT NULL
                 AND semi_major_axis <= 0)
                OR
                (minimum_orbit_intersection IS NOT NULL
                 AND minimum_orbit_intersection < 0)
                OR
                (orbit_uncertainty IS NOT NULL
                 AND orbit_uncertainty NOT BETWEEN 0 AND 9)
        """,
        "approach_clean": """
            SELECT COUNT(*) FROM approach_clean
            WHERE
                (miss_distance_km IS NOT NULL
                 AND miss_distance_km <= 0)
                OR
                (relative_velocity_km_s IS NOT NULL
                 AND (relative_velocity_km_s <= 0
                      OR relative_velocity_km_s >= 130))
        """,
    }

    total = 0

    for table, query in checks.items():
        count = connection.execute(query).fetchone()[0]
        print(f"  {table}: {count} impossible values")
        total += count

    if total:
        print_result(
            "STOP",
            "Impossible values",
            f"{total} impossible values detected",
        )
        return "STOP"

    print_result(
        "PASS",
        "Impossible values",
        "No impossible values detected",
    )
    return "PASS"


def check_foreign_keys(connection):
    violations = connection.execute(
        "PRAGMA foreign_key_check"
    ).fetchall()

    if violations:
        print_result(
            "STOP",
            "Foreign key integrity",
            f"{len(violations)} foreign key violations",
        )

        for violation in violations[:5]:
            print(f"  {violation}")

        return "STOP"

    print_result(
        "PASS",
        "Foreign key integrity",
        "foreign_key_check returned no violations",
    )
    return "PASS"


def check_missingness(connection):
    print("  Missingness ratios:")
    over = []

    for table, fields, sql in MISSINGNESS_SQL:
        total, *missing_counts = connection.execute(sql).fetchone()

        for field, missing in zip(fields, missing_counts):
            missing = missing or 0  # SUM over an empty table is NULL
            ratio = missing / total if total else 0

            print(
                f"    {table}.{field}: "
                f"{missing:,}/{total:,} ({ratio:.2%})"
            )
            if ratio > MISSING_SHARE_WARN:
                over.append(f"{table}.{field} {ratio:.2%}")

    if over:
        print_result("WARN", "Missingness", f"above {MISSING_SHARE_WARN:.0%}: " + ", ".join(over))
        return "WARN"

    print_result("PASS", "Missingness", f"every cleaned column at most {MISSING_SHARE_WARN:.0%} NULL")
    return "PASS"


def report_coverage(connection):
    """Coverage and timing are facts about the source (M3 I-02, I-03, I-04), not faults: reported as INFO
    on every run, never as a WARN (a WARN that fires every run stops being read; docs/pipeline.md)."""
    coverage = connection.execute("""
        SELECT approach_coverage, COUNT(*)
        FROM asteroid_clean
        GROUP BY approach_coverage
        ORDER BY approach_coverage
    """).fetchall()
    timing = connection.execute("""
        SELECT timing_flag, COUNT(*)
        FROM approach_clean
        GROUP BY timing_flag
        ORDER BY timing_flag
    """).fetchall()
    print_result("INFO", "Coverage",
                 "; ".join(f"{label} {count:,}" for label, count in coverage + timing))
    return "INFO"


def parse_utc(text):
    """'2026-10-17T13:32:21.602341Z' or '2026-11-29T05:30Z' -> aware datetime."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def check_freshness(connection, run_time):
    """Newest retrieval in the M2 tables, measured from the pipeline's run time (not from the data itself)."""
    newest = connection.execute("""
        SELECT MAX(t) FROM (
            SELECT MAX(retrieved_at) AS t FROM asteroids
            UNION ALL SELECT MAX(retrieved_at) FROM orbits
            UNION ALL SELECT MAX(retrieved_at) FROM approaches)
    """).fetchone()[0]
    if newest is None:
        print_result("STOP", "Freshness", "no data at all")
        return "STOP"
    age = (run_time - parse_utc(newest)).total_seconds() / 3600
    detail = (f"newest retrieved_at {newest}, {age:.1f} h before run time {format_run_time(run_time)} "
              f"(limit {FRESHNESS_LIMIT_HOURS} h)")
    if age > FRESHNESS_LIMIT_HOURS:
        print_result("WARN", "Freshness", detail)
        return "WARN"
    print_result("PASS", "Freshness", detail)
    return "PASS"


def check_volume(run_time):
    """Rows added by this run's load.py, against the median of earlier scheduled runs (from the run log)."""
    run_time_text = format_run_time(run_time)
    if not LOG_DB.exists():
        print_result("INFO", "Volume", "no run log (run outside run_pipeline.py); not judged")
        return "INFO"
    log = sqlite3.connect("file:" + quote(LOG_DB.as_posix()) + "?mode=ro", uri=True)
    with closing(log):
        current = log.execute("""
            SELECT detail, trigger FROM pipeline_run
            WHERE step = :step AND run_time = :run_time AND exit_code = 0
            ORDER BY started_at DESC LIMIT 1
        """, {"step": LOAD_STEP, "run_time": run_time_text}).fetchone()
        history = log.execute("""
            SELECT detail FROM pipeline_run
            WHERE step = :step AND exit_code = 0 AND trigger = 'schedule' AND run_time < :run_time
            ORDER BY run_time DESC LIMIT :n
        """, {"step": LOAD_STEP, "run_time": run_time_text, "n": VOLUME_HISTORY_RUNS}).fetchall()

    if current is None:
        print_result("INFO", "Volume", f"no load.py row for run time {run_time_text} in the log; not judged")
        return "INFO"
    found = ROWS_ADDED.search(current[0] or "")
    if not found:
        print_result("WARN", "Volume", f"load.py's log line has no rows_added=: {current[0]!r}")
        return "WARN"
    added = int(found.group(1))
    past = [int(m.group(1)) for (d,) in history if (m := ROWS_ADDED.search(d or ""))]
    if current[1] != "schedule" or len(past) < VOLUME_MIN_HISTORY:
        why = "manual run" if current[1] != "schedule" else f"only {len(past)} earlier scheduled runs"
        print_result("INFO", "Volume", f"rows_added={added:,}; {why}, not judged")
        return "INFO"
    typical = statistics.median(past)
    detail = f"rows_added={added:,}, typical {typical:,.0f} (median of {len(past)} scheduled runs)"
    if added == 0 or (typical > 0 and added >= VOLUME_FACTOR * typical):
        print_result("WARN", "Volume", detail + f"; zero or at least {VOLUME_FACTOR}x typical")
        return "WARN"
    print_result("PASS", "Volume", detail)
    return "PASS"


def check_project_specific(connection):
    unmapped = connection.execute("""
        SELECT COUNT(*)
        FROM approach_clean
        WHERE orbiting_body_flag = 'unmapped'
    """).fetchone()[0]

    standardised = connection.execute("""
        SELECT COUNT(*)
        FROM approach_clean
        WHERE orbiting_body_flag = 'standardised'
    """).fetchone()[0]

    resolved_duplicates = connection.execute("""
        SELECT COUNT(*)
        FROM asteroid_clean
        WHERE identity_flag = 'duplicate_id_resolved'
    """).fetchone()[0]

    print(f"  Unmapped body names: {unmapped:,}")
    print(f"  Standardised body names: {standardised:,}")
    print(f"  Resolved duplicate identities: {resolved_duplicates:,}")

    if unmapped:
        print_result(
            "WARN",
            "Mapping completeness",
            f"{unmapped} approach records have unmapped body names",
        )
        return "WARN"

    print_result(
        "PASS",
        "Mapping completeness",
        "All approach body names are mapped",
    )
    return "PASS"


def run_validation(db_path, run_time=None):
    run_time = run_time or run_time_from_args([])
    print("\n" + "=" * 60)
    print(f"NASA ASTEROID DATA PIPELINE - VALIDATION · run time {format_run_time(run_time)}")
    print("=" * 60)

    # closing() ensures the SQLite connection is closed on Windows.
    with closing(connect(db_path)) as connection:
        results = [
            check_row_counts(connection),
            check_impossible_values(connection),
            check_foreign_keys(connection),
            check_missingness(connection),
            check_freshness(connection, run_time),
            check_project_specific(connection),
            report_coverage(connection),
        ]
    results.append(check_volume(run_time))

    print("\n" + "-" * 60)
    print("VALIDATION SUMMARY")
    print("-" * 60)

    for status in ("PASS", "WARN", "STOP", "INFO"):
        print(f"{status}: {results.count(status)}")

    if "STOP" in results:
        status, code = "STOP", 1
    elif "WARN" in results:
        status, code = "PASS WITH WARNINGS", 0
    else:
        status, code = "PASS", 0
    print(f"\nSTATUS: {status}")
    print(f"SUMMARY pass={results.count('PASS')} warn={results.count('WARN')} stop={results.count('STOP')} "
          f"info={results.count('INFO')} status={status.replace(' ', '_')}")
    return code


def run_self_test():
    print("\n" + "=" * 60)
    print("M3 VALIDATOR STOP SELF-TEST")
    print("=" * 60)

    tests = [
        (
            "Row count STOP",
            """
            DELETE FROM asteroid_clean
            WHERE asteroid_key = (
                SELECT MIN(asteroid_key) FROM asteroid_clean
            );
            """,
        ),
        (
            "Impossible value STOP",
            """
            PRAGMA ignore_check_constraints = ON;

            UPDATE orbit_clean
            SET eccentricity = 1.5
            WHERE orbit_key = (
                SELECT MIN(orbit_key) FROM orbit_clean
            );
            """,
        ),
        (
            "Foreign key STOP",
            """
            PRAGMA foreign_keys = OFF;

            UPDATE asteroid_clean
            SET resolved_asteroid_key = 999999999
            WHERE asteroid_key = (
                SELECT MIN(asteroid_key) FROM asteroid_clean
            );
            """,
        ),
    ]

    passed = 0

    with tempfile.TemporaryDirectory() as temp_dir:
        for index, (name, mutation) in enumerate(tests, start=1):
            temp_db = Path(temp_dir) / f"broken_test_{index}.db"
            shutil.copy2(DB_PATH, temp_db)

            # Close the mutation connection before validation starts.
            with closing(connect(temp_db)) as connection:
                connection.executescript(mutation)
                connection.commit()

            print(f"\nTesting: {name}")

            exit_code = run_validation(temp_db)

            if exit_code == 1:
                print_result(
                    "PASS",
                    name,
                    "Validator correctly detected STOP",
                )
                passed += 1
            else:
                print_result(
                    "FAIL",
                    name,
                    "Validator did not detect STOP",
                )

    print("\n" + "=" * 60)
    print(f"SELF-TEST RESULT: {passed}/{len(tests)} passed")
    print("=" * 60)

    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    RUN_TIME = run_time_from_args()  # the pipeline's clock (default now); freshness is measured from it

    if not DB_PATH.exists():
        print(f"ERROR: Database not found: {DB_PATH}")
        sys.exit(1)

    if "--self-test" in sys.argv:
        sys.exit(run_self_test())

    sys.exit(run_validation(DB_PATH, RUN_TIME))

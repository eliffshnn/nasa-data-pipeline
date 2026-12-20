"""Data-quality expectations as code: PASS / WARN / STOP (and INFO lines that are reported, not judged).

    python src/validate.py [--run-time 2026-11-20T08:10Z]     # exit 1 if any STOP
    python src/validate.py --self-test                         # makes each STOP fail on purpose

M5 changes: one connect() (db.py); freshness measured from the pipeline's run time; volume of this run
against typical scheduled runs (read from data/pipeline_log.db); no WARN that fires on every run
(missingness has a threshold; coverage and timing are INFO). Last line: SUMMARY pass=.. warn=.. stop=..
"""
import io
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from build_serving import FIRST_FULL_DECADE, LAST_FULL_DECADE, MIN_EARTH_APPROACHES
from db import DB_PATH, PROJECT_ROOT, connect, format_run_time, run_time_from_args

LOG_DB = PROJECT_ROOT / "data" / "pipeline_log.db"

# ---- thresholds (each justified in docs/pipeline.md, section 2)
MISSING_SHARE_WARN = 0.02     # WARN if a cleaned column is more than 2% NULL that the source does not explain.
                              # Feed-only asteroids (no orbit row) never carry a designation (M3 I-01): their NULLs are
                              # reported as INFO and not counted, because they grow with every feed and would make a
                              # permanent WARN. Without them every column is 0% NULL, so 2% only fires on a real loss.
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
     # designation: only NULLs the source does not explain, i.e. asteroids that have an orbit row (so they
     # came from a browse or lookup record, which carries the field); feed-only asteroids are reported as INFO.
     """SELECT COUNT(*),
               SUM(designation IS NULL
                   AND asteroid_key IN (SELECT asteroid_key FROM orbit_clean)),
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
    feed_only = connection.execute("""
        SELECT COUNT(*) FROM asteroid_clean
        WHERE designation IS NULL
          AND asteroid_key NOT IN (SELECT asteroid_key FROM orbit_clean)
    """).fetchone()[0]
    print_result("INFO", "Coverage",
                 "; ".join(f"{label} {count:,}" for label, count in coverage + timing)
                 + f"; feed-only asteroids without designation or orbit {feed_only:,}")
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


# ---- M6: the serving layer, checked from outside after build_serving.py has committed (docs/design.md, section 5).
# The "core" side of every comparison is recomputed here from the cleaned tables, never read from the serving
# tables themselves, with the build's rules: Earth approaches with a non-NULL cleaned miss distance, of resolved
# asteroids (identity_flag = 'ok'); the decade table also needs a label.
SERVING_COVERED_SHARE_WARN = 0.80   # WARN if fewer than 80% of the asteroids with an orbit row and an Earth approach
                                    # have >= 3 of them. It is 84.2% on both the 2026-10-17 data and the 2026-12-07
                                    # data, because the browse pages list the same asteroids. Feed-only asteroids
                                    # (one approach each, never covered) are left out and reported as INFO: they grow
                                    # with every feed and would turn this into a WARN that fires on every run.
FLOAT_TOLERANCE = 1e-9              # relative, for sums of REAL values added up in a different order

CORE_EARTH = """
    SELECT p.asteroid_key, p.timing_flag, p.miss_distance_km, p.miss_distance_km_flag,
           p.relative_velocity_km_s, p.epoch_date_close_approach, c.is_potentially_hazardous
    FROM approach_clean AS p
    JOIN asteroid_clean AS c ON c.asteroid_key = p.asteroid_key
    WHERE p.orbiting_body = 'Earth' AND p.miss_distance_km IS NOT NULL AND c.identity_flag = 'ok'
"""

CORE_DECADE = f"""
    SELECT CAST(strftime('%Y', epoch_date_close_approach / 1000.0, 'unixepoch') AS INTEGER) / 10 * 10 AS decade,
           is_potentially_hazardous AS hazardous, timing_flag AS timing,
           COUNT(*) AS n, SUM(miss_distance_km_flag LIKE 'unusual%') AS n_unusual, TOTAL(miss_distance_km) AS sum_miss,
           MIN(miss_distance_km) AS min_miss, TOTAL(relative_velocity_km_s) AS sum_velocity,
           COUNT(relative_velocity_km_s) AS n_velocity
    FROM ({CORE_EARTH})
    WHERE is_potentially_hazardous IS NOT NULL
    GROUP BY decade, hazardous, timing
"""

# Each entry: (what is compared, serving side, core side). Totals must be equal (floats within FLOAT_TOLERANCE).
SERVING_TOTALS = [
    ("serving_asteroid rows = resolved asteroids",
     "SELECT COUNT(*) FROM serving_asteroid",
     "SELECT COUNT(*) FROM asteroid_clean WHERE identity_flag = 'ok'"),
    ("SUM(n_earth) = Earth approaches",
     "SELECT TOTAL(n_earth) FROM serving_asteroid",
     f"SELECT COUNT(*) FROM ({CORE_EARTH})"),
    ("SUM(n_earth_past) = past Earth approaches",
     "SELECT TOTAL(n_earth_past) FROM serving_asteroid",
     f"SELECT COUNT(*) FROM ({CORE_EARTH}) WHERE timing_flag = 'past'"),
    ("SUM(n_earth_unusual) = unusual Earth approaches",
     "SELECT TOTAL(n_earth_unusual) FROM serving_asteroid",
     f"SELECT COUNT(*) FROM ({CORE_EARTH}) WHERE miss_distance_km_flag LIKE 'unusual%'"),
    ("SUM(n_approaches) by decade = labelled Earth approaches",
     "SELECT TOTAL(n_approaches) FROM serving_earth_decade",
     f"SELECT COUNT(*) FROM ({CORE_EARTH}) WHERE is_potentially_hazardous IS NOT NULL"),
    ("SUM(sum_miss_km) by decade = total miss distance",
     "SELECT TOTAL(sum_miss_km) FROM serving_earth_decade",
     f"SELECT TOTAL(miss_distance_km) FROM ({CORE_EARTH}) WHERE is_potentially_hazardous IS NOT NULL"),
]

# Each entry: (problem, SQL returning the number of offending rows; 0 means none).
SERVING_ONCE = [
    ("resolved asteroids missing from serving_asteroid",
     """SELECT COUNT(*) FROM asteroid_clean AS c
        WHERE c.identity_flag = 'ok'
          AND NOT EXISTS (SELECT 1 FROM serving_asteroid AS s WHERE s.asteroid_key = c.asteroid_key)"""),
    ("duplicate NASA ids counted a second time (a row for an unresolved id)",
     """SELECT COUNT(*) FROM serving_asteroid AS s
        JOIN asteroid_clean AS c ON c.asteroid_key = s.asteroid_key
        WHERE c.identity_flag <> 'ok'"""),
    ("source_id on more than one row",
     """SELECT COUNT(*) FROM (SELECT source_id FROM serving_asteroid GROUP BY source_id HAVING COUNT(*) > 1)"""),
    ("decade groups missing from serving_earth_decade",
     f"""SELECT COUNT(*) FROM ({CORE_DECADE}) AS k
         WHERE NOT EXISTS (SELECT 1 FROM serving_earth_decade AS s
                           WHERE s.decade = k.decade AND s.hazardous = k.hazardous AND s.timing = k.timing)"""),
    ("decade groups on more than one row",
     """SELECT COUNT(*) FROM (SELECT 1 FROM serving_earth_decade
                              GROUP BY decade, hazardous, timing HAVING COUNT(*) > 1)"""),
]

SERVING_ORPHANS = [
    ("serving_asteroid rows without an asteroid_clean row",
     """SELECT COUNT(*) FROM serving_asteroid AS s
        WHERE NOT EXISTS (SELECT 1 FROM asteroid_clean AS c WHERE c.asteroid_key = s.asteroid_key)"""),
    ("serving_asteroid rows without an asteroids row",
     """SELECT COUNT(*) FROM serving_asteroid AS s
        WHERE NOT EXISTS (SELECT 1 FROM asteroids AS a WHERE a.asteroid_key = s.asteroid_key)"""),
    ("serving_asteroid orbit columns without an orbit_clean row",
     """SELECT COUNT(*) FROM serving_asteroid AS s
        WHERE s.has_orbit = 1
          AND NOT EXISTS (SELECT 1 FROM orbit_clean AS o WHERE o.asteroid_key = s.asteroid_key)"""),
    ("serving_earth_decade groups with no Earth approach behind them",
     f"""SELECT COUNT(*) FROM serving_earth_decade AS s
         WHERE NOT EXISTS (SELECT 1 FROM ({CORE_DECADE}) AS k
                           WHERE k.decade = s.decade AND k.hazardous = s.hazardous AND k.timing = s.timing)"""),
]

SERVING_PARTS = [
    ("asteroids whose counts or closest pass differ from their own approaches",
     f"""WITH k AS (
             SELECT asteroid_key, COUNT(*) AS n, SUM(timing_flag = 'past') AS n_past,
                    SUM(miss_distance_km_flag LIKE 'unusual%') AS n_unusual, COUNT(relative_velocity_km_s) AS n_velocity,
                    MIN(miss_distance_km) AS closest, MAX(miss_distance_km) AS farthest
             FROM ({CORE_EARTH}) GROUP BY asteroid_key)
         SELECT COUNT(*) FROM serving_asteroid AS s LEFT JOIN k ON k.asteroid_key = s.asteroid_key
         WHERE s.n_earth <> COALESCE(k.n, 0) OR s.n_earth_past <> COALESCE(k.n_past, 0)
            OR s.n_earth_unusual <> COALESCE(k.n_unusual, 0) OR s.n_earth_velocity <> COALESCE(k.n_velocity, 0)
            OR s.closest_earth_km IS NOT k.closest OR s.farthest_earth_km IS NOT k.farthest"""),
    ("asteroids where past + predicted <> all, or is_covered breaks the >= 3 rule",
     """SELECT COUNT(*) FROM serving_asteroid
        WHERE n_earth_past + n_earth_predicted <> n_earth
           OR n_earth_unusual > n_earth OR n_earth_velocity > n_earth
           OR is_covered <> (n_earth >= :min_approaches)"""),
    ("decade groups whose stored parts differ from their approaches",
     f"""SELECT COUNT(*) FROM serving_earth_decade AS s
         JOIN ({CORE_DECADE}) AS k ON k.decade = s.decade AND k.hazardous = s.hazardous AND k.timing = s.timing
         WHERE s.n_approaches <> k.n OR s.n_unusual <> k.n_unusual OR s.n_velocity <> k.n_velocity
            OR s.min_miss_km <> k.min_miss
            OR ABS(s.sum_miss_km - k.sum_miss) > :tol * MAX(1.0, ABS(k.sum_miss))
            OR ABS(s.sum_velocity_km_s - k.sum_velocity) > :tol * MAX(1.0, ABS(k.sum_velocity))"""),
]


def serving_present(connection):
    """STOP if build_serving.py never committed its tables, or they are empty while the core is not."""
    names = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('serving_asteroid', 'serving_earth_decade')")}
    missing = sorted({"serving_asteroid", "serving_earth_decade"} - names)
    if missing:
        print_result("STOP", "Serving tables present", "missing: " + ", ".join(missing))
        return "STOP"
    rows = connection.execute("SELECT (SELECT COUNT(*) FROM serving_asteroid), "
                              "(SELECT COUNT(*) FROM serving_earth_decade)").fetchone()
    core = connection.execute("SELECT COUNT(*) FROM asteroid_clean WHERE identity_flag = 'ok'").fetchone()[0]
    if core and 0 in rows:
        print_result("STOP", "Serving tables present",
                     f"serving_asteroid {rows[0]:,} rows, serving_earth_decade {rows[1]:,} rows, core {core:,}")
        return "STOP"
    print_result("PASS", "Serving tables present",
                 f"serving_asteroid {rows[0]:,} rows, serving_earth_decade {rows[1]:,} rows")
    return "PASS"


def close_enough(a, b):
    return abs(a - b) <= FLOAT_TOLERANCE * max(1.0, abs(b))


def check_serving_reconciliation(connection):
    problems = []
    for name, serving_sql, core_sql in SERVING_TOTALS:
        got = connection.execute(serving_sql).fetchone()[0] or 0
        expected = connection.execute(core_sql).fetchone()[0] or 0
        ok = close_enough(got, expected)
        print(f"  {'ok' if ok else 'MISMATCH'}: {name}: {got:,.0f} vs core {expected:,.0f}")
        if not ok:
            problems.append(f"{name} ({got:,.0f} vs {expected:,.0f})")
    if problems:
        print_result("STOP", "Serving reconciliation", "; ".join(problems))
        return "STOP"
    print_result("PASS", "Serving reconciliation", f"{len(SERVING_TOTALS)} totals equal the core tables")
    return "PASS"


def count_problems(connection, name, checks, params=None):
    problems = []
    for problem, sql in checks:
        n = connection.execute(sql, params or {}).fetchone()[0] or 0
        print(f"  {problem}: {n:,}")
        if n:
            problems.append(f"{n:,} {problem}")
    if problems:
        print_result("STOP", name, "; ".join(problems))
        return "STOP"
    print_result("PASS", name, f"0 rows in each of {len(checks)} checks")
    return "PASS"


def check_serving_coverage(connection):
    """Coverage is a column in the serving layer, never a filter; this WARN watches it does not collapse."""
    with_orbit, covered, feed_only, decades = connection.execute("""
        SELECT SUM(has_orbit = 1 AND n_earth > 0), SUM(has_orbit = 1 AND is_covered = 1),
               SUM(has_orbit = 0 AND n_earth > 0),
               (SELECT COUNT(DISTINCT decade) FROM serving_earth_decade WHERE is_complete_decade = 1)
        FROM serving_asteroid
    """).fetchone()
    with_orbit, covered, feed_only = with_orbit or 0, covered or 0, feed_only or 0
    share = covered / with_orbit if with_orbit else 0.0
    expected_decades = (LAST_FULL_DECADE - FIRST_FULL_DECADE) // 10 + 1
    detail = (f"{covered:,} of {with_orbit:,} asteroids with an orbit and an Earth approach have >= "
              f"{MIN_EARTH_APPROACHES} ({share:.1%}, WARN below {SERVING_COVERED_SHARE_WARN:.0%}); "
              f"complete decades {decades} of {expected_decades}")
    print(f"  feed-only asteroids with one Earth approach, not judged: {feed_only:,}")
    if share < SERVING_COVERED_SHARE_WARN or decades < expected_decades:
        print_result("WARN", "Serving coverage", detail)
        return "WARN"
    print_result("PASS", "Serving coverage", detail)
    return "PASS"


def check_serving(connection):
    """All serving checks. If the tables are not there, the rest cannot run: one STOP is enough."""
    present = serving_present(connection)
    if present == "STOP":
        return [present]
    params = {"min_approaches": MIN_EARTH_APPROACHES, "tol": FLOAT_TOLERANCE}
    return [
        present,
        check_serving_reconciliation(connection),
        count_problems(connection, "Serving exactly once", SERVING_ONCE),
        count_problems(connection, "Serving orphans", SERVING_ORPHANS),
        count_problems(connection, "Serving additive parts", SERVING_PARTS, params),
        check_serving_coverage(connection),
    ]


# ---------------------------------------------------------------- M7: training table (build_training.py)
# The unit build_training.py claims to model: a labelled, orbit-known, covered resolved asteroid of the serving layer.
TRAINING_UNIT = """
    SELECT asteroid_key, hazardous FROM serving_asteroid
    WHERE hazardous IS NOT NULL AND has_orbit = 1 AND is_covered = 1 AND orbit_class IS NOT NULL
      AND eccentricity IS NOT NULL AND inclination_deg IS NOT NULL AND semi_major_axis_au IS NOT NULL"""

# STOP 1 - valid target: every row is a valid unit with the label NASA gives it, and no valid unit is missing.
TRAINING_TARGET = [
    ("rows that are not a valid unit (no label, no orbit, not covered, or not in serving_asteroid)",
     f"""SELECT COUNT(*) FROM training_asteroid AS t
         WHERE t.asteroid_key NOT IN (SELECT asteroid_key FROM ({TRAINING_UNIT}))"""),
    ("rows whose target differs from the serving layer's label",
     """SELECT COUNT(*) FROM training_asteroid AS t JOIN serving_asteroid AS s ON s.asteroid_key = t.asteroid_key
        WHERE t.hazardous IS NOT s.hazardous OR t.hazardous NOT IN (0, 1)"""),
    ("valid units missing from the training table",
     f"""SELECT COUNT(*) FROM ({TRAINING_UNIT}) AS u
         WHERE NOT EXISTS (SELECT 1 FROM training_asteroid AS t WHERE t.asteroid_key = u.asteroid_key)"""),
    ("target classes missing (need both 0 and 1)",
     "SELECT 2 - COUNT(DISTINCT hazardous) FROM training_asteroid"),
]

# STOP 2 - feature time: every feature comes from the time the row claims, never after its prediction time.
# Times are compared with julianday(), never as text. :run_time is the validation clock.
TRAINING_FEATURE_TIME = [
    ("rows with more than one prediction time, or a prediction time after the run time",
     """SELECT COUNT(*) FROM training_asteroid
        WHERE prediction_time <> (SELECT MIN(prediction_time) FROM training_asteroid)
           OR julianday(prediction_time) IS NULL
           OR julianday(prediction_time) > julianday(:run_time)"""),
    ("label or orbit retrieved after the prediction time",
     """SELECT COUNT(*) FROM training_asteroid
        WHERE julianday(label_retrieved_at) > julianday(prediction_time)
           OR julianday(orbit_retrieved_at) > julianday(prediction_time)"""),
    ("orbit determined after the prediction time, or not the orbit the row claims",
     """SELECT COUNT(*) FROM training_asteroid AS t JOIN orbits AS o ON o.asteroid_key = t.asteroid_key
        WHERE julianday(t.orbit_determined_at) > julianday(t.prediction_time)
           OR t.orbit_determined_at IS NOT o.orbit_determination_date
           OR t.orbit_retrieved_at IS NOT o.retrieved_at"""),
    ("approach features using an approach after approaches_until (a NASA prediction)",
     """SELECT COUNT(*) FROM training_asteroid
        WHERE approaches_until <> substr(prediction_time, 1, 10)
           OR date(last_approach_at) > approaches_until"""),
    ("n_earth_past not equal to the past approaches of the serving layer",
     """SELECT COUNT(*) FROM training_asteroid AS t JOIN serving_asteroid AS s ON s.asteroid_key = t.asteroid_key
        WHERE t.n_earth_past <> s.n_earth_past"""),
]

# STOP 3 - one row per unit: one row per resolved asteroid, never a second row for the same asteroid.
TRAINING_ONCE = [
    ("asteroid_key on more than one row",
     "SELECT COUNT(*) - COUNT(DISTINCT asteroid_key) FROM training_asteroid"),
    ("source_id on more than one row",
     "SELECT COUNT(*) FROM (SELECT source_id FROM training_asteroid GROUP BY source_id HAVING COUNT(*) > 1)"),
    ("rows for a duplicate NASA id instead of its resolved asteroid",
     """SELECT COUNT(*) FROM training_asteroid AS t JOIN asteroid_clean AS c ON c.asteroid_key = t.asteroid_key
        WHERE c.identity_flag <> 'ok'"""),
]


def check_training(connection, run_time):
    """The three M7 STOP checks. No training table (build_training.py never committed it) is one STOP."""
    found = connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'training_asteroid'").fetchone()[0]
    if not found:
        print_result("STOP", "Training table present", "training_asteroid missing: run src/build_training.py")
        return ["STOP"]
    rows, positives = connection.execute(
        "SELECT COUNT(*), TOTAL(hazardous) FROM training_asteroid").fetchone()
    print(f"  training_asteroid: {rows:,} rows, {positives:,.0f} hazardous")
    return [
        count_problems(connection, "Training target valid", TRAINING_TARGET),
        count_problems(connection, "Training feature time", TRAINING_FEATURE_TIME,
                       {"run_time": format_run_time(run_time)}),
        count_problems(connection, "Training one row per asteroid", TRAINING_ONCE),
    ]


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
        print("  -- serving layer (M6) --")
        serving = check_serving(connection)
        results += serving
        if "STOP" not in serving[:1]:  # the training table is built from serving_asteroid
            print("  -- training table (M7) --")
            results += check_training(connection, run_time)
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


# One drill per STOP check: (STOP check that must fire, what is broken, SQL run on a temporary copy).
# A drill passes only if validate.py exits 1 AND the named check is among the STOPs; the other STOPs that fire
# with it are printed too. The real database is never touched.
SELF_TESTS = [
    ("Row count equality", "one asteroid_clean row deleted",
     "DELETE FROM asteroid_clean WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM asteroid_clean);"),
    ("Impossible values", "one eccentricity set to 1.5",
     """PRAGMA ignore_check_constraints = ON;
        UPDATE orbit_clean SET eccentricity = 1.5 WHERE orbit_key = (SELECT MIN(orbit_key) FROM orbit_clean);"""),
    ("Foreign key integrity", "resolved_asteroid_key pointing to an asteroid that does not exist",
     """PRAGMA foreign_keys = OFF;
        UPDATE asteroid_clean SET resolved_asteroid_key = 999999999
        WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM asteroid_clean);"""),
    ("Freshness", "every raw row deleted (no data at all)",
     """PRAGMA foreign_keys = OFF;
        DELETE FROM approaches; DELETE FROM orbits; DELETE FROM asteroids;"""),
    ("Serving tables present", "serving_earth_decade dropped (the build never committed it)",
     "DROP TABLE serving_earth_decade;"),
    ("Serving reconciliation", "one asteroid's n_earth and n_earth_predicted raised by 1",
     """UPDATE serving_asteroid SET n_earth = n_earth + 1, n_earth_predicted = n_earth_predicted + 1
        WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM serving_asteroid);"""),
    ("Serving exactly once", "a resolved duplicate NASA id given its own serving row (counted twice)",
     """CREATE TEMP TABLE twin AS
            SELECT * FROM serving_asteroid WHERE asteroid_key = (
                SELECT resolved_asteroid_key FROM asteroid_clean
                WHERE identity_flag = 'duplicate_id_resolved' ORDER BY asteroid_key LIMIT 1);
        UPDATE twin SET asteroid_key = (SELECT asteroid_key FROM asteroid_clean
                                        WHERE identity_flag = 'duplicate_id_resolved'
                                        ORDER BY asteroid_key LIMIT 1);
        INSERT INTO serving_asteroid SELECT * FROM twin;"""),
    ("Serving orphans", "a serving_asteroid row for an asteroid key that is in no core table",
     """PRAGMA foreign_keys = OFF;
        CREATE TEMP TABLE ghost AS SELECT * FROM serving_asteroid
            WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM serving_asteroid);
        UPDATE ghost SET asteroid_key = 999999999, source_id = 'ghost';
        INSERT INTO serving_asteroid SELECT * FROM ghost;"""),
    ("Serving additive parts", "one approach moved between two decade groups (every total still equal)",
     """UPDATE serving_earth_decade SET n_approaches = n_approaches + 1
        WHERE rowid = (SELECT MIN(rowid) FROM serving_earth_decade);
        UPDATE serving_earth_decade SET n_approaches = n_approaches - 1
        WHERE rowid = (SELECT MAX(rowid) FROM serving_earth_decade WHERE n_approaches > 1);"""),
    ("Training target valid", "one training row's target flipped (hazardous 0 <-> 1)",
     """UPDATE training_asteroid SET hazardous = 1 - hazardous
        WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM training_asteroid);"""),
    ("Training feature time", "one orbit determined a day after the prediction time",
     """UPDATE training_asteroid
        SET orbit_determined_at = strftime('%Y-%m-%dT%H:%M:%SZ', julianday(prediction_time) + 1)
        WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM training_asteroid);"""),
    ("Training one row per asteroid", "the table rebuilt without its keys and one asteroid inserted twice",
     """CREATE TABLE loose AS SELECT * FROM training_asteroid;
        DROP TABLE training_asteroid;
        ALTER TABLE loose RENAME TO training_asteroid;
        INSERT INTO training_asteroid
            SELECT * FROM training_asteroid WHERE asteroid_key = (SELECT MIN(asteroid_key) FROM training_asteroid);"""),
]
STOP_LINE = re.compile(r"^\[STOP\] ([^:]+):", re.MULTILINE)


def validate_quietly(db_path):
    """run_validation() with its report captured: (exit code, names of the checks that raised STOP)."""
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = run_validation(db_path)
    return code, STOP_LINE.findall(buffer.getvalue())


def run_self_test():
    print("=" * 60)
    print(f"VALIDATOR STOP SELF-TEST (M3 + M5 + M6 + M7) · source {DB_PATH.name}")
    print("=" * 60)
    passed = 0
    with tempfile.TemporaryDirectory() as temp_dir:
        baseline = Path(temp_dir) / "baseline.db"
        shutil.copy2(DB_PATH, baseline)
        code, stops = validate_quietly(baseline)
        print(f"\nBaseline, unchanged copy: exit {code}, STOP checks: {', '.join(stops) or 'none'}")
        if code != 0:
            print("SELF-TEST ABORTED: the unchanged database already raises a STOP")
            return 1

        for index, (check, broken, mutation) in enumerate(SELF_TESTS, start=1):
            temp_db = Path(temp_dir) / f"broken_test_{index}.db"
            shutil.copy2(DB_PATH, temp_db)
            with closing(connect(temp_db)) as connection:  # closed before validation starts (Windows)
                connection.executescript(mutation)
                connection.commit()
            code, stops = validate_quietly(temp_db)
            ok = code == 1 and check in stops
            passed += ok
            print(f"\n{index}. {check} — broken: {broken}")
            print(f"   exit {code}; STOP checks: {', '.join(stops) or 'none'}")
            print(f"   [{'PASS' if ok else 'FAIL'}] {check} {'raised STOP' if ok else 'did NOT raise STOP'}")

    print("\n" + "=" * 60)
    print(f"SELF-TEST RESULT: {passed}/{len(SELF_TESTS)} passed")
    print("=" * 60)
    return 0 if passed == len(SELF_TESTS) else 1


if __name__ == "__main__":
    RUN_TIME = run_time_from_args()  # the pipeline's clock (default now); freshness is measured from it

    if not DB_PATH.exists():
        print(f"ERROR: Database not found: {DB_PATH}")
        sys.exit(1)

    if "--self-test" in sys.argv:
        sys.exit(run_self_test())

    sys.exit(run_validation(DB_PATH, RUN_TIME))

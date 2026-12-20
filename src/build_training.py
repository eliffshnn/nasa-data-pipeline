"""Serving layer -> training table (sql/training_schema.sql).

    python src/build_training.py [--run-time 2026-11-20T08:10Z]

A pipeline step: run_pipeline.py runs it after build_serving.py and before validate.py, as its own process, and
logs it in pipeline_run. It reads the serving layer (serving_asteroid) for the unit, the target and the orbit, and
the cleaned core for what the serving layer does not keep per asteroid: past-only Earth approaches
(approach_clean) and when each record became known (asteroids, orbits). Never the raw files, the API or a notebook.

Prediction time = the pipeline's run time. Every feature is as of that moment (see the schema comment), and every
row records where in time its features come from, so validate.py can check it (STOP checks, M7 section 4).

One transaction: DROP, CREATE and INSERT run between one BEGIN and one COMMIT; a failure rolls back and the previous
training table stays. Same --run-time + same raw data = identical table. Last line: SUMMARY ...

Failure drill (M7 section 4.5), off by default: PIPELINE_DRILL=training_future_approaches makes the build count
every listed Earth approach, NASA's predicted future ones included, as if it had happened by the prediction time.
build_training.py itself does not stop it (only its row counts are reconciled before COMMIT, the drill is
meant to reach validate.py); validate.py's "Training feature time" check must STOP the run.
"""
import os
import sqlite3
import sys
import time

from db import DB_PATH, PROJECT_ROOT as ROOT, connect, format_run_time, run_time_from_args

SCHEMA = ROOT / "sql" / "training_schema.sql"
DRILL = os.environ.get("PIPELINE_DRILL", "").strip() == "training_future_approaches"  # strip: cmd "set X=y && ..."

DROP = "DROP TABLE IF EXISTS training_asteroid"  # the training table only; nothing else is ever dropped

# Earth approaches that had happened by the prediction time: timing_flag = 'past', which clean.py sets from the
# same run time (approach date <= approaches_until), so n_earth_past equals serving_asteroid.n_earth_past.
# The quality filter is the serving layer's (ok + unusual_*; invalid and missing are NULL in approach_clean).
# The drill swaps it for "every listed approach", NASA's future predictions included.
PAST_CONDITION = "p.timing_flag = 'past'"
DRILL_CONDITION = "1 = 1"

INSERT = """
WITH past AS (
    SELECT p.asteroid_key,
           COUNT(*)                                       AS n_past,
           AVG(p.relative_velocity_km_s)                  AS mean_velocity_past,
           MAX(p.epoch_date_close_approach)               AS last_ms
    FROM approach_clean AS p
    WHERE p.orbiting_body = 'Earth'
      AND p.miss_distance_km IS NOT NULL
      AND {date_condition}
    GROUP BY p.asteroid_key
)
INSERT INTO training_asteroid (
    asteroid_key, source_id, prediction_time,
    hazardous, hazardous_flag, label_retrieved_at,
    orbit_class, eccentricity, inclination_deg, semi_major_axis_au, perihelion_au,
    orbit_determined_at, orbit_retrieved_at,
    n_earth_past, mean_earth_velocity_past_km_s, last_approach_at, approaches_until)
SELECT s.asteroid_key, s.source_id, :prediction_time,
       s.hazardous, s.hazardous_flag, a.retrieved_at,
       s.orbit_class, s.eccentricity, s.inclination_deg, s.semi_major_axis_au, s.perihelion_au,
       o.orbit_determination_date, o.retrieved_at,
       COALESCE(past.n_past, 0), past.mean_velocity_past,
       strftime('%Y-%m-%dT%H:%M:%SZ', past.last_ms / 1000.0, 'unixepoch'), :approaches_until
FROM serving_asteroid AS s
JOIN asteroids AS a ON a.asteroid_key = s.asteroid_key
JOIN orbits    AS o ON o.asteroid_key = s.asteroid_key
LEFT JOIN past      ON past.asteroid_key = s.asteroid_key
WHERE s.hazardous IS NOT NULL          -- the unit: a labelled,
  AND s.has_orbit = 1                  -- orbit-known,
  AND s.is_covered = 1                 -- covered (>= 3 listed Earth approaches, M4/M6 rule) resolved asteroid
  AND s.orbit_class IS NOT NULL
  AND s.eccentricity IS NOT NULL AND s.inclination_deg IS NOT NULL AND s.semi_major_axis_au IS NOT NULL
"""
# The date condition is one of two fixed SQL fragments chosen in code, never a value: values go in as parameters.
INSERT_PAST = INSERT.replace("{date_condition}", PAST_CONDITION)
INSERT_DRILL = INSERT.replace("{date_condition}", DRILL_CONDITION)

# Reconciliation inside the transaction: (name, got, expected). A mismatch rolls the build back.
RECONCILE = [
    ("training rows = modellable serving_asteroid rows",
     "SELECT COUNT(*) FROM training_asteroid",
     """SELECT COUNT(*) FROM serving_asteroid
        WHERE hazardous IS NOT NULL AND has_orbit = 1 AND is_covered = 1 AND orbit_class IS NOT NULL
          AND eccentricity IS NOT NULL AND inclination_deg IS NOT NULL AND semi_major_axis_au IS NOT NULL"""),
    ("hazardous rows = modellable hazardous serving_asteroid rows",
     "SELECT COUNT(*) FROM training_asteroid WHERE hazardous = 1",
     """SELECT COUNT(*) FROM serving_asteroid
        WHERE hazardous = 1 AND has_orbit = 1 AND is_covered = 1 AND orbit_class IS NOT NULL
          AND eccentricity IS NOT NULL AND inclination_deg IS NOT NULL AND semi_major_axis_au IS NOT NULL"""),
]


def statements(path):
    """The schema file split into complete statements (run one by one inside our transaction)."""
    buf, out = "", []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return out


def main():
    run_time = run_time_from_args()
    prediction_time = format_run_time(run_time)
    params = {"prediction_time": prediction_time, "approaches_until": prediction_time[:10]}
    print(f"prediction time: {prediction_time} (approaches counted up to {params['approaches_until']})")
    if DRILL:
        print("DRILL ON (PIPELINE_DRILL=training_future_approaches): counting future approaches as past")

    started = time.perf_counter()
    con = connect(DB_PATH)
    con.isolation_level = None  # explicit BEGIN / COMMIT
    ok, rows, positives, error = False, 0, 0, None
    try:
        con.execute("BEGIN")
        con.execute(DROP)
        for sql in statements(SCHEMA):
            con.execute(sql)
        con.execute(INSERT_DRILL if DRILL else INSERT_PAST, params)
        results = [(name, con.execute(g).fetchone()[0], con.execute(e).fetchone()[0]) for name, g, e in RECONCILE]
        for name, got, expected in results:
            print(f"  {'OK    ' if got == expected else 'FAILED'} {name}: {got:,} (expected {expected:,})")
        if any(got != expected for _, got, expected in results):
            raise RuntimeError("reconciliation failed; the previous training table is kept")
        rows, positives = results[0][1], results[1][1]
        con.execute("COMMIT")
        ok = True
    except Exception as exc:  # roll back, report, exit 1 (the runner stops here)
        if con.in_transaction:
            con.execute("ROLLBACK")
        error = f"{type(exc).__name__}: {exc}"
        print(f"ERROR: {error}")
    finally:
        con.close()

    seconds = time.perf_counter() - started
    if ok:
        print(f"training_asteroid: {rows:,} rows, {positives:,} hazardous ({positives / rows:.1%})")
        print("STATUS: COMPLETE")
        print(f"SUMMARY training_asteroid={rows} hazardous={positives} prediction_time={prediction_time} "
              f"drill={int(DRILL)} seconds={seconds:.2f} ok=1")
    else:
        print("STATUS: FAILED (rolled back)")
        print(f"SUMMARY error={error!r} ok=0")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

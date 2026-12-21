-- NASA Near-Earth Asteroid Data Pipeline
-- M7: the training table. Built by src/build_training.py from the serving layer (serving_asteroid), after
-- build_serving.py and before validate.py, dropped and recreated inside one transaction on every run.
-- Problem card, leakage audit and STOP checks: docs/model_report.md, sections 1-3.
--
-- Prediction time: the pipeline's run time (--run-time), i.e. the moment NASA's record is retrieved and a
-- triage score would be computed. Every feature is as of that moment, and each row records where its
-- features come from in time, so validate.py can check them:
--   orbit features       known at orbit_determined_at, retrieved at orbit_retrieved_at  (both <= prediction_time)
--   approach features    only Earth approaches dated on or before approaches_until = date(prediction_time)
--                        (approach_clean.timing_flag = 'past', set by clean.py from the same run time);
--                        NASA's predicted (future) approaches are never counted; last_approach_at = newest one used
--   target               the label in the record retrieved at label_retrieved_at       (<= prediction_time)
--
-- Deliberately NOT in this table (leakage, docs/model_report.md section 3):
--   absolute_magnitude_h, moid_au, diameter  define the label (hazardous = H <= 22.0 and MOID <= 0.05 AU)
--   closest_earth_*_km, farthest_earth_km    bounded below by MOID: a proxy of the label's own definition
--   listing_limit_au                         NASA's undocumented 0.2 / 0.5 AU cut-off, tied to the orbit's reach
--   is_sentry_object                         NASA's impact-monitoring list, decided after the hazard assessment
--   n_earth, n_earth_predicted               include NASA's forecasts of future approaches, not known history

CREATE TABLE training_asteroid (
    -- grain: one row per resolved asteroid that can be modelled (label present, orbit known,
    --        >= 3 listed Earth approaches: serving_asteroid.is_covered = 1)
    asteroid_key                   INTEGER PRIMARY KEY REFERENCES asteroids (asteroid_key),
    source_id                      TEXT NOT NULL UNIQUE,
    prediction_time                TEXT NOT NULL,          -- the pipeline's run time, ISO 8601 UTC

    -- target
    hazardous                      INTEGER NOT NULL CHECK (hazardous IN (0, 1)),
    hazardous_flag                 TEXT NOT NULL,          -- ok · label_rule_mismatch (kept, flagged: M3 I-09)
    label_retrieved_at             TEXT NOT NULL,          -- when the record carrying the label was retrieved

    -- features: the orbit, as determined by NASA before the prediction time
    orbit_class                    TEXT NOT NULL,          -- APO, AMO, ATE, IEO
    eccentricity                   REAL NOT NULL,
    inclination_deg                REAL NOT NULL,
    semi_major_axis_au             REAL NOT NULL,
    perihelion_au                  REAL NOT NULL,          -- a (1 - e)
    orbit_determined_at            TEXT NOT NULL,          -- orbits.orbit_determination_date, ISO 8601 UTC
    orbit_retrieved_at             TEXT NOT NULL,

    -- features: Earth approaches that had happened by the prediction time
    n_earth_past                   INTEGER NOT NULL,
    mean_earth_velocity_past_km_s  REAL,                   -- NULL when no past approach is listed
    last_approach_at               TEXT,                   -- newest approach counted (NULL when none)
    approaches_until               TEXT NOT NULL           -- date(prediction_time): approaches counted up to this day
) STRICT;

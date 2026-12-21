-- M7 model input: the training table as the model reads it (one row per asteroid, built by src/build_training.py).
-- Target: hazardous. Features: what was known at prediction_time (sql/training_schema.sql, docs/model_report.md s.2-3).
-- Label-defining columns (H, MOID, diameter, closest approach distances) are not in training_asteroid at all.
SELECT asteroid_key,
       hazardous,
       orbit_class,
       eccentricity,
       inclination_deg,
       semi_major_axis_au,
       perihelion_au,
       n_earth_past,
       mean_earth_velocity_past_km_s
FROM training_asteroid
ORDER BY asteroid_key;

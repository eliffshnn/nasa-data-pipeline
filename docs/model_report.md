# Model Report — NASA Near-Earth Asteroid Hazard Label

**Milestone:** M7 · **Team:** Burak Avşar · Rana Yalçın · Elif Şahin

| Section | Owner |
|---|---|
| 1–3 (problem, training table, leakage audit) | Burak Avşar (table), Elif Şahin (report) |
| 4–6, 8 (evaluation design, models, diagnosis, results) | Rana Yalçın (model), Elif Şahin (report) |
| 7, 9–11 (ceiling, uncertainty, model card, what would change the answer) | Elif Şahin |

> **Status (2026-12-21): draft.** Sections 1, 2, 3, 7 and 11 are written; section 2 is Burak's text, and 2 and 3
> read `build_training.py` (PR #15 and #16, merged) and `train_model.py` (PR #14, open). Blocks marked **PENDING**
> wait for the final run of `train_model.py` on `training_asteroid`. Every number here is from the 2026-12-07 raw
> data, rebuilt with `--skip-ingest` in run **`e7f30a07`** (run time 2026-12-21T13:37Z), whose
> `training_asteroid` has 3,473 rows and 977 hazardous.

---

## 1. Problem Card

| | |
|---|---|
| **Question** | From an asteroid's orbit shape and its listed Earth approaches, can we tell whether NASA labels it *potentially hazardous*, without the two numbers that define the label? |
| **Target** | `hazardous` (NASA's `is_potentially_hazardous_asteroid`, cleaned in M3), 1 = potentially hazardous |
| **Unit** | one resolved asteroid (a row of `serving_asteroid`; duplicate NASA ids counted once, M3 I-08) |
| **Prediction time** | **the pipeline's run time** (`--run-time`; `build_training.py`). Every feature is as of that moment: the orbit and label as retrieved by then, and only the Earth approaches that had happened by that date, never NASA's predicted future passes. Each row stores its prediction time and where its features come from, and `validate.py` checks it. |
| **Population** | asteroids with a label, an orbit row and at least 3 listed Earth approaches (M4 coverage rule; the rows of `training_asteroid`, section 2): **3,473** |
| **Base rate** | **977 hazardous of 3,473 = 28.1%** |
| **Who would use it, for what** | a triage score: which newly listed asteroids look like the hazardous ones before their size and MOID are well measured. Not a replacement for NASA's label. |

**Why the label inputs are excluded.** NASA's rule is: hazardous if absolute magnitude H ≤ 22.0 (diameter about
140 m or more) **and** MOID ≤ 0.05 AU. With H and MOID as features a model would learn the rule, not anything about
orbits (section 7: the rule alone gets F1 0.993). So H, MOID and the estimated diameter (computed from H) are never
features; M4 and M6 set this already.

---

## 2. Training Table

**Table:** `training_asteroid` in `data/asteroids.db`, schema in `sql/training_schema.sql`, built by
`src/build_training.py` (Burak, PR #15). The model reads it through `sql/queries/training_q1_model_input.sql`.

**Grain (in the CREATE TABLE comment):** one row per resolved asteroid that can be modelled: it has a hazard
label, a known orbit, and at least 3 listed Earth approaches (`serving_asteroid.is_covered = 1`, the M4/M6 rule).
Duplicate NASA ids are counted once (the resolved asteroid). `asteroid_key` is the primary key and `source_id`
is unique. One row per asteroid is also the independent unit of the uncertainty analysis (section 9): the
bootstrap resamples asteroids, never approaches.

**Rows (raw data of 2026-12-07, run `e7f30a07`, run time 2026-12-21T13:37Z):** 3,473 asteroids, 977 hazardous
(28.1%). By orbit class: APO 1,996 (813 hazardous), AMO 1,091 (56), ATE 381 (106), IEO 5 (2). (Burak's first build
on the 2026-10-17 raw data had 3,472 rows and 978 hazardous; every section of this report uses the 2026-12-07 data.)

> **PENDING:** the model card's `built_from_run_id` (section 10) must name the run that built the table the model
> was trained on. `e7f30a07` is the current table; once `train_model.py` is a pipeline step (PR #14), the run that
> trains the final model replaces it here and in the card.

**Where it sits in the pipeline:** `ingest → load → clean → build_serving → build_training → validate → train_model`.
It is its own step in `src/run_pipeline.py` (timeout 300 s, under 0.1 s today), logged in `pipeline_run` with its
SUMMARY line, e.g. `SUMMARY training_asteroid=3473 hazardous=977 prediction_time=2026-12-21T13:37Z drill=0 seconds=0.02 ok=1`.

**Prediction time:** the pipeline's run time (`--run-time`, the same clock every step uses). That is the moment
NASA's record has been retrieved and a triage score would be computed. Every row stores it in `prediction_time`.

**Target:** `hazardous` (NASA's `is_potentially_hazardous_asteroid`, 0/1) from `serving_asteroid`, with
`hazardous_flag` (ok / label_rule_mismatch, kept and flagged as in M3) and `label_retrieved_at`. On the 2026-12-07
data **13 rows are `label_rule_mismatch`**: NASA's label disagrees with its own H/MOID rule. They are why even the
perfect rule stops at recall 0.987 in the ceiling (section 7).

**Features: source and time of each**

| Feature | Source table | Known at (stored in the row) |
|---|---|---|
| `orbit_class` | serving_asteroid ← orbit_clean ← orbits | `orbit_determined_at` (orbits.orbit_determination_date), retrieved `orbit_retrieved_at` |
| `eccentricity` | same | same |
| `inclination_deg` | same | same |
| `semi_major_axis_au` | same | same |
| `perihelion_au` = a(1 − e) | same | same |
| `n_earth_past` | approach_clean, Earth, quality ok + unusual_*, `timing_flag = 'past'` | approaches dated on or before `approaches_until` = date(prediction_time); newest one used: `last_approach_at` |
| `mean_earth_velocity_past_km_s` | same approaches | same (NULL for the 34 asteroids with no past approach; the model imputes) |

All of these are ≤ the prediction time (validate.py checks it, see below). Approaches use day granularity, as
clean.py's M5 timing rule does: an approach on the run day counts as past (at most one day after the prediction
time; on Burak's 2026-10-18T00:00Z run the newest was 08:13Z that day). In run `e7f30a07` no asteroid has an
approach on the run day (the newest is 2026-12-20T14:04Z). Section 3 lists this as a known minor leak.

The table holds every feature that passed the leakage audit. Which of these the model uses is in section 5 and the
model card (section 10).

**Removed for leakage (not in the table at all, see section 3):** `absolute_magnitude_h`, `moid_au`, diameter
(they define the label: H ≤ 22.0 and MOID ≤ 0.05 AU); `closest_earth_km`, `closest_earth_ok_km`,
`closest_earth_past_km`, `farthest_earth_km` (bounded by MOID, a proxy of the label's definition);
`listing_limit_au` (NASA's undocumented 0.2 / 0.5 AU list, tied to how close the orbit comes);
`is_sentry_object` (NASA's impact-monitoring list, decided after the hazard assessment);
`n_earth`, `n_earth_predicted` (include NASA's forecasts of future approaches, not history known at prediction time).

**Transaction:** `DROP TABLE IF EXISTS training_asteroid`, `CREATE TABLE … STRICT`, `INSERT … SELECT` and two
reconciliation checks (rows = modellable serving rows, hazardous rows = modellable hazardous serving rows) run
between one `BEGIN` and one `COMMIT`. Any error rolls back and exits 1, and the previous table stays. Tested by
forcing a reconciliation failure: exit 1, `STATUS: FAILED (rolled back)`, the table still had its rows from the
earlier run. No value is formatted into SQL: the run time goes in as named parameters. The same `--run-time`
on the same raw data gives an identical table (same hash on two builds).

**STOP checks (src/validate.py, run after build_training and before train_model):**

| STOP check | Fails when |
|---|---|
| Training target valid | a row is not a valid unit (no label, no orbit, not covered, not in serving_asteroid); a row's target differs from the serving label; a valid unit is missing; only one class is present |
| Training feature time | more than one prediction time, or one after the run time; label or orbit retrieved after the prediction time; orbit determined after it, or not the orbit the row claims; an approach after `approaches_until` used; `n_earth_past` not equal to the serving layer's past count |
| Training one row per asteroid | an `asteroid_key` or `source_id` on two rows; a row for a duplicate NASA id instead of its resolved asteroid |
| Training table present | `training_asteroid` missing (build never committed it) |

`python src/validate.py --self-test` breaks each one on a copy of the database: 12/12 pass (9 earlier + 3 new:
target flipped, orbit determined a day after the prediction time, one asteroid inserted twice). Re-run on
2026-12-21 on the `e7f30a07` database: `SELF-TEST RESULT: 12/12 passed`.

**STOP drill (recorded in `ops/drills/m7_training_stop_drill.txt`):**
`PIPELINE_DRILL=training_future_approaches` makes build_training count every listed Earth approach, NASA's
future predictions included, as if it had already happened. The build itself completes (row counts are right);
validate.py must catch it.

```
[STOP] Training feature time: 3,330 approach features using an approach after approaches_until (a NASA prediction); 3,330 n_earth_past not equal to the past approaches of the serving layer
SUMMARY pass=14 warn=0 stop=1 info=2 status=STOP
PIPELINE FAILED at src/validate.py with exit code 1 · run d0e95731 · run time 2026-10-18T00:00Z
```

validate.py exit code 1, runner exit code 1; train_model.py did not run. A normal run afterwards
(`PIPELINE OK · 5 steps`) rebuilt the correct table.

Repeated on 2026-12-21 on the 2026-12-07 data (`--skip-ingest`): the same STOP with the same 3,330 rows,
`SUMMARY pass=13 warn=1 stop=1 info=2 status=STOP` (the WARN is Freshness: no new download, the raw files were
335 h old), `PIPELINE FAILED at src/validate.py with exit code 1 · run 9ef41c5d`, runner exit 1. The normal run right
after it, `e7f30a07`, ended `PIPELINE OK · 5 steps` and is the table used in this report.

---

## 3. Leakage Audit

A feature leaks if it is not known at prediction time, or if it carries the label's own definition. The checks
below are on the 3,473 modellable asteroids. "In the table" is `training_asteroid` (section 2).

| Candidate | Source | Known at prediction time? | Relation to the label | Verdict |
|---|---|---|---|---|
| `absolute_magnitude_h` | `asteroid_clean` | yes | **defines** the label (H ≤ 22) | **excluded** |
| `moid_au` | `orbit_clean` | yes | **defines** the label (MOID ≤ 0.05 AU): 66.5% hazardous at ≤ 0.05 AU, **0.0%** above | **excluded** |
| estimated diameter | raw only | yes | computed from H | **excluded** (not in the serving layer) |
| `closest_earth_km` | approaches | yes | bounded below by MOID: 60.5% hazardous when ≤ 0.05 AU, 10.1% above | **excluded** (not in the table): a MOID proxy |
| `closest_earth_ok_km`, `closest_earth_past_km`, `farthest_earth_km` | approaches | yes | same as above | **excluded** (not in the table) |
| `listing_limit_au` | derived from the farthest listed pass | yes | 39.7% hazardous on the 0.2 AU list, 18.8% on the 0.5 AU list | **excluded** (not in the table): NASA's cut-off is undocumented (M3 I-13) and may follow MOID or size |
| `is_sentry_object` | `asteroids` | yes | NASA's impact-monitoring list, itself the output of an orbit and impact analysis; all 35 Sentry asteroids in the population are non-hazardous (0%) vs 28.4% of the others | **excluded** (not in the table): a NASA assessment downstream of the orbit, not an orbit property |
| `n_earth`, `n_earth_predicted` | approaches | **no**: they count NASA's predicted future passes | asteroids passing closer are listed more often | **excluded** |
| `n_earth_past` | past approaches only | yes, by construction (`timing_flag = 'past'`, checked by "Training feature time") | same listing effect, past passes only | **in the table**; watch it in the diagnosis, it may carry some MOID signal |
| `eccentricity`, `inclination_deg`, `semi_major_axis_au`, `perihelion_au`, `orbit_class` | `orbit_clean` | yes | orbit shape; MOID also needs the node and the argument of perihelion, which are not in the table, so MOID cannot be rebuilt from these | **in the table** |
| `mean_earth_velocity_past_km_s` | past approaches only | yes, by construction | orbit geometry | **in the table** (NULL for 34 asteroids with no past pass, imputed inside the model pipeline) |

**Where statistics are fitted.** Read from `src/train_model.py` as it stands in PR #14 (2026-12-19); to be checked
again when the model reads the training table.

| Statistic | Fitted on | How it is kept off the test set |
|---|---|---|
| Train/test split | — | made first, before anything is fitted: `train_test_split`, 20% test, stratified on the label, seed 42 |
| Median imputation (+ missing indicators), standard scaling | training folds | inside the scikit-learn `Pipeline` (`ColumnTransformer`), so `GridSearchCV` refits them in every fold and the final fit sees the training partition only |
| Most-frequent imputation, one-hot encoding of `orbit_class` | training folds | same `Pipeline`; `handle_unknown="ignore"` for a class absent from training |
| Regularisation `C`, `class_weight` | training partition | 5-fold stratified CV, scored by average precision |
| Decision threshold (0.19 in the trial run) | training partition | the F1-maximising threshold on out-of-fold training predictions (`cross_val_predict`) |
| Baselines (`DummyClassifier`) | training partition | fitted on the training rows, scored on the test rows |

No statistic is computed on the test set. Two points to keep in mind:

- **The same folds choose `C` and the threshold.** That makes the cross-validated scores a little optimistic; it
  does not touch the test set, so the test scores are not affected.
- **The test set is scored on every pipeline run.** `train_model.py` is the last step of the daily run (PR #14),
  with the same split seed. That is fine as monitoring, but the model's settings must not be changed after looking
  at those test scores; otherwise the test set is no longer used once.

**Known minor leak: same-day approaches.** Approaches are dated by day, as in clean.py's M5 timing rule, so an
approach on the run day counts as past even if it happens later that day: at most one day after the prediction time
(on Burak's run the newest is 2026-10-18T08:13Z for a 00:00Z run). `validate.py` allows the same day for the same
reason. It can raise `n_earth_past` by at most one and shift the mean velocity slightly, for the few asteroids with a
pass on the run day. We accept it: the effect is that small, and the approach data have no finer time to cut on.

In the trial run no imputer had anything to do: the orbit columns are 0% NULL for asteroids with an orbit row
(`validate.py`, M3).

---

## 4. Baselines and Evaluation Design

> **PENDING (Rana, PR #14).** The two baselines (at least a constant / base-rate model and one simple model), the
> train/test split and why it fits the prediction time, the grouped cross-validation used for tuning, and the
> one-time use of the test set.

**Metrics.** With a 28.1% base rate, accuracy is misleading (always "not hazardous" scores 71.9%). The report
uses precision, recall and F1 for the positive class, and PR-AUC (average precision). A model with no information
has PR-AUC equal to the base rate, **0.281**.

---

## 5. Models and Tuning

> **PENDING (Rana, PR #14).** Model, preprocessing pipeline, the settings searched, how they were chosen (on the
> training data only) and the chosen values.

---

## 6. Diagnosis

> **PENDING (Rana, PR #14).** Train error vs test error (over- or under-fitting), errors by orbit class, the
> threshold.

---

## 7. Ceiling

How good can any model be with these features? The label is a fixed rule on two numbers the model may not use,
so the best possible scores without them can be measured directly. Each line is a perfect rule that knows only
what is in its name, on the 3,473 asteroids:

| A perfect rule that knows | Precision | Recall | F1 | Errors |
|---|---:|---:|---:|---|
| H and MOID (NASA's rule) | 1.000 | 0.987 | **0.993** | 13 hazardous that break the rule (`label_rule_mismatch`, M3) |
| MOID only | 0.665 | 1.000 | **0.799** | 492 asteroids that pass close but are small (H > 22) |
| H only | 0.342 | 0.987 | 0.508 | 1,853 large asteroids whose orbit never comes within 0.05 AU |
| nothing (constant at the base rate) | — | — | PR-AUC 0.281 | |

**What this means for M7.** Our features describe the orbit's shape, not its size, so they can at best stand in
for MOID; even a perfect stand-in would stop near **F1 0.80**, because about a third of the close-passing
asteroids are non-hazardous only for being small. A model that comes close to 0.80 has learned most of what orbit
shape can say; a model that goes clearly above it is a sign of leakage (a size or MOID proxy) and must be checked.

**Rare event or not.** The task brief treats hazard as a rare event. Here it is not: 28.1% of the population, with
**977 independent positive asteroids** (each asteroid is one row). The positive count is large enough for stable
precision and recall; the uncertainty in section 9 is about resampling asteroids, not about a handful of events.

```sql
-- the "MOID only" line; replace the condition for the others
SELECT SUM(moid_au <= 0.05 AND hazardous) AS tp, SUM(moid_au <= 0.05 AND NOT hazardous) AS fp,
       SUM(moid_au > 0.05 AND hazardous) AS fn
FROM serving_asteroid WHERE has_orbit = 1 AND is_covered = 1 AND hazardous IS NOT NULL;
```

Checked again on run `e7f30a07`: these are exactly the 3,473 rows of `training_asteroid` (joined back to
`serving_asteroid` for H and MOID, which the training table does not hold), with the same counts as above.

---

## 8. Results

> **PENDING (Rana, PR #14).** Test-set metrics of both baselines and the model, side by side, measured once.

---

## 9. Uncertainty

`src/uncertainty.py` runs a **paired bootstrap** on the test set: it draws the test asteroids with replacement
2,000 times (seed 7), scores the model and the best baseline on **the same** draw, and reports the 95% percentile
interval of the difference for PR-AUC, F1, precision and recall, with the share of draws in which the model is not
better. The independent unit is the asteroid: the training table has one row per resolved asteroid, and the script
stops if an `asteroid_key` repeats.

```bash
python src/uncertainty.py --predictions models/<name>_test_predictions.csv --model <name> --baseline <best_baseline> \
                          --out models/<name>_uncertainty.json
python src/uncertainty.py --self-test     # equal models: interval contains 0; informative vs constant: above 0
```

> **PENDING (Rana's test predictions).** The interval and its reading.

---

## 10. Model Card

> **PENDING.** `models/<name>.json`: target, unit, prediction time, `built_from_run_id`, training and test sizes
> and dates, features, settings and how they were chosen, baseline and model metrics, the bootstrap interval.

---

## 11. What Would Change the Answer

- **A size measurement that is not H.** The ceiling (section 7) is set by size. Any feature carrying size, such as
  an albedo or radar diameter, would raise it, and would need the same leakage check as H.
- **The two missing orbit angles.** With the longitude of the ascending node and the argument of perihelion MOID
  can be computed from the orbit; the model would then be relearning the rule. Adding them is a leakage decision,
  not a feature improvement.
- **A different population.** The 3,473 asteroids are NASA's first 250 browse pages plus covered feed asteroids,
  not all near-Earth asteroids (M4, design.md section 6). Small, faint asteroids are under-represented, and they
  are the ones that are non-hazardous for being small, so the base rate and the precision would change on a full
  catalogue.
- **The coverage rule.** Only asteroids with at least 3 listed Earth approaches are modelled. Lowering it to 1 adds
  651 asteroids with an orbit and only 1 or 2 listed passes, of which 43 (6.6%) are hazardous: the base rate would
  fall from 28.1% to 24.7% (1,020 of 4,124), and these are exactly the asteroids the approach features say least about.
  (Feed-only asteroids stay out either way: they have no orbit row.)
- **Label revisions.** All attributes are type 1 (design.md section 3): if NASA revises an orbit or H, the
  label can change. Between 2026-11-29 and 12-07, 280 orbits and 13 MOIDs changed, no label did.
- **The 13 rule mismatches.** NASA's label disagrees with its own rule for 13 asteroids; they cap even a perfect
  rule at recall 0.987, and they are worth a look in the error analysis.

### When not to trust the model

The numbers in brackets are from a trial run of `train_model.py` (PR #14) on the 2026-12-07 data and will be
replaced by the final run.

- **When H and MOID are known.** Then NASA's rule answers the question exactly (F1 0.993, section 7). The model is
  for asteroids whose size and MOID are not yet well measured, never a substitute for the rule.
- **As an impact forecast.** "Potentially hazardous" is a screening label for close-passing, large asteroids. It
  says nothing about the probability of an impact, and neither does the model.
- **As a statement about size.** The features carry no size information: close-passing small asteroids are exactly the
  ones they cannot tell apart from hazardous ones (section 7). A high score must not be read as "large". (Section 6
  will check how many of the model's false alarms are small, H > 22.)
- **A single flag as a decision.** The threshold is chosen for F1 on the training data and sits low (0.19): almost
  every hazardous asteroid is flagged (recall 0.96), but most flagged asteroids are not hazardous (precision 0.38).
  It is a triage list to check, not a verdict.
- **Outside the training population.** Asteroids with fewer than 3 listed Earth approaches, without an orbit row
  (feed-only), or from an orbit class with almost no examples: the Atira class (`IEO`) has 5 asteroids, 2 of them
  hazardous, so a score for an Atira asteroid rests on almost nothing.
- **On another catalogue.** The probabilities reflect this sample's 28.1% base rate. On a full near-Earth catalogue,
  with many more small asteroids, the base rate is lower and the same score means a lower chance; the model would
  have to be recalibrated, and section 7's ceiling measured again.
- **After the orbits are revised.** Attributes are type 1: a new orbit solution replaces the old one (280 asteroids in
  8 days). Scores computed before a revision are not comparable with scores after it.
- **If a new feature lifts F1 clearly above about 0.80.** That is above what orbit shape can explain (section 7) and
  points to a size or MOID proxy; check the feature for leakage before believing the gain.

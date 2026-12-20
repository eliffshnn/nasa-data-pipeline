# Model Report — NASA Near-Earth Asteroid Hazard Label

**Milestone:** M7 · **Team:** Burak Avşar · Rana Yalçın · Elif Şahin

| Section | Owner |
|---|---|
| 1–3 (problem, training table, leakage audit) | Burak Avşar (table), Elif Şahin (report) |
| 4–6, 8 (evaluation design, models, diagnosis, results) | Rana Yalçın (model), Elif Şahin (report) |
| 7, 9–11 (ceiling, uncertainty, model card, what would change the answer) | Elif Şahin |

> **Status (2026-12-20): draft.** Sections 1, 2, 3, 7 and 11 are written; 2 and 3 read `build_training.py` (PR #15,
> merged) and `train_model.py` (PR #14, open). Blocks marked **PENDING** wait for two things: `sql/training_schema.sql`,
> which `build_training.py` needs and which is not in the repository yet, and the final run of `train_model.py` on
> `training_asteroid` (in PR #14 it still reads `serving_q5_training.sql`). Every number here is from the 2026-12-07
> data (`serving_asteroid` after a `--skip-ingest` run on 2026-12-14).

---

## 1. Problem Card

| | |
|---|---|
| **Question** | From an asteroid's orbit shape and its listed Earth approaches, can we tell whether NASA labels it *potentially hazardous*, without the two numbers that define the label? |
| **Target** | `hazardous` (NASA's `is_potentially_hazardous_asteroid`, cleaned in M3), 1 = potentially hazardous |
| **Unit** | one resolved asteroid (a row of `serving_asteroid`; duplicate NASA ids counted once, M3 I-08) |
| **Prediction time** | **the pipeline's run time** (`--run-time`; `build_training.py`). Every feature is as of that moment: the orbit and label as retrieved by then, and only the Earth approaches that had happened by that date, never NASA's predicted future passes. Each row stores its prediction time and where its features come from, and `validate.py` checks it. |
| **Population** | asteroids with a label, an orbit row and at least 3 listed Earth approaches (M4 coverage rule; `sql/queries/serving_q5_training.sql`): **3,473** |
| **Base rate** | **977 hazardous of 3,473 = 28.1%** |
| **Who would use it, for what** | a triage score: which newly listed asteroids look like the hazardous ones before their size and MOID are well measured. Not a replacement for NASA's label. |

**Why the label inputs are excluded.** NASA's rule is: hazardous if absolute magnitude H ≤ 22.0 (diameter about
140 m or more) **and** MOID ≤ 0.05 AU. With H and MOID as features a model would learn the rule, not anything about
orbits (section 7: the rule alone gets F1 0.993). So H, MOID and the estimated diameter (computed from H) are never
features; M4 and M6 set this already.

---

## 2. Training Table

`training_asteroid`, built by `src/build_training.py` (Burak, PR #15) as a pipeline step after `build_serving.py`
and before `validate.py`. Read from the code on 2026-12-20; the numbers below are the rows the build's own
reconciliation expects from `serving_asteroid` on the 2026-12-07 data, because the table itself could not be built
yet (`sql/training_schema.sql` is missing from the repository, see the status note).

**Grain:** one row per modellable resolved asteroid: labelled, with an orbit row, covered (at least 3 listed Earth
approaches) and with orbit class, eccentricity, inclination and semi-major axis present. **3,473 rows, 977
hazardous (28.1%)**, the same population as section 1. (Burak reports 3,472 rows and 978 hazardous on his copy of
the data; the final run will settle the number.)

| Column | Role | Source | As of |
|---|---|---|---|
| `hazardous` | target | `serving_asteroid` (cleaned NASA label) | `label_retrieved_at` (from `asteroids`) |
| `hazardous_flag` | label quality, not a feature | `serving_asteroid` | same |
| `orbit_class`, `eccentricity`, `inclination_deg`, `semi_major_axis_au`, `perihelion_au` | features | `serving_asteroid` (from `orbit_clean`) | `orbit_determined_at` and `orbit_retrieved_at` (from `orbits`) |
| `n_earth_past` | feature | Earth approaches in `approach_clean` with `timing_flag = 'past'` | up to `approaches_until` (the prediction date) |
| `mean_earth_velocity_past_km_s` | feature | same approaches | same; NULL for the 34 asteroids whose listed passes are all in the future |
| `prediction_time`, `approaches_until`, `last_approach_at` | time stamps, not features | the run time; the newest past approach | — |
| `asteroid_key`, `source_id` | identifiers, not features | `serving_asteroid` | — |

**Not in the table:** H, MOID and diameter (they define the label), `closest_earth_*` (a MOID proxy),
`listing_limit_au`, `is_sentry_object`, and every count of NASA's predicted future passes.

**Build.** One transaction: `DROP TABLE`, `CREATE TABLE` from the schema file, one `INSERT … SELECT`, then a
reconciliation (rows and hazardous rows against `serving_asteroid`) before `COMMIT`. Any error or mismatch rolls
back and the previous table stays. Same `--run-time` and raw data give the same table.

**STOP checks in `validate.py`** (each one has a drill in `validate.py --self-test`):

| Check | Stops when |
|---|---|
| Training table present | `training_asteroid` does not exist |
| Training target valid | a row is not a valid unit, its target differs from the serving label or is not 0/1, a valid unit is missing, or a class is absent |
| Training feature time | more than one prediction time or one after the run time; a label or orbit retrieved, or an orbit determined, after the prediction time; an approach after `approaches_until`; `n_earth_past` different from the serving layer's |
| Training one row per asteroid | an `asteroid_key` or `source_id` on two rows, or a row for a duplicate NASA id |

**Failure drill.** `PIPELINE_DRILL=training_future_approaches python src/run_pipeline.py --skip-ingest` makes the
build count NASA's predicted future approaches as past; `validate.py`'s "Training feature time" must stop the run.

> **PENDING:** the drill's message and exit code, from a run with the schema file in place.

---

## 3. Leakage Audit

A feature leaks if it is not known at prediction time, or if it carries the label's own definition. The checks
below are on the 3,473 modellable asteroids. "In the table" is `training_asteroid` (section 2).

| Candidate | Source | Known at prediction time? | Relation to the label | Verdict |
|---|---|---|---|---|
| `absolute_magnitude_h` | `asteroid_clean` | yes | **defines** the label (H ≤ 22) | **excluded** |
| `moid_au` | `orbit_clean` | yes | **defines** the label (MOID ≤ 0.05 AU): 66.5% hazardous at ≤ 0.05 AU, **0.0%** above | **excluded** |
| estimated diameter | raw only | yes | computed from H | **excluded** (not in the serving layer) |
| `closest_earth_km` | approaches | yes | bounded below by MOID: 60.5% hazardous when ≤ 0.05 AU, 10.1% above | **exclude**: a MOID proxy. `serving_q5_training.sql` already returns it as a check column only |
| `closest_earth_ok_km`, `closest_earth_past_km` | approaches | yes | same as above | **exclude** |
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

# Serving Layer Design — NASA Near-Earth Asteroid Hazard Analysis

**Milestone:** M6 (STORE, revisited) · **Team:** Burak Avşar · Rana Yalçın · Elif Şahin

| Section | Owner |
|---|---|
| 1. Questions · 2. Design | Burak Avşar |
| 3. History · 4. Physical design | Rana Yalçın |
| 5. Validation | Elif Şahin |
| 6. Limitations | Everyone |

Rebuild and measure from the repository root:

```bash
python src/run_pipeline.py --skip-ingest
python src/measure.py
python src/compare_snapshots.py
```

**Version note.** The analytical answers in Sections 1–2 are the original 2026-10-17 baseline. Current physical measurements in Section 4 are from the 2026-12-12 build. These are different data snapshots and are labelled separately below.

---

## 1. The questions

The five questions come from the M4 report; Q5 defines the data M7 will use for training.

| # | Question | Core rules |
|---|---|---|
| Q1 | How much closer to Earth do potentially hazardous asteroids typically come than the others? | Resolved identity; label present; miss-distance flags `ok` + `unusual_*`; UTC; past + predicted. |
| Q2 | Is the gap the same within Apollo, Amor, Aten and Atira orbit classes? | Q1 rules plus orbit class. |
| Q3 | Do asteroids on smaller orbits have more listed Earth approaches? | Q1 rules; collapse approaches to one row per asteroid before counting. |
| Q4 | How are Earth approaches distributed across NASA's 1900–2200 window, and how much is predicted? | Resolved and labelled asteroids; UTC event year; past/predicted; incomplete edge decades. |
| Q5 | Which asteroids and features can M7 use to learn the hazard label? | Q1–Q3 rules; known orbit; at least 3 Earth approaches; exclude H, MOID and diameter from model features (label leakage). |

Q1–Q3 and Q5 analyse asteroids, not individual approaches. Their repeated identity, quality and timing rules are therefore applied once in `serving_asteroid`. Q4 has a different time-based grain and uses `serving_earth_decade`. No question needs weekdays, holidays or seasons, so a date dimension is not required.

| # | Core query | Serving query | Result on 2026-10-17 baseline |
|---|---|---|---|
| Q1 | `core_q1_gap.sql` | `serving_q1_gap.sql` | Median closest approach: 13.07 LD hazardous (n=1,027), 40.22 LD non-hazardous (n=3,127). |
| Q2 | `asteroid_orbit_profile.sql` | `serving_q2_gap_by_class.sql` | Hazardous vs non-hazardous medians (LD): Apollo 12.99/27.61; Aten 9.79/22.10; Amor 19.19/61.57; Atira 12.75/53.55 (2/4 asteroids). |
| Q3 | `asteroid_orbit_profile.sql` | `serving_q3_orbit_size.sql` | Mean approaches per asteroid decrease from 76.4 in the smallest orbit-size tenth to 7.8 in the largest. |
| Q4 | M4 notebook, §5 | `serving_q4_decades.sql` | About 3,300–3,600 past approaches per complete decade; 5,885 in the 2000s. The 1890s and 2200s are incomplete. |
| Q5 | `asteroid_orbit_profile.sql` | `serving_q5_training.sql` | 3,472 eligible asteroids on the 2026-10-17 baseline. |

The core and serving Q1 queries return the same two rows on the same baseline: `(0, 3127, 40.22)` and `(1, 1027, 13.07)`. The serving query reads the pre-aggregated asteroid table rather than repeating the core join and approach-level aggregation.

---

## 2. The design

```mermaid
erDiagram
    asteroid_clean ||--|| serving_asteroid : resolved_asteroid
    orbit_clean ||--o| serving_asteroid : orbit_attributes
    approach_clean ||--o{ serving_asteroid : approaches_collapsed
    approach_clean ||--o{ serving_earth_decade : decade_label_timing
```

| Serving table | Grain | Source | Rows: baseline → 2026-12-12 |
|---|---|---|---:|
| `serving_asteroid` | One row per resolved asteroid (`identity_flag = 'ok'`). | `asteroid_clean`, `orbit_clean`, `approach_clean`, plus name/ID from `asteroids`. | 5,030 → 5,209 |
| `serving_earth_decade` | One row per UTC decade, hazard label and timing (`past`/`predicted`). | `approach_clean` joined to `asteroid_clean`. | 65 → 65 |

### Measures and additivity

| Table / columns | Classification and aggregation |
|---|---|
| `serving_asteroid`: `n_earth`, `n_earth_past`, `n_earth_predicted`, `n_earth_unusual`, `n_earth_velocity`, `sum_earth_velocity_km_s` | Additive. Mean velocity is `SUM(sum_earth_velocity_km_s) / SUM(n_earth_velocity)`. |
| `serving_asteroid`: `closest_earth_km`, `closest_earth_ok_km`, `closest_earth_past_km` | Non-additive minima; re-aggregate with `MIN`. |
| `serving_asteroid`: `farthest_earth_km` | Non-additive maximum; re-aggregate with `MAX`. |
| `serving_asteroid`: orbital values, H, MOID and binary flags | Non-additive attributes/indicators; never sum continuous attributes. Binary indicators may be summed only when counting entities. |
| `serving_earth_decade`: `n_approaches`, `n_unusual`, `n_velocity`, `sum_miss_km`, `sum_velocity_km_s` | Additive. Recompute means from the relevant sum and count, not from averages of averages. |
| `serving_earth_decade`: `min_miss_km` | Non-additive minimum; re-aggregate with `MIN`. |

### Rules and build

| Rule | Applied once in `build_serving.py` |
|---|---|
| Identity | Include only `asteroid_clean.identity_flag = 'ok'`; the three reviewed duplicate IDs resolve to their numbered IDs. |
| Quality | Include Earth approaches with non-NULL cleaned miss distance (`ok` + `unusual_*`); retain the strict `ok` minimum separately. |
| Clock | UTC. `past`/`predicted` comes from `clean.py`'s `timing_flag` using the runner's `--run-time`. |
| Coverage | Store `is_covered` (≥3 approaches), `listing_limit_au`, `approach_coverage`, `has_orbit` and `is_complete_decade` as columns, not row filters. |
| Label | Carry the cleaned NASA hazard label and `hazardous_flag`; H and MOID remain label inputs and are excluded from M7 features. |
| Constants | `MIN_EARTH_APPROACHES=3`; `LISTING_CUTOFF_AU=0.2005`; full decades 1900–2190. |

`run_pipeline.py` runs `build_serving.py` after cleaning and before validation. It reads cleaned core tables, rebuilds both serving tables in one transaction, reconciles their counts and approach totals, and rolls back on failure. The build completed in 0.80 seconds on 2026-12-12. The `--run-time` value is passed by the runner; the build makes no independent time decision. SQL values are bound parameters, not formatted into SQL.

**No star schema.** Each question reads one serving table: Q1–Q3/Q5 use `serving_asteroid`; Q4 uses `serving_earth_decade`. A fact table at approach grain would force repeated aggregation back to asteroid grain. A date dimension is unnecessary because the only time grouping is UTC decade. A star schema should be reconsidered if future questions analyse individual approaches by several asteroid attributes, require finer calendar attributes, or need Type 2 history.

---

## 3. History: Type 1 or Type 2

### Decision

The serving layer is designed to answer current-state analytical questions. None of Q1–Q5 requires querying an asteroid's attributes as they were at an earlier retrieval date. Therefore, descriptive attributes use **Type 1 history**: the latest cleaned value is retained and previous values are overwritten in the serving layer.

The original NASA JSON responses are preserved as raw snapshots. These snapshots provide evidence of changes over time, but they are not maintained as Type 2 versions in the serving tables.

If future requirements include questions such as "What was the asteroid's hazard classification on a specific retrieval date?", a Type 2 history structure would be necessary.

### Attribute decisions

The following table classifies each descriptive attribute stored in the serving tables. Identifiers and measures are listed separately because they are not descriptive attributes.

| Serving object | Attribute | Type | Reason |
|---|---|---|---|
| `serving_asteroid` | `name` | Type 1 | The latest NASA asteroid name is used. Historical name comparisons are not required by the current questions. |
| `serving_asteroid` | `hazardous` | Type 1 | The current NASA hazard classification is used. Historical hazard classifications are not queried. |
| `serving_asteroid` | `hazardous_flag` | Type 1 | The latest quality status of the hazard label is retained. Historical quality-status changes are not required. |
| `serving_asteroid` | `is_sentry_object` | Type 1 | The current Sentry status is sufficient for the project's analytical questions. |
| `serving_asteroid` | `absolute_magnitude_h` | Type 1 | The latest H value is retained as a hazard-label input. Historical H values are not queried, and H is excluded from M7 model features. |
| `serving_asteroid` | `moid_au` | Type 1 | The latest MOID value is retained as a hazard-label input. Historical MOID values are not queried, and MOID is excluded from M7 model features. |
| `serving_asteroid` | `has_orbit` | Type 1 (derived) | Recalculated from the presence of a current cleaned orbit record. |
| `serving_asteroid` | `orbit_class` | Type 1 | The latest orbital classification is used for current-state analysis. |
| `serving_asteroid` | `eccentricity` | Type 1 | The latest cleaned orbital solution is used. Historical orbital solutions are not required by Q1–Q5. |
| `serving_asteroid` | `inclination_deg` | Type 1 | The latest cleaned inclination value is used for current-state analysis. |
| `serving_asteroid` | `semi_major_axis_au` | Type 1 | The latest cleaned semi-major axis value is used for current-state analysis. |
| `serving_asteroid` | `perihelion_au` | Type 1 (derived) | Recalculated using the current semi-major axis and eccentricity values. |
| `serving_asteroid` | `semi_major_axis_flag` | Type 1 (derived) | Recalculated according to the current orbital-data cleaning rules. |
| `serving_asteroid` | `inclination_flag` | Type 1 (derived) | Recalculated according to the current orbital-data cleaning rules. |
| `serving_asteroid` | `is_covered` | Type 1 (derived) | Recalculated using the current number of Earth approaches and the coverage threshold. |
| `serving_asteroid` | `listing_limit_au` | Type 1 (derived) | Recalculated from the current farthest Earth approach and the listing-limit rule. |
| `serving_asteroid` | `approach_coverage` | Type 1 | Represents the latest cleaned approach-coverage status. Historical coverage status is not queried. |
| `serving_earth_decade` | `decade` | Not Type 1/2 | A grouping attribute derived from the UTC year of the close-approach event. |
| `serving_earth_decade` | `hazardous` | Type 1 (inherited) | Inherits the current cleaned hazard classification from the asteroid data. |
| `serving_earth_decade` | `timing` | Not Type 1/2 | A grouping attribute indicating whether an approach is past or predicted. It comes from the current cleaned timing classification. |
| `serving_earth_decade` | `is_complete_decade` | Fixed derived rule | Recalculated using the fixed NASA observation window of 1900–2200; it is not a changing source attribute. |

`asteroid_key` and `source_id` are identifiers rather than descriptive attributes. Numerical counts, sums, minima and maxima are measures or additive components, so they are classified separately in Section 2.

The NASA source fields `designation` and estimated diameter bounds are not materialized in `serving_asteroid`, because none of the current serving questions requires them. They are therefore not attributes of the serving table and are not assigned a Type 1/Type 2 classification here.

### Evidence of change from raw snapshots

To evaluate whether Type 1 is appropriate, six complete NASA NeoWs Browse snapshots were compared. Each snapshot contains all 250 pages and 5,000 asteroid records.

| Snapshot | Retrieval date (UTC) | Records |
|---|---|---:|
| 1 | 2026-11-29 | 5,000 |
| 2 | 2026-11-30 (first retrieval) | 5,000 |
| 3 | 2026-11-30 (second retrieval) | 5,000 |
| 4 | 2026-12-03 | 5,000 |
| 5 | 2026-12-04 | 5,000 |
| 6 | 2026-12-07 | 5,000 |

All six snapshots contain the same 5,000 asteroid IDs. The comparison procedure loads each complete snapshot, matches records by asteroid ID, and compares the selected top-level and nested fields between the first and latest snapshots. It is implemented in `src/compare_snapshots.py` and can be reproduced with:

```bash
python src/compare_snapshots.py
```

The baseline-to-latest comparison (2026-11-29 to 2026-12-07) reported:

| Raw NASA field | Asteroids with changed values |
|---|---:|
| `name` | 1 |
| `name_limited` | 1 |
| `designation` | 0 |
| `absolute_magnitude_h` | 0 |
| `is_potentially_hazardous_asteroid` | 0 |
| `is_sentry_object` | 0 |
| `estimated_diameter.kilometers.estimated_diameter_min` | 0 |
| `estimated_diameter.kilometers.estimated_diameter_max` | 0 |
| `orbital_data.eccentricity` | 280 |
| `orbital_data.inclination` | 280 |
| `orbital_data.minimum_orbit_intersection` | 13 |
| `orbital_data.semi_major_axis` | 280 |
| `orbital_data.perihelion_distance` | 280 |
| `orbital_data.aphelion_distance` | 280 |
| `orbital_data.orbital_period` | 280 |
| `orbital_data.orbit_class.orbit_class_type` | 0 |

The observed orbital changes were small numerical revisions. They do not require historical serving versions because the current analytical questions use the latest available orbital solution.

**Example:** Asteroid ID `2419624` changed its name from `419624 (2010 SO16)` to `419624 Prithvi (2010 SO16)`. Its `name_limited` value changed from `NULL` to `Prithvi`.

The comparison script reads locally stored raw JSON files without making API requests or modifying the database. It reports complete snapshots, pairwise differences, changed-field counts and example records. The evidence is limited to the six complete snapshots, the 5,000 shared asteroid IDs and the fields examined by the script; it does not imply that no other attributes changed outside this scope.

### Changes of identity

Three pairs of NASA identifiers were identified as duplicate records representing the same physical asteroids. These are identity-resolution cases, not Type 2 historical versions.

| Duplicate source ID | Resolved numbered ID | Evidence |
|---|---|---|
| `3430309` | `2614134` | Same provisional designation `(2008 TC4)`, matching H value and the same listed approach. |
| `3801936` | `2678976` | Same provisional designation `(2018 EH4)` and matching approach; only small H and miss-distance differences were observed. |
| `54051300` | `2679786` | Same provisional designation `(2020 QG3)`, H value and listed approach. |

These records are resolved under their numbered asteroid IDs using `asteroid_identity_map`. The serving layer includes only records with `identity_flag = 'ok'`, ensuring that each physical asteroid is represented once.

This distinction prevents duplicate identifiers from being treated as separate asteroids or as historical versions of the same entity. `body_alias_map` is separate reference data, not asteroid history. It contains six standard body-name mappings, including `Merc` to `Mercury` and `Juptr` to `Jupiter`.

---

## 4. Physical design, measured

### Database size and rows

The following measurements were produced by `python src/measure.py` after the successful `--skip-ingest` pipeline run `09d15900` at approximately `2026-12-14T17:44Z`. The serving build completed in 0.81 seconds. Pipeline validation reported 11 PASS, 1 WARN and 0 STOP. The warning concerned data freshness: the newest raw retrieval was 171.5 hours old, above the 36-hour limit.

| Metric | Value |
|---|---:|
| Database file | 47,976,448 bytes (45.754 MiB) |
| SQLite page size | 4,096 bytes |
| SQLite page count | 11,713 |
| Freelist pages | 0 |

| Object | Type | Rows |
|---|---|---:|
| `approach_clean` | Table | 152,353 |
| `approaches` | Table | 152,353 |
| `asteroid_clean` | Table | 5,212 |
| `asteroid_identity_map` | Table | 3 |
| `asteroids` | Table | 5,212 |
| `body_alias_map` | Table | 6 |
| `orbit_clean` | Table | 5,000 |
| `orbits` | Table | 5,000 |
| `quarantine` | Table | 0 |
| `serving_asteroid` | Table | 5,209 |
| `serving_earth_decade` | Table | 65 |
| `v_approach_clean` | View | 152,353 returned rows |
| `v_asteroid_clean` | View | 5,212 returned rows |

### Growth and 100× estimate

Growth is calculated automatically by `src/measure.py` using successful `src/clean.py` observations recorded in `data/pipeline_log.db`. The measurement extracts the `approach_clean` row count from each successful clean-step summary and uses the corresponding step finish time.

| Observation | UTC | Rows |
|---|---|---:|
| First successful observation | 2026-11-30 08:56:58 | 151,842 |
| Latest successful observation | 2026-12-14 17:45:50 | 152,353 |
| Elapsed time | 14.37 days | — |
| Net increase | — | +511 |
| Average observed net growth | — | **35.57 rows/day** |

The largest tables are `approach_clean` and `approaches`, both containing 152,353 rows. The 100× target is 15,235,300 rows, requiring 15,082,947 additional rows. At the observed net growth rate of 35.57 rows/day, the linear projection is approximately 424,072 days or **1,161.1 years**.

A 100× extrapolation of the current database file size is approximately **4.47 GiB**. These are arithmetic projections based on a short and uneven observation period, not forecasts or benchmark results. The pipeline log includes runs with no additional rows, so the actual growth rate may change.

### Q1–Q5 plans and timings

`measure.py` opens `data/asteroids.db` in read-only mode, enables `PRAGMA query_only`, performs one warm-up execution and reports five complete-fetch timings for each serving query. The following times are from the latest run on 2026-12-14. Times are machine-dependent; plans and row counts describe the measured database.

| Query | Rows returned | Five runs (ms) | Median (ms) |
|---|---:|---|---:|
| Q1 | 2 | 13.699, 13.607, 16.029, 14.804, 14.613 | **14.613** |
| Q2 | 8 | 26.843, 25.563, 27.133, 26.074, 25.099 | **26.074** |
| Q3 | 10 | 12.480, 11.630, 11.729, 11.633, 11.830 | **11.729** |
| Q4 | 33 | 0.660, 0.644, 0.946, 0.596, 0.415 | **0.644** |
| Q5 | 3,473 | 10.762, 10.283, 10.012, 10.150, 10.477 | **10.283** |

**Execution plans (SQLite `EXPLAIN QUERY PLAN`):**

```text
Q1
2|0|0 CO-ROUTINE ranked
5|2|0 CO-ROUTINE (subquery-3)
8|5|0 CO-ROUTINE (subquery-4)
11|8|216 SCAN serving_asteroid
25|8|0 USE TEMP B-TREE FOR ORDER BY
42|5|214 SCAN (subquery-4)
98|5|0 USE TEMP B-TREE FOR ORDER BY
116|2|214 SCAN (subquery-3)
170|0|214 SCAN ranked
182|0|0 USE TEMP B-TREE FOR GROUP BY
224|0|0 USE TEMP B-TREE FOR ORDER BY

Q2
2|0|0 CO-ROUTINE ranked
5|2|0 CO-ROUTINE (subquery-4)
8|5|0 CO-ROUTINE (subquery-5)
11|8|216 SCAN serving_asteroid
30|8|0 USE TEMP B-TREE FOR ORDER BY
50|5|206 SCAN (subquery-5)
112|5|0 USE TEMP B-TREE FOR ORDER BY
133|2|206 SCAN (subquery-4)
192|0|206 SCAN r
204|0|0 USE TEMP B-TREE FOR GROUP BY
243|0|0 CORRELATED SCALAR SUBQUERY 2
248|243|216 SCAN s
273|0|0 USE TEMP B-TREE FOR ORDER BY

Q3
2|0|0 CO-ROUTINE binned
5|2|0 CO-ROUTINE (subquery-3)
8|5|216 SCAN serving_asteroid
25|5|0 USE TEMP B-TREE FOR ORDER BY
41|2|206 SCAN (subquery-3)
88|0|206 SCAN binned
91|0|0 USE TEMP B-TREE FOR GROUP BY

Q4
8|0|225 SCAN serving_earth_decade USING INDEX sqlite_autoindex_serving_earth_decade_1
11|0|0 USE TEMP B-TREE FOR GROUP BY

Q5
2|0|216 SCAN serving_asteroid
```

`SCAN` is appropriate for the current small serving tables. Q1–Q3 also use temporary B-trees for ordering or grouping. Q2 has the highest median execution time (26.074 ms) and performs a second scan through a correlated scalar subquery. Q1, Q3, Q4 and Q5 have median execution times below 15 ms on the measured database.

### Indexes

The current measured serving-layer index configuration is:

| Index | Used by | Measured plan | Decision |
|---|---|---|---|
| No secondary index on `serving_asteroid` | Q1, Q2, Q3 and Q5 | Full table scans; Q1–Q3 also use temporary B-trees. | No additional index is currently justified by the measured workload. Reconsider as the table grows or query latency increases materially. |
| `sqlite_autoindex_serving_earth_decade_1` (composite primary key) | Q4 | `SCAN serving_earth_decade USING INDEX sqlite_autoindex_serving_earth_decade_1` | Retained as the index enforcing the table's composite primary key; it is not an added secondary index. |

No secondary index beyond the primary-key structure is currently justified. The current workload scans a 5,209-row `serving_asteroid` table. Q2 is the slowest query at 26.074 ms and uses a correlated scalar subquery with a second scan. The current execution plan does not demonstrate that a simple secondary index would eliminate this work. Adding an index would introduce additional storage and rebuild costs without a demonstrated query benefit. Q2 should be investigated first if the dataset grows or its performance degrades. Any future candidate should be tested on a database copy, recording the plan and latency before and after, the serving build time with and without the index, and the database file size with and without it. For serving tables rebuilt on every run, a future index should be created after the INSERT, inside the build transaction.

### The storage choice

SQLite is appropriate for the current local batch workflow: the database file is 45.754 MiB, the largest table contains 152,353 rows, the serving build took 0.81 seconds, and the five query medians range from 0.644 ms to 26.074 ms. Q2 is the slowest query and should be monitored as the dataset grows. There is no demonstrated need for concurrent multi-writer access or a separate database service. At 100×, benchmark serving build time, Q2 latency, storage and concurrency before considering PostgreSQL or a columnar store; file size alone is not a reason to migrate.

### Views or tables

| Serving object | Choice | Reason |
|---|---|---|
| `serving_asteroid` | Physical table, rebuilt by pipeline | Stores identity resolution, per-asteroid approach aggregates and coverage once; reconciled before queries read it. |
| `serving_earth_decade` | Physical table, rebuilt by pipeline | Stores decade/label/timing aggregates and additive components once; Q4 reads 65 prepared rows. |

### Complete `measure.py` output (2026-12-14)

The following is the output from the latest `python src/measure.py` execution. The local absolute path is represented as the repository-relative path so the document does not depend on a particular machine's folder name.

```text
========================================================================
NASA DATA PIPELINE - PHYSICAL DESIGN MEASUREMENTS
========================================================================
Database: data/asteroids.db
File size: 47,976,448 bytes
File size: 45.754 MiB
Page count: 11,713
Page size: 4,096 bytes
Freelist pages: 0

========================================================================
ALL DATABASE TABLES AND ROW COUNTS
========================================================================
TABLE | approach_clean                 |      152,353 rows
TABLE | approaches                     |      152,353 rows
TABLE | asteroid_clean                 |        5,212 rows
TABLE | asteroid_identity_map          |            3 rows
TABLE | asteroids                      |        5,212 rows
TABLE | body_alias_map                 |            6 rows
TABLE | orbit_clean                    |        5,000 rows
TABLE | orbits                         |        5,000 rows
TABLE | quarantine                     |            0 rows
TABLE | serving_asteroid               |        5,209 rows
TABLE | serving_earth_decade           |           65 rows
VIEW  | v_approach_clean               |      152,353 rows
VIEW  | v_asteroid_clean               |        5,212 rows

========================================================================
DATA GROWTH AND 100x PROJECTION
========================================================================
Growth source table: approach_clean
Current approach_clean rows: 152,353
Largest table(s): approach_clean, approaches (152,353 rows)

Successful clean observations: 7
First observation: 2026-11-30T08:56:58+00:00 | 151,842 rows
Latest observation: 2026-12-14T17:45:50+00:00 | 152,353 rows
Elapsed time: 14.37 days
Net row increase: +511
Average observed growth: 35.57 rows/day

100x target: 15,235,300 rows
Additional rows required: 15,082,947
Estimated time to 100x: 424,072 days
Estimated time to 100x: 1,161.1 years

100x database file-size extrapolation: 4.47 GiB
NOTE: This is a linear extrapolation from observed growth, not a forecast or a 100x benchmark.

========================================================================
SERVING TABLE INDEXES
========================================================================

serving_asteroid:
  No indexes

serving_earth_decade:
  (0, 'sqlite_autoindex_serving_earth_decade_1', 1, 'pk', 0)

========================================================================
QUERY PLANS AND PERFORMANCE
========================================================================

========================================================================
QUERY: serving_q1_gap.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 0 | CO-ROUTINE ranked
  5 | 2 | 0 | CO-ROUTINE (subquery-3)
  8 | 5 | 0 | CO-ROUTINE (subquery-4)
  11 | 8 | 216 | SCAN serving_asteroid
  25 | 8 | 0 | USE TEMP B-TREE FOR ORDER BY
  42 | 5 | 214 | SCAN (subquery-4)
  98 | 5 | 0 | USE TEMP B-TREE FOR ORDER BY
  116 | 2 | 214 | SCAN (subquery-3)
  170 | 0 | 214 | SCAN ranked
  182 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY
  224 | 0 | 0 | USE TEMP B-TREE FOR ORDER BY

PERFORMANCE:
  Result rows: 2
  Measured runs: 5
  Five runs (ms): 13.699, 13.607, 16.029, 14.804, 14.613
  Median: 14.613 ms

========================================================================
QUERY: serving_q2_gap_by_class.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 0 | CO-ROUTINE ranked
  5 | 2 | 0 | CO-ROUTINE (subquery-4)
  8 | 5 | 0 | CO-ROUTINE (subquery-5)
  11 | 8 | 216 | SCAN serving_asteroid
  30 | 8 | 0 | USE TEMP B-TREE FOR ORDER BY
  50 | 5 | 206 | SCAN (subquery-5)
  112 | 5 | 0 | USE TEMP B-TREE FOR ORDER BY
  133 | 2 | 206 | SCAN (subquery-4)
  192 | 0|206 SCAN r
  204 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY
  243 | 0 | 0 | CORRELATED SCALAR SUBQUERY 2
  248 | 243 | 216 | SCAN s
  273 | 0 | 0 | USE TEMP B-TREE FOR ORDER BY

PERFORMANCE:
  Result rows: 8
  Measured runs: 5
  Five runs (ms): 26.843, 25.563, 27.133, 26.074, 25.099
  Median: 26.074 ms

========================================================================
QUERY: serving_q3_orbit_size.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 0 | CO-ROUTINE binned
  5 | 2 | 0 | CO-ROUTINE (subquery-3)
  8 | 5 | 216 | SCAN serving_asteroid
  25 | 5 | 0 | USE TEMP B-TREE FOR ORDER BY
  41 | 2 | 206 | SCAN (subquery-3)
  88 | 0 | 206 | SCAN binned
  91 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY

PERFORMANCE:
  Result rows: 10
  Measured runs: 5
  Five runs (ms): 12.480, 11.630, 11.729, 11.633, 11.830
  Median: 11.729 ms

========================================================================
QUERY: serving_q4_decades.sql
========================================================================

EXPLAIN QUERY PLAN:
  8 | 0 | 225 | SCAN serving_earth_decade USING INDEX sqlite_autoindex_serving_earth_decade_1
  11 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY

PERFORMANCE:
  Result rows: 33
  Measured runs: 5
  Five runs (ms): 0.660, 0.644, 0.946, 0.596, 0.415
  Median: 0.644 ms

========================================================================
QUERY: serving_q5_training.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 216 | SCAN serving_asteroid

PERFORMANCE:
  Result rows: 3,473
  Measured runs: 5
  Five runs (ms): 10.762, 10.283, 10.012, 10.150, 10.477
  Median: 10.283 ms

========================================================================
MEASUREMENTS COMPLETED
Database connection: READ ONLY
Pipeline log connection: READ ONLY
Warm-up runs/query: 1
Measured runs/query: 5
========================================================================
```

### Database size and rows

The following measurements were produced by `python src/measure.py` after the successful `--skip-ingest` pipeline run `09d15900` at approximately `2026-12-14T17:44Z`. The serving build completed in 0.81 seconds. Pipeline validation reported 11 PASS, 1 WARN and 0 STOP. The warning concerned data freshness: the newest raw retrieval was 171.5 hours old, above the 36-hour limit.

| Metric | Value |
|---|---:|
| Database file | 47,976,448 bytes (45.754 MiB) |
| SQLite page size | 4,096 bytes |
| SQLite page count | 11,713 |
| Freelist pages | 0 |

| Object | Type | Rows |
|---|---|---:|
| `approach_clean` | Table | 152,353 |
| `approaches` | Table | 152,353 |
| `asteroid_clean` | Table | 5,212 |
| `asteroid_identity_map` | Table | 3 |
| `asteroids` | Table | 5,212 |
| `body_alias_map` | Table | 6 |
| `orbit_clean` | Table | 5,000 |
| `orbits` | Table | 5,000 |
| `quarantine` | Table | 0 |
| `serving_asteroid` | Table | 5,209 |
| `serving_earth_decade` | Table | 65 |
| `v_approach_clean` | View | 152,353 returned rows |
| `v_asteroid_clean` | View | 5,212 returned rows |

### Growth and 100× estimate

Growth is calculated automatically by `src/measure.py` using successful `src/clean.py` observations recorded in `data/pipeline_log.db`. The measurement extracts the `approach_clean` row count from each successful clean-step summary and uses the corresponding step finish time.

| Observation | UTC | Rows |
|---|---|---:|
| First successful observation | 2026-11-30 08:56:58 | 151,842 |
| Latest successful observation | 2026-12-12 10:56:03 | 152,353 |
| Elapsed time | 12.08 days | — |
| Net increase | — | +511 |
| Average observed net growth | — | **42.29 rows/day** |

The largest tables are `approach_clean` and `approaches`, both containing 152,353 rows. The 100× target is 15,235,300 rows, requiring 15,082,947 additional rows. At the observed net growth rate of 42.29 rows/day, the linear projection is approximately 356,639 days or **976.4 years**.

A 100× extrapolation of the current database file size is approximately **4.47 GiB**. These are arithmetic projections based on a short and uneven observation period, not forecasts or benchmark results. The pipeline log includes runs with no additional rows, so the actual growth rate may change.

### Q1–Q5 plans and timings

`measure.py` opens `data/asteroids.db` in read-only mode, enables `PRAGMA query_only`, performs one warm-up execution and reports five complete-fetch timings for each serving query. The following times are from the latest run on 2026-12-12. Times are machine-dependent; plans and row counts describe the measured database.

| Query | Rows returned | Five runs (ms) | Median (ms) |
|---|---:|---|---:|
| Q1 | 2 | 12.969, 12.811, 12.515, 12.452, 12.413 | **12.515** |
| Q2 | 8 | 23.475, 23.601, 23.684, 23.354, 23.278 | **23.475** |
| Q3 | 10 | 10.811, 10.780, 10.623, 10.583, 10.519 | **10.623** |
| Q4 | 33 | 0.339, 0.324, 0.320, 0.335, 0.318 | **0.324** |
| Q5 | 3,473 | 9.759, 9.760, 9.747, 9.429, 9.217 | **9.747** |

**Execution plans (SQLite `EXPLAIN QUERY PLAN`):**

```text
Q1
2|0|0 CO-ROUTINE ranked
5|2|0 CO-ROUTINE (subquery-3)
8|5|0 CO-ROUTINE (subquery-4)
11|8|216 SCAN serving_asteroid
25|8|0 USE TEMP B-TREE FOR ORDER BY
42|5|214 SCAN (subquery-4)
98|5|0 USE TEMP B-TREE FOR ORDER BY
116|2|214 SCAN (subquery-3)
170|0|214 SCAN ranked
182|0|0 USE TEMP B-TREE FOR GROUP BY
224|0|0 USE TEMP B-TREE FOR ORDER BY

Q2
2|0|0 CO-ROUTINE ranked
5|2|0 CO-ROUTINE (subquery-4)
8|5|0 CO-ROUTINE (subquery-5)
11|8|216 SCAN serving_asteroid
30|8|0 USE TEMP B-TREE FOR ORDER BY
50|5|206 SCAN (subquery-5)
112|5|0 USE TEMP B-TREE FOR ORDER BY
133|2|206 SCAN (subquery-4)
192|0|206 SCAN r
204|0|0 USE TEMP B-TREE FOR GROUP BY
243|0|0 CORRELATED SCALAR SUBQUERY 2
248|243|216 SCAN s
273|0|0 USE TEMP B-TREE FOR ORDER BY

Q3
2|0|0 CO-ROUTINE binned
5|2|0 CO-ROUTINE (subquery-3)
8|5|216 SCAN serving_asteroid
25|5|0 USE TEMP B-TREE FOR ORDER BY
41|2|206 SCAN (subquery-3)
88|0|206 SCAN binned
91|0|0 USE TEMP B-TREE FOR GROUP BY

Q4
8|0|225 SCAN serving_earth_decade USING INDEX sqlite_autoindex_serving_earth_decade_1
11|0|0 USE TEMP B-TREE FOR GROUP BY

Q5
2|0|216 SCAN serving_asteroid
```

`SCAN` is appropriate for the current small serving tables. Q1–Q3 also use temporary B-trees for ordering or grouping. Q2 has the highest median execution time (23.475 ms) and performs a second scan through a correlated scalar subquery. All five query medians are below 24 ms on the measured database.

### Indexes

The current measured serving-layer index configuration is:

| Index | Used by | Measured plan | Decision |
|---|---|---|---|
| No secondary index on `serving_asteroid` | Q1, Q2, Q3 and Q5 | Full table scans; Q1–Q3 also use temporary B-trees. | No additional index is justified by the current row count and measured query times. Reconsider as the table grows or query latency increases materially. |
| `sqlite_autoindex_serving_earth_decade_1` (composite primary key) | Q4 | `SCAN serving_earth_decade USING INDEX sqlite_autoindex_serving_earth_decade_1` | Retained as the index enforcing the table's composite primary key; it is not an added secondary index. |

No secondary index beyond the primary-key structure is currently justified. The current workload scans a 5,209-row `serving_asteroid` table and all query medians are below 24 ms. Adding an index would add storage and rebuild work without a demonstrated query benefit. Q2 should be reconsidered first if the dataset grows or its performance degrades. Any future candidate should be tested on a database copy, recording the plan and latency before and after, the serving build time with and without the index, and the database file size with and without it. For serving tables rebuilt on every run, a future index should be created after the INSERT, inside the build transaction.

### The storage choice

SQLite is appropriate for the current local batch workflow: the database file is 45.754 MiB, the largest table contains 152,353 rows, the serving build took 0.80 seconds, and all five query medians are below 24 ms. There is no demonstrated need for concurrent multi-writer access or a separate database service. At 100×, benchmark serving build time, Q2 latency, storage and concurrency before considering PostgreSQL or a columnar store; file size alone is not a reason to migrate.

### Views or tables

| Serving object | Choice | Reason |
|---|---|---|
| `serving_asteroid` | Physical table, rebuilt by pipeline | Stores identity resolution, per-asteroid approach aggregates and coverage once; reconciled before queries read it. |
| `serving_earth_decade` | Physical table, rebuilt by pipeline | Stores decade/label/timing aggregates and additive components once; Q4 reads 65 prepared rows. |

### Complete `measure.py` output (2026-12-12)

The following is the output from the latest `python src/measure.py` execution. The local absolute path is represented as the repository-relative path so the document does not depend on a particular machine's folder name.

```text
========================================================================
NASA DATA PIPELINE - PHYSICAL DESIGN MEASUREMENTS
========================================================================
Database: data/asteroids.db
File size: 47,976,448 bytes
File size: 45.754 MiB
Page count: 11,713
Page size: 4,096 bytes
Freelist pages: 0

========================================================================
ALL DATABASE TABLES AND ROW COUNTS
========================================================================
TABLE | approach_clean                 |      152,353 rows
TABLE | approaches                     |      152,353 rows
TABLE | asteroid_clean                 |        5,212 rows
TABLE | asteroid_identity_map          |            3 rows
TABLE | asteroids                      |        5,212 rows
TABLE | body_alias_map                 |            6 rows
TABLE | orbit_clean                    |        5,000 rows
TABLE | orbits                         |        5,000 rows
TABLE | quarantine                     |            0 rows
TABLE | serving_asteroid               |        5,209 rows
TABLE | serving_earth_decade           |           65 rows
VIEW  | v_approach_clean               |      152,353 rows
VIEW  | v_asteroid_clean               |        5,212 rows

========================================================================
DATA GROWTH AND 100x PROJECTION
========================================================================
Growth source table: approach_clean
Current approach_clean rows: 152,353
Largest table(s): approach_clean, approaches (152,353 rows)

Successful clean observations: 6
First observation: 2026-11-30T08:56:58+00:00 | 151,842 rows
Latest observation: 2026-12-12T10:56:03+00:00 | 152,353 rows
Elapsed time: 12.08 days
Net row increase: +511
Average observed growth: 42.29 rows/day

100x target: 15,235,300 rows
Additional rows required: 15,082,947
Estimated time to 100x: 356,639 days
Estimated time to 100x: 976.4 years

100x database file-size extrapolation: 4.47 GiB
NOTE: This is a linear extrapolation from observed growth, not a forecast or a 100x benchmark.

========================================================================
SERVING TABLE INDEXES
========================================================================

serving_asteroid:
  No indexes

serving_earth_decade:
  (0, 'sqlite_autoindex_serving_earth_decade_1', 1, 'pk', 0)

========================================================================
QUERY PLANS AND PERFORMANCE
========================================================================

========================================================================
QUERY: serving_q1_gap.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 0 | CO-ROUTINE ranked
  5 | 2 | 0 | CO-ROUTINE (subquery-3)
  8 | 5 | 0 | CO-ROUTINE (subquery-4)
  11 | 8 | 216 | SCAN serving_asteroid
  25 | 8 | 0 | USE TEMP B-TREE FOR ORDER BY
  42 | 5 | 214 | SCAN (subquery-4)
  98 | 5 | 0 | USE TEMP B-TREE FOR ORDER BY
  116 | 2 | 214 | SCAN (subquery-3)
  170 | 0 | 214 | SCAN ranked
  182 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY
  224 | 0 | 0 | USE TEMP B-TREE FOR ORDER BY

PERFORMANCE:
  Result rows: 2
  Measured runs: 5
  Five runs (ms): 12.969, 12.811, 12.515, 12.452, 12.413
  Median: 12.515 ms

========================================================================
QUERY: serving_q2_gap_by_class.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 0 | CO-ROUTINE ranked
  5 | 2 | 0 | CO-ROUTINE (subquery-4)
  8 | 5 | 0 | CO-ROUTINE (subquery-5)
  11 | 8 | 216 | SCAN serving_asteroid
  30 | 8 | 0 | USE TEMP B-TREE FOR ORDER BY
  50 | 5 | 206 | SCAN (subquery-5)
  112 | 5 | 0 | USE TEMP B-TREE FOR ORDER BY
  133 | 2 | 206 | SCAN (subquery-4)
  192 | 0 | 206 | SCAN r
  204 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY
  243 | 0 | 0 | CORRELATED SCALAR SUBQUERY 2
  248 | 243 | 216 | SCAN s
  273 | 0 | 0 | USE TEMP B-TREE FOR ORDER BY

PERFORMANCE:
  Result rows: 8
  Measured runs: 5
  Five runs (ms): 23.475, 23.601, 23.684, 23.354, 23.278
  Median: 23.475 ms

========================================================================
QUERY: serving_q3_orbit_size.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 0 | CO-ROUTINE binned
  5 | 2 | 0 | CO-ROUTINE (subquery-3)
  8 | 5 | 216 | SCAN serving_asteroid
  25 | 5 | 0 | USE TEMP B-TREE FOR ORDER BY
  41 | 2 | 206 | SCAN (subquery-3)
  88 | 0 | 206 | SCAN binned
  91 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY

PERFORMANCE:
  Result rows: 10
  Measured runs: 5
  Five runs (ms): 10.811, 10.780, 10.623, 10.583, 10.519
  Median: 10.623 ms

========================================================================
QUERY: serving_q4_decades.sql
========================================================================

EXPLAIN QUERY PLAN:
  8 | 0 | 225 | SCAN serving_earth_decade USING INDEX sqlite_autoindex_serving_earth_decade_1
  11 | 0 | 0 | USE TEMP B-TREE FOR GROUP BY

PERFORMANCE:
  Result rows: 33
  Measured runs: 5
  Five runs (ms): 0.339, 0.324, 0.320, 0.335, 0.318
  Median: 0.324 ms

========================================================================
QUERY: serving_q5_training.sql
========================================================================

EXPLAIN QUERY PLAN:
  2 | 0 | 216 | SCAN serving_asteroid

PERFORMANCE:
  Result rows: 3,473
  Measured runs: 5
  Five runs (ms): 9.759, 9.760, 9.747, 9.429, 9.217
  Median: 9.747 ms

========================================================================
MEASUREMENTS COMPLETED
Database connection: READ ONLY
Pipeline log connection: READ ONLY
Warm-up runs/query: 1
Measured runs/query: 5
========================================================================
```

---

## 5. Validation

`build_serving.py` reconciles inside its own transaction (section 2), so a build that does not add up is never
committed. `validate.py` checks the serving tables again **from outside, after the commit**, as the next pipeline
step: it catches what the build cannot see of itself (a table changed or dropped after the build, a build that
compared a wrong number with itself) and it is what `--self-test` can break on purpose.

**Every comparison recomputes the core side from the cleaned tables**, with the build's rules (Earth approaches
with a non-NULL cleaned miss distance, of resolved asteroids; the decade table also needs a label). It never
compares a serving table with another serving table: the build's own check "decade total = asteroid total" would
pass if both were wrong the same way. All SQL is fixed text; the two constants it shares with the build
(`MIN_EARTH_APPROACHES`, the complete-decade range) are imported from `build_serving.py`, not copied.

### The checks

| Check | Level | What it compares | Catches |
|---|---|---|---|
| Serving tables present | STOP | both tables exist, and are not empty while the core is not | a build that never committed; the other serving checks are skipped |
| Serving reconciliation | STOP | 6 totals against the core: rows = resolved asteroids; `SUM` of `n_earth`, `n_earth_past`, `n_earth_unusual`; the decade table's `SUM(n_approaches)` and `SUM(sum_miss_km)` | rows or approaches lost or added |
| Serving exactly once | STOP | resolved asteroids missing from `serving_asteroid`; a row for a duplicate NASA id that was resolved to another (M3 I-08); a `source_id` on two rows; decade groups missing; a decade group on two rows | the identity rule broken, records dropped or counted twice |
| Serving orphans | STOP | `serving_asteroid` rows with no `asteroid_clean` row, no `asteroids` row, or orbit columns with no `orbit_clean` row; decade groups with no Earth approach behind them | rows that come from nowhere (stale or hand-made) |
| Serving additive parts | STOP | **per row**, not per total: each asteroid's `n_earth`, `n_earth_past`, `n_earth_unusual`, `n_earth_velocity`, closest and farthest pass against its own approaches; `past + predicted = all`; `is_covered = (n_earth >= 3)`; each decade group's counts, minimum and sums against its approaches (sums of REAL within a relative 1e-9) | errors that cancel out in a total: one approach moved from one group to another |
| Serving coverage | WARN | share of asteroids with an orbit row and at least one Earth approach that are covered (≥ 3 approaches); all 30 complete decades (1900–2190) present | a collapse of what the source lists, which would make Q1–Q3 answer on too few asteroids |

**Why the coverage WARN is at 80%, and leaves feed-only asteroids out.** Among asteroids with an orbit row the
covered share is 84.2% on both the 2026-10-17 data and the 2026-12-07 data (3,473 of 4,124), because the browse
pages list the same asteroids with their full approach history. Feed-only asteroids (202 on 2026-12-07) have no
orbit row and exactly one Earth approach each, so they are never covered; counting them would lower the share a
little with every daily feed until the WARN fired on every run, the same trap as `designation` in M5. They are
printed as an INFO line instead. A drop of four points below today's value means the source lost approach history,
not that a few asteroids were added.

Output on the 2026-12-07 data (after a full `--skip-ingest` run; run time 2026-12-14T14:55Z; whole report in
`m6_validation.txt`):

```text
[PASS] Serving tables present: serving_asteroid 5,202 rows, serving_earth_decade 65 rows
  ok: serving_asteroid rows = resolved asteroids: 5,202 vs core 5,202
  ok: SUM(n_earth) = Earth approaches: 106,809 vs core 106,809
  ok: SUM(n_earth_past) = past Earth approaches: 47,827 vs core 47,827
  ok: SUM(n_earth_unusual) = unusual Earth approaches: 990 vs core 990
  ok: SUM(n_approaches) by decade = labelled Earth approaches: 106,809 vs core 106,809
  ok: SUM(sum_miss_km) by decade = total miss distance: 3,962,563,194,396 vs core 3,962,563,194,396
[PASS] Serving reconciliation: 6 totals equal the core tables
[PASS] Serving exactly once: 0 rows in each of 5 checks
[PASS] Serving orphans: 0 rows in each of 4 checks
[PASS] Serving additive parts: 0 rows in each of 3 checks
  feed-only asteroids with one Earth approach, not judged: 202
[PASS] Serving coverage: 3,473 of 4,124 asteroids with an orbit and an Earth approach have >= 3 (84.2%, WARN below 80%); complete decades 30 of 30
SUMMARY pass=11 warn=1 stop=0 info=2 status=PASS_WITH_WARNINGS
```

The one WARN is Freshness (168.7 h): this rebuild used the raw data landed on 2026-12-07, without a new ingest.
All validation together takes 0.4 s.

### Each STOP made to fail

`python src/validate.py --self-test` copies the database to a temporary file once per drill, breaks one thing in
the copy, runs the whole validation on it and checks two things: the exit code is 1, **and the named check is one
of the STOPs** (an exit 1 from some other check would not prove this one works). It first validates an unchanged
copy, which must raise no STOP. The real database is never written. Every STOP check in `validate.py` has a drill,
the three from M3, the one from M5 and the five from M6:

| # | STOP check | What the drill breaks | STOPs raised | Result |
|---:|---|---|---|---|
| 0 | (baseline) | nothing | none, exit 0 | ✅ |
| 1 | Row count equality | one `asteroid_clean` row deleted | Row count equality, Serving reconciliation, Serving orphans, Serving additive parts | ✅ |
| 2 | Impossible values | one eccentricity set to 1.5 | Impossible values | ✅ |
| 3 | Foreign key integrity | `resolved_asteroid_key` pointing to an asteroid that does not exist | Foreign key integrity | ✅ |
| 4 | Freshness | every raw row deleted (no data at all) | Row count equality, Foreign key integrity, Freshness, Serving orphans | ✅ |
| 5 | Serving tables present | `serving_earth_decade` dropped | Serving tables present | ✅ |
| 6 | Serving reconciliation | one asteroid's `n_earth` and `n_earth_predicted` raised by 1 | Serving reconciliation, Serving additive parts | ✅ |
| 7 | Serving exactly once | a resolved duplicate NASA id given its own serving row (counted twice) | Serving reconciliation, Serving exactly once, Serving additive parts | ✅ |
| 8 | Serving orphans | a `serving_asteroid` row for an asteroid key that is in no core table | Foreign key integrity, Serving reconciliation, Serving orphans, Serving additive parts | ✅ |
| 9 | Serving additive parts | one approach moved between two decade groups: every total still equal | Serving additive parts only | ✅ |

```text
SELF-TEST RESULT: 9/9 passed
```

(whole output in `m6_validation_selftest.txt`). Drill 9 is the reason for the per-row check: a change that keeps
every total equal passes reconciliation and is caught only by comparing each group with its own approaches. Drill 1
shows the layers catching the same fault from both sides: the core lost a row (Row count equality) and the serving
table still holds it (Serving orphans).

## 6. What this design does not handle

The design answers Q1–Q5 from one table each, using the latest retrieval. Each row below describes a question the current design cannot answer, or can answer only by going back to the core tables, and the first design change we would make to support it.

| Question it does not answer | Why not | First design change |
|---|---|---|
| "What was this asteroid's orbit, or its hazard label, on a given date?" | Asteroid descriptive attributes use Type 1 history (section 3): a new retrieval overwrites the previous value. Between 2026-11-29 and 2026-12-07, 280 asteroids had their orbital values revised and 13 had their MOID changed. Previous values remain available only in the preserved raw snapshots. | Introduce a Type 2 `asteroid_version` table containing versioned descriptive attributes with `valid_from` and `valid_to` timestamps derived from `retrieved_at`. Build it from the preserved raw snapshots and keep `serving_asteroid` as the current-state serving table. |
| "How often did NASA move a predicted approach, and by how much?" | The raw NASA JSON snapshots are preserved, but the relational `approaches` table keeps only the latest version of each approach record. Its guarded upsert updates an existing row when a newer retrieval arrives, so earlier predictions are not retained as queryable relational versions. The serving `timing` category is also evaluated at the run time, meaning that an approach can move from predicted to past between runs. | Introduce an `approach_snapshot` table to preserve one record per observed approach and retrieval, including `asteroid_key`, `orbiting_body`, `epoch_date_close_approach` and `retrieved_at`. A matching rule across retrievals would also be needed to identify the same approach when NASA changes its predicted date. |
| "How many approaches per year, by orbit class and label?" | `serving_earth_decade` is decade × label × timing only; orbit class and finer time information are not included. Answering this question requires querying the 106,809 Earth approaches and joining them with asteroid attributes. | Introduce an approach fact table with a `dim_asteroid` dimension, as proposed in section 2. A year column in the fact table is sufficient; a separate calendar dimension is not required. |
| "How many distinct asteroids pass Earth in each decade?" | A distinct count is non-additive because one asteroid can pass Earth in multiple decades. Therefore, it is not stored in the current serving table (section 2). | Add `n_asteroids` to each decade group and mark it as non-additive ("do not sum across rows"), or calculate it from the approach fact table proposed above. |
| "What is the median miss distance per decade?" | Only sums, counts and the minimum miss distance are stored. A median cannot be reconstructed from these aggregated values. | Introduce a miss-distance histogram per decade group using fixed bins and additive counts, or calculate the median from the approach fact table. |
| "How close do hazardous asteroids come to Venus or Mars?" | The serving tables retain Earth approaches only. 45,534 of the 152,346 approaches with a miss distance (30%) are to other bodies and are not represented in either serving table. | Add `orbiting_body` to the decade table's grain and introduce per-body columns or rows in the asteroid serving table. |
| "Do larger asteroids come closer?" | Estimated diameter bounds are not materialized in `serving_asteroid` (section 3). | If size analysis is required, add NASA's estimated minimum and maximum diameter bounds to `serving_asteroid`. These values should be excluded from M7 model features because of their relationship with absolute magnitude (H) and the potential risk of target leakage. |
| "What share of all near-Earth asteroids is hazardous?" | The dataset is a sample: the 5,000 asteroids from NASA's first 250 Browse pages, together with additional Feed records (M4). Therefore, it does not represent the complete near-Earth asteroid population. No serving-layer design can solve this limitation alone. | Extend ingestion to retrieve all Browse pages or integrate an additional population data source. Only after obtaining population-level data should a population-wide hazardous-asteroid share be calculated. |
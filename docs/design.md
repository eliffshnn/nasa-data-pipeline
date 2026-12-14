# Serving Layer Design — NASA Near-Earth Asteroid Hazard Analysis

**Milestone:** M6 (STORE, revisited) · **Team:** Burak Avşar · Rana Yalçın · Elif Şahin

| Section | Owner |
|---|---|
| 1. The questions · 2. The design | Burak Avşar |
| 3. History · 4. Physical design (`src/measure.py`) | Kişi 2 |
| 5. Validation | Elif Şahin |
| 6. What this design doesn't handle | everyone |

Build and check from a fresh clone with landed raw data:

```bash
python src/run_pipeline.py --skip-ingest   # load -> clean -> build_serving -> validate
python src/measure.py                      # sizes, plans and times quoted in section 4
```

Numbers in sections 1–2 are from a fresh `--skip-ingest` build of the 360 raw files retrieved on 2026-10-17
(run time 2026-12-09T05:00Z).

---

## 1. The questions

Every question comes from the M4 report ([`eda_report.md`](eda_report.md)); Q5 is the table M7 will train on.

| # | Question (one sentence) | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|
| Q1 | How much closer to Earth do potentially hazardous asteroids typically come than the others? | Every report and every model check: it is the project's key number (M4 F-01) | **filter** identity `ok`, label present, miss distance `ok` + `unusual_*` · **clock** UTC, past + predicted · **coverage** ≥ 3 Earth approaches as a sensitivity check · **calendar** none (orbital events) · **history** latest NASA version (type 1, section 3) |
| Q2 | Is that gap the same within each orbit class (Apollo, Amor, Aten, Atira)? | Every comparison of the label groups (M4 F-10, F-11: orbit class is the main confounder) | Q1's rules · **+** orbit class, which needs a join back to `orbits`/`orbit_clean` |
| Q3 | Do asteroids on smaller orbits have more listed Earth approaches? | When reading any approach-based number (M4 F-09: orbit size drives coverage) | Q1's rules · **+** collapsing approaches to one row per asteroid first, so an asteroid with 473 approaches counts once |
| Q4 | How are listed Earth approaches spread over NASA's 1900–2200 window, and how much of it is prediction? | When a result is restricted in time (M4 F-08: past / predicted, incomplete edge decades) | **filter** as Q1 · **clock** UTC year from the epoch, past / predicted from the run time · **coverage** the 1890s and 2200s are incomplete decades |
| Q5 | Which asteroids, with which features, can M7 learn the label from? | Once per M7 training run, as a pipeline step | Q1–Q3's rules · **+** coverage rule, orbit present, and H, MOID and diameter kept out of the features (leakage, M4) |

**What the table decides.** All five questions repeat the same identity, quality and timing rules, and four of them
first collapse ~106,000 Earth approaches to **one row per asteroid**. That collapse, with its rules, belongs in one
serving table built once. Q4 is the only question at another grain (time), so it gets its own small table. No
question groups by day, month, weekday or season, and orbital events have no human calendar (M4 section 5), so
there is no date dimension.

### The core queries (before M6)

- **Q1:** [`sql/queries/core_q1_gap.sql`](../sql/queries/core_q1_gap.sql), the M4 query
  [`closest_earth_clean.sql`](../sql/queries/closest_earth_clean.sql) with the median added. Every rule is a
  `WHERE` line in the query.
- **Q2, Q3, Q5:** [`sql/queries/asteroid_orbit_profile.sql`](../sql/queries/asteroid_orbit_profile.sql) (M4 §6–7):
  the same rules, a CTE that collapses `approach_clean` per asteroid, and a join back to the M2 `orbits` table for
  the orbit class.
- **Q4:** computed in the M4 notebook (§5) from `approach_clean` joined to `approaches` for the date.

### The serving queries (M6)

| # | Query | Answer on the 2026-10-17 data |
|---|---|---|
| Q1 | [`serving_q1_gap.sql`](../sql/queries/serving_q1_gap.sql) | median closest approach 13.07 LD hazardous (n = 1,027) vs 40.22 LD not (n = 3,127) |
| Q2 | [`serving_q2_gap_by_class.sql`](../sql/queries/serving_q2_gap_by_class.sql) | Apollo 12.99 vs 27.61 LD · Aten 9.79 vs 22.10 · Amor 19.19 vs 61.57 · Atira 12.75 vs 53.55 (2 vs 4 asteroids) |
| Q3 | [`serving_q3_orbit_size.sql`](../sql/queries/serving_q3_orbit_size.sql) | mean listed approaches per asteroid fall from 76.4 (smallest tenth of orbits, *a* < 1.01 AU) to 7.8 (largest, *a* > 2.52 AU) |
| Q4 | [`serving_q4_decades.sql`](../sql/queries/serving_q4_decades.sql) | ~3,300–3,600 past approaches per full decade, 5,885 in the 2000s; the 1890s (1 row) and 2200s are marked incomplete |
| Q5 | [`serving_q5_training.sql`](../sql/queries/serving_q5_training.sql) | 3,472 asteroids with label, orbit and ≥ 3 Earth approaches |

**The rules really moved into the build.** Q1 from the core tables and Q1 from the serving table, on the same
database, give the same answer row for row:

```text
core_q1_gap.sql     (0, 3127, 40.22)  (1, 1027, 13.07)
serving_q1_gap.sql  (0, 3127, 40.22)  (1, 1027, 13.07)
```

The core query needs a join, a `GROUP BY` over 106,099 approaches and four filter lines; the serving query reads
5,030 rows and has no rule left in it. The same numbers are in M4 (eda_report.md sections 2 and 7).

---

## 2. The design

```mermaid
erDiagram
    asteroid_clean ||--|| serving_asteroid : "one row per resolved asteroid"
    orbit_clean    ||--o| serving_asteroid : "orbit columns (NULL for feed-only asteroids)"
    approach_clean ||--o{ serving_asteroid : "Earth approaches collapsed per asteroid"
    approach_clean ||--o{ serving_earth_decade : "Earth approaches grouped by decade, label, timing"

    serving_asteroid {
        INTEGER asteroid_key PK
        INTEGER hazardous
        TEXT orbit_class
        REAL semi_major_axis_au
        INTEGER n_earth
        REAL closest_earth_km
        REAL sum_earth_velocity_km_s
        INTEGER n_earth_velocity
        INTEGER is_covered
        REAL listing_limit_au
    }
    serving_earth_decade {
        INTEGER decade PK
        INTEGER hazardous PK
        TEXT timing PK
        INTEGER n_approaches
        REAL sum_miss_km
        REAL min_miss_km
        INTEGER is_complete_decade
    }
```

Both tables are built from the cleaned core tables by [`src/build_serving.py`](../src/build_serving.py); their full
definition, with the grain as a comment in each `CREATE TABLE`, is in
[`sql/serving_schema.sql`](../sql/serving_schema.sql).

| Table | Grain (one sentence) | Rows | Built from | Rebuilt |
|---|---|---:|---|---|
| `serving_asteroid` | One row per resolved asteroid (an `asteroid_clean` row with `identity_flag = 'ok'`). | 5,030 | `asteroid_clean`, `orbit_clean`, `approach_clean`; name and id from `asteroids` | every run, drop and recreate in one transaction |
| `serving_earth_decade` | One row per decade of the approach date (UTC), hazard label and timing (past or predicted), counting the Earth approaches of resolved, labelled asteroids. | 65 | `approach_clean`, `asteroid_clean` | every run, same transaction |

### Every number, classified

| Column | Table | Additive / semi-additive / non-additive | Stored with / how to re-aggregate |
|---|---|---|---|
| `n_earth`, `n_earth_past`, `n_earth_predicted`, `n_earth_unusual`, `n_earth_velocity` | `serving_asteroid` | additive | `SUM` over any set of asteroids |
| `sum_earth_velocity_km_s` | `serving_asteroid` | additive | mean velocity = `SUM(sum_earth_velocity_km_s) / SUM(n_earth_velocity)`, never a mean of means |
| `closest_earth_km`, `closest_earth_ok_km`, `closest_earth_past_km` | `serving_asteroid` | non-additive (a minimum) | re-aggregate with `MIN`; a median over asteroids is computed at query time (Q1, Q2) |
| `farthest_earth_km` | `serving_asteroid` | non-additive (a maximum) | `MAX` |
| `eccentricity`, `inclination_deg`, `semi_major_axis_au`, `perihelion_au`, `absolute_magnitude_h`, `moid_au` | `serving_asteroid` | non-additive (attributes of one asteroid) | never summed; medians or bins over asteroids |
| `is_covered`, `has_orbit`, `hazardous` | `serving_asteroid` | additive as counts (0/1) | `SUM` gives the number of asteroids |
| `n_approaches`, `n_unusual`, `n_velocity` | `serving_earth_decade` | additive | `SUM` over decades, labels or timings |
| `sum_miss_km`, `sum_velocity_km_s` | `serving_earth_decade` | additive | mean = `SUM(sum_…) / SUM(n_…)` (Q4) |
| `min_miss_km` | `serving_earth_decade` | non-additive (a minimum) | `MIN` |

There are no distinct counts across rows: the number of asteroids in a decade would be non-additive (one asteroid
passes in many decades), so it is not stored; it is answered from `serving_asteroid`.

### Rules applied in the build

| Rule | How `build_serving.py` applies it, once |
|---|---|
| Identity | only `asteroid_clean` rows with `identity_flag = 'ok'`: the 3 duplicate NASA ids (M3 I-08) and their 3 Earth approaches are counted once, under the numbered id |
| Quality filter | Earth approaches with a non-NULL cleaned miss distance, i.e. flags `ok` + `unusual_*` (M4 `KEY_FILTER`); invalid and missing values are already NULL in `approach_clean`. The strict filter is kept alongside, as `closest_earth_ok_km` |
| Clock | UTC throughout. Past / predicted comes from `approach_clean.timing_flag`, which `clean.py` computes from the pipeline's `--run-time`; the build makes no time decision of its own. The decade is the UTC year of the epoch, `// 10 * 10` |
| Coverage | as **columns**, never as a `WHERE`: `is_covered` (≥ 3 Earth approaches, the M4 rule), `listing_limit_au` (0.2 or 0.5 AU, M3 I-13 / M4 F-05), `approach_coverage`, `has_orbit`, and `is_complete_decade` (the 1890s and 2200s) |
| Calendar | none: close approaches are orbital events, and no question groups by a human calendar (M4 §5) |
| Label | the cleaned label with its M3 flag next to it (`hazardous_flag` in `serving_asteroid`: 15 `label_rule_mismatch`, 30 `unchecked_no_orbit`, 4,985 `ok`; the 30 are the feed-only asteroids without an orbit row, M4 I-15); H and MOID are kept, marked as label inputs, so M7 can leave them out |
| Orbit class | carried from `orbit_clean.orbit_class_type` (M3 I-14, done in M5); no more join back to the M2 `orbits` table |

**Constants** (top of `build_serving.py`):

- `MIN_EARTH_APPROACHES = 3`: the M4 coverage rule (eda_report.md §4). A minimum over one or two listed passes says
  more about which passes NASA listed than about the orbit. With it, 3,472 of the 4,154 asteroids with an Earth
  approach count as covered. Raising it to 5 or lowering it to 1 changes only `is_covered`, never another column.
- `LISTING_CUTOFF_AU = 0.2005`: a farthest listed pass at or below 0.2 AU (+0.25% for rounding, as in M4) puts the
  asteroid on NASA's 0.2 AU list. It gives 2,072 asteroids at 0.2 AU and 2,082 at 0.5 AU, as M4 found.
- `FIRST_FULL_DECADE = 1900`, `LAST_FULL_DECADE = 2190`: NASA's window is 1900-01-01 to 2200-12-31, so the 1890s hold
  one boundary row (1899-12-31) and the 2200s one year (M4 §5).

### How it is built

- **A pipeline step.** `run_pipeline.py` runs `src/build_serving.py` after `clean.py` and before `validate.py`, as
  its own process with a 300 s timeout, and logs it in `pipeline_run` like every other step. It takes
  `--run-time` from the runner. It imports nothing from a notebook.
- **One transaction.** `DROP TABLE`, `CREATE TABLE` and both `INSERT … SELECT` statements run between one `BEGIN` and
  one `COMMIT`. Before the `COMMIT` the build reconciles its own result with the core (rows = resolved asteroids;
  `SUM(n_earth)` = Earth approaches of resolved asteroids; the decade table's total = the asteroid table's total;
  past + predicted = all). Any error or mismatch rolls everything back and exits 1.
  - Shown on 2026-12-09: with a broken schema file the build failed with `exit 1`, the runner stopped with
    `PIPELINE FAILED at src/build_serving.py with exit code 1`, `validate.py` did not run, and the previous
    `serving_asteroid` (5,030 rows) and `serving_earth_decade` (65 rows) were still there, unchanged.
- **Reproducible.** Two fresh builds of the same raw files with `--run-time 2026-12-09T05:00Z`, each in its own
  copy of the repository, gave identical tables (content hashes over all rows: `serving_asteroid` f0b464994b301488
  in both, `serving_earth_decade` df44ea4b7f19a0a1 in both).
- **No value formatted into SQL.** The constants reach SQL as named parameters (`:min_approaches`,
  `:listing_cutoff_km`, `:first_full_decade`, `:last_full_decade`).

Its log line, from the same run:

```text
SUMMARY serving_asteroid=5030 serving_earth_decade=65 seconds=0.20 ok=1
```

### Star or not

**No star: two wide tables (section 3.3 of the M6 brief).**

1. **Every question is answered by one serving table.** Q1, Q2, Q3 and Q5 read `serving_asteroid` only; Q4 reads
   `serving_earth_decade` only (queries above). No query needs a join.
2. **What a star would add, and why it isn't worth it.** A star would be a fact table of ~106,000 Earth approaches
   with a `dim_asteroid` (label, orbit class, orbit) and a `dim_date`. Our questions slice the asteroid by its own
   attributes, so the asteroid is the unit of analysis, not the approach: Q1–Q3 and Q5 would have to collapse the
   fact table back to one row per asteroid on every query, which is exactly what `serving_asteroid` stores once.
   `dim_date` would carry weekdays, holidays and seasons that mean nothing for orbital events (M4 §5); the only time
   attribute we use is the decade, which is integer arithmetic on the year. The single attribute Q4 slices by, the
   label, is already a column of `serving_earth_decade`.
3. **When we would build one.**
   - **A question at approach grain sliced by several asteroid attributes and finer time**, e.g. "approaches per
     year by orbit class, label and listing limit": a fact table of approaches with `dim_asteroid` would serve it
     without one wide table per combination.
   - **Type 2 history.** If section 3 finds that labels or orbit classes change between NASA retrievals and we
     keep versions, approaches must join the asteroid version valid at their time; that needs a `dim_asteroid` with
     validity intervals.
   - **Another source** with its own entities (e.g. NASA's Sentry impact-risk table): two fact tables sharing a
     conformed `dim_asteroid`.
   - **Size** is not the reason today: the build takes 0.2 s for 106,099 Earth approaches (section 4 measures it).

---

## 3. History

> **Kişi 2.** One line per descriptive attribute of `serving_asteroid` (name, designation, hazardous, H, MOID,
> orbit class, eccentricity, inclination, semi-major axis, …): type 1 or type 2, and why. Evidence of change from the
> raw snapshots (query + result). Changes of identity: the 3 duplicate NASA ids (provisional → numbered, M3 I-08) are
> one entity, resolved under the numbered id (`asteroid_identity.csv`). The build is type 1 today: it reads the
> cleaned layer, where the newest `retrieved_at` wins (M5 guarded upsert).

## 4. Physical design

> **Kişi 2.** Sizes, row counts and growth; the 100× date; `EXPLAIN QUERY PLAN` and time for Q1–Q5 against the
> serving tables (the SQL is in `sql/queries/serving_q*.sql`, the same text `measure.py` should run); indexes
> (none beyond the primary keys today: measure and say when we would add one); the storage paragraph; views or
> tables (both serving objects are tables: rebuilt and validated by the pipeline before anyone reads them);
> `measure.py` output.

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

## 6. What this design doesn't handle

> **Everyone.**

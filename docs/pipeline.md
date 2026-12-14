# Pipeline — M5

One command runs the whole pipeline, cron runs that command on a schedule, and a separate monitor checks
from outside that it keeps running and that the data stays complete and fresh.

| Section | Owner |
|---|---|
| 1. Graph | Elif |
| 2. Design decisions | Rana (start point, overlap, lateness, source memory) · Burak (load, version rule, cleaning, backfill) |
| 3. Operations | Elif |
| 4. Evidence | Elif (schedule, run log, missed runs, monitor) · Rana and Burak (their drills) |
| 5. What can still go wrong | everyone |

---

## 1. Graph

```mermaid
flowchart LR
    cron["cron · daily 08:00<br/>ops/run_pipeline.sh"] --> runner
    cron2["cron · daily 09:00<br/>ops/monitor.sh"] --> monitor

    subgraph runner["src/run_pipeline.py --run-time T (lock: data/pipeline.lock)"]
        direction LR
        ingest["ingest.py<br/>timeout 3600 s"] --> load["load.py<br/>timeout 600 s"] --> clean["clean.py<br/>timeout 600 s"] --> validate["validate.py<br/>timeout 300 s"]
    end

    api[("NASA NeoWs API")] --> ingest
    ingest --> raw[("data/raw/*.json<br/>browse · feed · lookup")]
    raw --> load
    load --> m2[("asteroids.db<br/>asteroids · orbits · approaches · quarantine")]
    m2 --> clean
    clean --> m3[("asteroids.db<br/>asteroid_clean · orbit_clean · approach_clean")]
    m3 --> validate

    runner -- "one row per step" --> log[("data/pipeline_log.db<br/>pipeline_run")]

    log -.read-only.-> monitor["src/monitor.py<br/>PASS / ALARM"]
    raw -.file names.-> monitor
    m2 -.read-only.-> monitor
```

* **Every step is its own process.** The runner starts each one with `subprocess.run([sys.executable, step,
  "--run-time", T], timeout=…)`, so a step that crashes or hangs cannot take the runner down with it.
* **One clock.** The runner fixes the run time `T` once (default: now, rounded to the minute) and passes
  the same value to every step. Steps are to read it with `db.run_time_from_args()` and base every "since",
  "last N days" or "today" decision on it (all four do since 2026-11-29). `datetime.now()` is only for log timestamps.
* **The steps are strictly ordered.** If a step exits with a non-zero code, the runner stops there and none
  of the later steps run.
* **The monitor is not part of the run.** It has its own cron line 60 minutes after each run starts and only
  reads the log, the database and the raw file names. So a pipeline whose schedule broke, or which
  never started, is still reported (a dead man's switch).

## 2. Design decisions

### Where ingest starts, overlap and lateness, source memory — *Rana*

**Starting point and source memory.** The Feed ingestion uses the date ranges recorded in the existing raw Feed filenames as its source memory. It merges the previously retrieved ranges and identifies missing intervals instead of relying solely on the last successful run. This allows the ingestion process to recover gaps in the stored coverage.

**Overlap.** A 2-day overlap is applied to the most recent Feed coverage to re-fetch recent dates and reduce the risk of missing updates. This is a conservative operational choice; the available retrieval observations do not establish that 2 days is a measured or guaranteed update-latency window.

**Catch-up and request limits.** The ingestion process limits its catch-up search to 30 days per run. Missing intervals within that window are identified and retrieved in chunks of up to 7 days, respecting the NASA NeoWs Feed endpoint's date-range limitation. Gaps older than the catch-up window are reported rather than automatically recovered in the same run.

**Historical retrieval evidence.** On November 28, 2026, the ingestion process retrieved and saved Feed files covering October 30 through November 28, 2026, in five date-range chunks. The saved files contained records for the requested ranges. This demonstrates successful retrieval of historical Feed data within the tested period, but it does not establish complete historical availability for all dates.

**Observed retrieval timing.** Raw Feed files retrieved on October 17 and November 28 provide retrieval timestamps and the date ranges covered by the responses. These observations demonstrate retrieval and storage at those times, but they are not sufficient to measure NASA's data-update latency directly. Therefore, the 2-day overlap is documented as a design decision rather than an empirically established latency guarantee.

**Event-to-retrieval time comparison.** To quantify the relationship between
the event time described by Feed records and the retrieval time, we compared
`close_approach_date_full` with the UTC retrieval timestamp encoded in each
raw filename.

| Feed snapshot | Records measured | Minimum difference | Median difference | Maximum difference |
|---|---:|---:|---:|---:|
| 2026-11-28 | 13 | -9.80 h | 17.07 h | 30.94 h |
| 2026-11-30 | 22 | -17.48 h | 12.00 h | 50.80 h |

Negative differences indicate that the file was retrieved before the
predicted close-approach event. These measurements describe event-to-retrieval
time, not NASA publication latency, because the Feed response does not
provide a record publication timestamp. Therefore, they cannot establish a
guaranteed update-latency window or prove that a 2-day overlap is sufficient.
The overlap remains a conservative operational choice.

### Load strategy, version rule, cleaning and backfill — *Burak*

| Decision | Our choice | Why |
|---|---|---|
| Loading | **full reload**: every run reads every file in `data/raw/` and upserts it | simple and correct: no manifest that can drift from the data, and a file that lands late (or twice) is picked up by the next run |
| Version rule | `retrieved_at` from the file name; the newest version of a record wins | NeoWs has no version stamp or last-modified time per record; the file name's UTC timestamp is the only "when" we have |
| Guarded upsert | `ON CONFLICT … DO UPDATE … WHERE excluded.retrieved_at > <table>.retrieved_at` in `asteroids`, `orbits`, `approaches` | an older file re-read after a newer one cannot undo the newer value (drill below); `>` and not `>=`, so re-loading the same file changes nothing |
| Cleaning | **full rebuild** of the cleaned layer in one transaction on every run | every flag (robust z per orbit class / body, identity, coverage) is computed on the whole history, so batch boundaries cannot change it. Old flags *can* change as history grows (a new extreme moves a median); that is intended |
| The clock | `--run-time` (default now), read by every step with `db.run_time_from_args()` | the only time-based decision after ingest is `timing_flag` (`past` / `predicted`): an approach is `past` if its date is on or before the run time's date. It used to be the newest `retrieved_at` in the data; now it is the run time, so the same `--run-time` gives the same flags |

**Full reload cost.** Measured on 2026-11-29 with 360 raw files (75 MB): `load.py` 2.8–3.0 s, `clean.py` about 2 s.
Load time grows with the number of files (about 8 ms per file). Each daily run adds about 351 files
(250 browse pages are fetched again every day), so load gets about 3 s slower per day: about a minute after
three weeks, and it would reach its 600 s timeout after roughly 200 days. **When it stops being acceptable:**
at about a minute per run (three to four weeks). The fix then is a manifest table of loaded files, written in
the same transaction as the rows, or pruning browse files that a newer copy of the same page supersedes.

**Reproducible.** Two fresh builds (`run_pipeline.py --skip-ingest --run-time 2026-11-29T05:30Z`, each in
its own copy of the repository with the same raw files) gave identical tables, compared row by row:

```text
same  approach_clean           rows 150936 / 150936   sha256 1d819e59ede965d1 / 1d819e59ede965d1
same  approaches               rows 150936 / 150936   sha256 c562272392d913cd / c562272392d913cd
same  asteroid_clean           rows 5033 / 5033   sha256 5e637bbfd1ac7599 / 5e637bbfd1ac7599
same  asteroid_identity_map    rows 3 / 3   sha256 e4fa177c0e817ab1 / e4fa177c0e817ab1
same  asteroids                rows 5033 / 5033   sha256 04e49918f41c0a4c / 04e49918f41c0a4c
same  body_alias_map           rows 6 / 6   sha256 cf0634c338edbf0c / cf0634c338edbf0c
same  orbit_clean              rows 5000 / 5000   sha256 511113f6a4653e4f / 511113f6a4653e4f
same  orbits                   rows 5000 / 5000   sha256 00c24f8e7c58421e / 00c24f8e7c58421e
same  quarantine               rows 0 / 0   sha256 e3b0c44298fc1c14 / e3b0c44298fc1c14
ALL TABLES IDENTICAL
```

**Backfill.** Load and clean are full rebuilds, so a backfill is one command:
`python src/run_pipeline.py --skip-ingest --run-time <T>`. After a change to how `load.py` *transforms* a
value, delete `data/asteroids.db` first: the guard keeps rows whose `retrieved_at` has not changed, so a
re-run on an existing database would not apply the new transformation (a deliberate consequence of `>`).
Rebuilding from scratch with the same raw files and the same `--run-time` gives identical tables (above).

**Step summaries** (the runner writes them to `pipeline_run.detail`):

| Step | Last line |
|---|---|
| `load.py` | `SUMMARY rows_added=… rows_updated=… asteroids=+… orbits=+… approaches=+… quarantined=+… files=… seconds=…` |
| `clean.py` | `SUMMARY asteroid_clean=… orbit_clean=… approach_clean=… flagged_values=… predicted=… unmatched_mappings=… ok=1` (or `error=… ok=0`) |
| `validate.py` | `SUMMARY pass=… warn=… stop=… info=… status=…` |

**`validate.py` in M5** (thresholds are constants at the top of the file):

| Check | Level | Threshold and reason |
|---|---|---|
| Row counts, impossible values, foreign keys | STOP | unchanged from M3 (`--self-test` still makes each one fail) |
| Missingness | WARN above **2%** NULL in any cleaned column, not counting NULLs the source explains | feed-only asteroids (no orbit row) never carry a `designation` (M3 I-01). They are reported as INFO and not counted: their share grows with every feed (0.66% on 2026-10-17, 3.31% on 2026-12-06), so counting them made a WARN on every run. Without them every cleaned column is 0% NULL, so 2% fires only when a value we should have is lost (e.g. a loader bug like M3's) |
| Freshness from the run time | WARN if the newest `retrieved_at` is more than **36 h** before `--run-time` | one daily interval + 12 h slack, the same limit as `monitor.py`; it used to report the newest approach date, which is in 2200 and could never be stale |
| Volume | WARN if `load.py` added **0** rows, or **10×** the median of the last **14** scheduled runs | read from `rows_added=` in the run log. Manual runs, and the first runs with fewer than 3 scheduled runs before them, are reported as INFO, not judged |
| Mapping completeness | WARN | an orbiting body with no row in `data/mappings/orbiting_body.csv` |
| Coverage | INFO | see below |

**No permanent WARNs.** In M3 two checks always returned WARN: *Missingness* (it reported counts with no
threshold) and *Coverage and freshness* (it printed counts and the newest approach date). Both fired on
every run, so nobody would read them. Missingness now has a threshold (above). Coverage (asteroids with no
approach, past vs predicted approaches) is a fact about NASA's data (M3 I-02 to I-04), not a fault, so it is
**deliberately downgraded to INFO**: still printed on every run, never a WARN. Freshness became the
run-time check above.

**I-14 done.** `orbit_clean` now carries `orbit_class_type` from `orbits` (M4 found it is the main
confounder, F-10). `clean.py` adds the column to a database built by an older version with
`ALTER TABLE … ADD COLUMN`, because `CREATE TABLE IF NOT EXISTS` would not.


### Schedule — *Elif*

The pipeline runs **once a day at 08:00 local time** (Europe/Istanbul, 05:00Z), and the monitor runs
60 minutes later at 09:00, because a normal run takes about 25 minutes (section 4). NeoWs data changes about once a day, so one run a day picks up every change.
One run is about 350 requests, well under the 1,000 requests per hour that one API key allows. The run
is at 08:00, a time the laptop can be kept on. The laptop has to be
awake from 08:00 to 09:00. A day it is not awake at 08:00 is a missed run: the monitor reports it, and the next run catches up
on the data (section 2).

## 3. Operations

### Running

| What | Command |
|---|---|
| Full run, run time = now | `python src/run_pipeline.py` |
| Rebuild from the raw files already on disk, no network | `python src/run_pipeline.py --skip-ingest` |
| Run with a given run time (backfill, reproducing a run) | `python src/run_pipeline.py --run-time 2026-11-20T08:10Z` |
| Check the pipeline from outside | `python src/monitor.py` · `python src/monitor.py --now 2026-11-30T09:00Z` |
| Install the schedule | `crontab ops/crontab.txt` (this **replaces** the user's crontab) · check with `crontab -l` |

`--run-time` takes ISO 8601 with a time zone (`Z` or `+03:00`). A time without a zone is rejected rather
than guessed. Cron calls the scripts in `ops/`. They `cd` into the repository, call `.venv/bin/python`
by its full path and append all output to a file, because cron shows output nowhere and starts with a
short `PATH` in the home folder.

**Backfill.** `python src/run_pipeline.py --skip-ingest --run-time <T>` rebuilds from every raw file on
disk. Load and clean are full rebuilds, and every step reads `--run-time`, so the same raw files and the same `T`
give identical tables (section 2). A full run (with ingest) fetches the feed days missing from the last 30 days up to
`T`, in requests of at most 7 days (section 2).

### Exit codes

Every step uses the same codes, and the runner always exits with the code of the step that failed.

| Code | Meaning |
|---:|---|
| 0 | all steps succeeded |
| 1 | a step failed (its own error) |
| 2 | bad command-line arguments |
| 75 | not started: another run holds `data/pipeline.lock` (EX_TEMPFAIL) |
| 124 | a step ran past its timeout and was stopped (as GNU `timeout`) |
| 130 | interrupted (Ctrl+C or SIGTERM) |
| 128+N | a step was killed by signal N |

`monitor.py` exits 0 when all checks pass and 1 when at least one raises an ALARM.

**Lock.** The lock file is created with `os.O_CREAT | os.O_EXCL`, so only one process can create it.
It holds the owner's PID, and the runner deletes it when it finishes, including after a failure,
timeout or SIGTERM. A lock left by a run that was killed outright (power cut, `kill -9`) is detected
because its PID no longer exists. It is then removed once with a message and the run goes ahead, so one
crash cannot block every later run.

### Where the logs are

| File | What is in it |
|---|---|
| `data/pipeline_log.db`, table `pipeline_run` | one row per step that ran: `run_id`, `run_time`, `step`, `started_at`, `finished_at`, `exit_code`, `trigger` (`schedule`/`manual`), `detail` (the step's `SUMMARY …` line, or its last line of output) |
| `logs/pipeline.log` | full output of every scheduled run |
| `logs/monitor.log` | output of every scheduled monitor check |

A step that did not run (because an earlier one failed, or the run never started) has no row. Each
row is written in its own short transaction as soon as the step ends, so a crash later in the run cannot
lose it.

```sql
-- last 10 runs, one line each: did it succeed, and where did it stop?
SELECT run_id, run_time, trigger, COUNT(*) AS steps, MAX(exit_code) AS worst_code,
       (SELECT step FROM pipeline_run p2 WHERE p2.run_id = p.run_id AND p2.exit_code <> 0) AS failed_step
FROM pipeline_run p GROUP BY run_id ORDER BY MIN(started_at) DESC LIMIT 10;
```

### Monitor thresholds

| Check | ALARM when | Threshold and reason |
|---|---|---|
| Last success | a scheduled run failed and no full run has succeeded since, or no full run (from ingest to validate, every step exit 0; M6 added build_serving) within the limit | at once for a failure; 48 h = 2 × the daily interval: two runs missed or failed in a row |
| Gaps | two consecutive scheduled runs in the last 7 days are more than the limit apart | 36 h = the 24 h interval + 12 h slack for a late start or a slow ingest, so one missed run (a 48 h gap) raises it |
| Completeness | a day in the last 7 has no feed file covering it that is loaded in the database (retrieved no later than the newest `retrieved_at`) | 7 days, because one NeoWs feed request covers at most 7 days |
| Freshness | the newest `retrieved_at` in `asteroids`, `orbits` or `approaches` is older than the limit | 36 h = one interval + 12 h slack |

The thresholds are constants at the top of `src/monitor.py`, each with its reason as a comment.

## 4. Evidence

### Runner drills — *Elif*, 2026-11-28

For these drills the real runner (`run_pipeline.main`) was run with its `STEPS` list replaced, from a
wrapper outside the repository. The replacement was a step that only calls `time.sleep`, followed by
`validate.py`. `src/` was not changed. The rows are in `pipeline_log.db` with `trigger = 'manual'`.

| Drill | How | Expected | Result |
|---|---|---|---|
| Hung step | sleep step sleeps 30 s with a 3 s timeout | runner exits 124, `validate.py` does not run | exit **124**; row `exit_code 124`, `detail "timeout after 3.0 s; …"`; no row for `validate.py` ✅ |
| Two runs at once | first run sleeps 8 s; `run_pipeline.py --skip-ingest` started 2 s later | second exits 75 and runs no step | second exit **75**, `PIPELINE NOT STARTED: another run is in progress`, no rows; first run finished `PIPELINE OK`; lock removed ✅ |
| Stale lock | `data/pipeline.lock` written with PID 99999 (no such process), then a run | lock is removed with a message, run goes ahead | `removing stale lock of process 99999…`, `PIPELINE OK` |

```text
run_id   | run_time          | step                  | exit_code | detail
20c2ecea | 2026-11-28T10:30Z | <drill>/hang_step.py  | 124       | timeout after 3.0 s; last output: drill step: sleeping …
0f0713f4 | 2026-11-28T10:31Z | <drill>/hang_step.py  | 0         | SUMMARY drill=finished
0f0713f4 | 2026-11-28T10:31Z | src/validate.py       | 0         | STATUS: PASS WITH WARNINGS
```

### Schedule and run log summary — *Elif*

The schedule was installed on 2026-11-28 (the first version pointed to an old path and never ran; it was fixed
the same day). It was then changed from twice a day to once a day at 08:30, so the first scheduled run is
2026-11-29 08:30. From 2026-11-30 the run is at 08:00.

**Summary, 2026-11-29 to 2026-12-07 (9 days).** 4 scheduled runs started: 3 finished all four steps, 1 failed
at ingest (a real network failure, 2026-11-30). Two manual full runs recovered after a failure or an outage
(`9ffb3f73` on 11-30, `edada292` on 12-07). 2 days had no run on purpose (the missed-runs drill, 12-01 and
12-02). 3 days had no run by accident (12-05 to 12-07: the laptop was asleep at 08:00 and then shut down). Every
gap was filled by ingest's catch-up on the next run, so on the submission day all of the last 7 days are in the
database. Normal scheduled runs took 17 to 25 minutes, almost all of it ingest; load, clean and validate
together take under 40 s. Validate never stopped a run; its only WARN was `designation` missingness.

First scheduled run, `30771b05`, run time 2026-11-29T05:30Z: all four steps exit 0, 351 requests saved
(250 browse, 1 feed, 100 lookup), 0 failed requests, 40 approaches in the feed.

| Step | Started (UTC) | Duration | Exit |
|---|---|---:|---:|
| ingest | 05:30:01 | 24 min 8 s | 0 |
| load | 05:54:09 | 12 s | 0 |
| clean | 05:54:21 | 5 s | 0 |
| validate | 05:54:26 | under 1 s | 0 |

**Finding.** The monitor's 08:50 run started while ingest was still running, so it raised 4/4 ALARM
although the pipeline was healthy. At 05:54Z, after the run, it was 4/4 PASS. A 20-minute offset is
shorter than a normal run, so the monitor was moved to 09:30 the same day.

**Second scheduled run, a real failure.** `286faa19`, run time 2026-11-30T05:00Z, the first live run of the
self-healing ingest. Nothing was injected: the connection to NASA was reset during the lookups, the
retries (2, 4 and 8 s) did not outlast it, and ingest exited 1. The runner stopped there, logged one row,
and did not run load, clean or validate, so the database kept the previous day's data.

```text
run_id   | run_time          | step          | started  | finished | exit_code | detail
286faa19 | 2026-11-30T05:00Z | src/ingest.py | 05:00:00 | 05:22:13 | 1         | SUMMARY files_written=255 records=143
PIPELINE FAILED at src/ingest.py with exit code 1 · run 286faa19 · run time 2026-11-30T05:00Z
```

* The feed catch-up itself worked: 2026-11-01 to 11-22 were filled in and 11-28 to 11-30 fetched, in 5
  requests of at most 7 days. These files are on disk and not in the database until the next load.
* 293 files were written (250 browse, 5 feed, 38 lookup), but `SUMMARY` says 255: lookups are only counted
  when all of them succeed. Fixed by Rana on 2026-12-04 (`b36b7ab`): after a failure, `SUMMARY` now counts
  every file written in the run.
* The first automatic monitor run at the new time (06:00Z) printed 4/4 PASS. That is within its limits, but
  no check reported a single failed run, and Completeness passed on feed files that were not loaded. Both
  were fixed in `monitor.py` the same day. On the same state (2026-11-30T08:31Z) the fixed monitor printed:

```text
[ALARM] Last success: scheduled run 286faa19 (2026-11-30T05:00Z) failed at src/ingest.py with exit code 1 and no full run has succeeded since; …
[ALARM] Completeness: 1 of the last 7 days have no feed retrieval in the database: 2026-11-30 (landed, not loaded)
MONITOR ALARM: 2 of 4 checks raised an ALARM
```

**Recovery.** A manual full run, `9ffb3f73` (run time 2026-11-30T08:31Z), finished with all four steps at exit 0:
351 files, `rows_added=228` (106 asteroids, 122 approaches), and the feed files of the failed run loaded
with it. The monitor was 4/4 PASS at 08:57Z. `validate.py` reported one WARN: `asteroid_clean.designation` is
3.31% NULL, above the 2% limit, because the feed catch-up added asteroids that have no designation.

**Every day of the period**, from `pipeline_run` and `logs/monitor.log`.

| Day | Run | Steps | Result | ingest | load `rows_added` | Monitor after the run |
|---|---|---:|---|---:|---:|---|
| 2026-11-29 | `30771b05` | 4 | OK | 24 min 8 s | — (before the SUMMARY line) | 06:39Z: 0/4 ALARM |
| 2026-11-30 | `286faa19` | 1 | FAILED at ingest, exit 1 | 22 min 13 s | — | 06:00Z: 0/4 ALARM (old monitor; see above) |
| 2026-12-01 | none | — | drill: cron line off | — | — | 06:00Z: 1/4 ALARM (Completeness) |
| 2026-12-02 | none | — | drill: cron line off | — | — | 06:00Z: 2/4 ALARM (Completeness, Freshness) |
| 2026-12-03 | `fcfa5fbd` | 4 | OK, catch-up of 12-01 to 12-03 | 16 min 34 s | 314 | 06:00Z: 1/4 ALARM (Gaps, 72 h) |
| 2026-12-04 | `9d867f24` | 4 | OK | 16 min 49 s | 52 | 06:00Z: 1/4 ALARM (Gaps, 72 h) |
| 2026-12-05 | none | — | missed: laptop asleep at 08:00 (woke at 08:17) | — | — | none (laptop asleep, then shut down at 12:31) |
| 2026-12-06 | none | — | missed: laptop off | — | — | none |
| 2026-12-07 | none | — | missed: laptop off until 16:19 | — | — | none |
| 2026-12-07 | `edada292` (manual) | 4 | OK, catch-up of 12-03 to 12-07 | 35 min 31 s | 172 | 14:11Z: 0/4 ALARM (see below) |

**The real outage, 2026-12-05 to 12-07.** Nothing was injected. `pmset -g log` shows the laptop asleep at 08:00 on
12-05 (it woke at 08:17, after the run time; cron does not run a missed job later), shut down at 12:31, and
started again on 12-07 at 16:19. The monitor runs on the same laptop, so it was silent for the whole outage:
no ALARM was written anywhere until someone looked. It was found by reading `pipeline_run` on 12-07 (no row
since 12-04T05:17Z). A manual full run, `edada292` (trigger `manual`, run time 2026-12-07T13:36Z), fetched
the feed for 12-03 to 12-07 in one request (`feed_20261207T133605655423Z_2026-12-03_to_2026-12-07.json`,
32 records) and loaded `rows_added=172` (asteroids +12, approaches +160). Ingest took 35 min, twice the usual,
with no failed request; the NASA responses were slower.

The monitor run as of the 09:00 slot that day (`--now 2026-12-07T06:00Z`) shows what it would have reported
had the laptop been on; only Last success can be replayed this way, because the other checks read the
database, which now holds the caught-up data:

```text
MONITOR at 2026-12-07T06:00Z
[ALARM] Last success: last full successful run 2026-12-04T05:00Z (73.0 h before 2026-12-07T06:00Z; limit 48 h)
```

On 2026-12-04 the feed request was 12-02 to 12-04: the newest coverage ended on 12-03, minus the 2-day
overlap. Validate's Volume check said `only 1 earlier scheduled runs, not judged`; it judges from 3. Its WARN
is still `asteroid_clean.designation`, now 3.72% (3.31% on 11-30): every run adds a few feed-only asteroids,
which have no designation, so this ratio keeps rising.

### Missed runs — *Elif*

The pipeline's cron line was off on 2026-12-01 and 2026-12-02 and came back on 2026-12-03 at 08:00; the
monitor's line stayed on. The installed crontab was changed for the drill, not `ops/crontab.txt`.

**Before**, 2026-11-30T08:58Z, after the last full run (`9ffb3f73`): 4/4 PASS, every one of the last 7 days
covered by a loaded feed retrieval.

**Day 1**, 2026-12-01, the monitor's own 09:00 run (no row in `pipeline_run` since 2026-11-30T08:56:58Z):

```text
MONITOR at 2026-12-01T06:00Z
[PASS] Last success: last full successful run 2026-11-30T08:31Z (21.5 h before 2026-12-01T06:00Z; limit 48 h)
[PASS] Gaps: 2 scheduled runs in the last 7 days, none more than 36 h apart
[ALARM] Completeness: 1 of the last 7 days have no feed retrieval in the database: 2026-12-01
[PASS] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-01T06:00Z: asteroids 2026-11-30T08:56:49.746259Z (21.1 h); …
MONITOR ALARM: 1 of 4 checks raised an ALARM
```

The missed run was reported one hour after it was due, by the monitor alone. Completeness raises it first; the
other checks are still inside their limits.

**Day 2**, 2026-12-02, the monitor's own 09:00 run (still no row in `pipeline_run` since 2026-11-30T08:56:58Z):

```text
MONITOR at 2026-12-02T06:00Z
[PASS] Last success: last full successful run 2026-11-30T08:31Z (45.5 h before 2026-12-02T06:00Z; limit 48 h)
[PASS] Gaps: 2 scheduled runs in the last 7 days, none more than 36 h apart
[ALARM] Completeness: 2 of the last 7 days have no feed retrieval in the database: 2026-12-01, 2026-12-02
[ALARM] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-02T06:00Z: asteroids 2026-11-30T08:56:49.746259Z (45.1 h); …
MONITOR ALARM: 2 of 4 checks raised an ALARM
```

The same day, the monitor run by hand at 11:36 local, just after the 48 h limit:

```text
MONITOR at 2026-12-02T08:36Z
[ALARM] Last success: last full successful run 2026-11-30T08:31Z (48.1 h before 2026-12-02T08:36Z; limit 48 h)
[PASS] Gaps: 2 scheduled runs in the last 7 days, none more than 36 h apart
[ALARM] Completeness: 2 of the last 7 days have no feed retrieval in the database: 2026-12-01, 2026-12-02
[ALARM] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-02T08:36Z: asteroids 2026-11-30T08:56:49.746259Z (47.7 h); …
MONITOR ALARM: 3 of 4 checks raised an ALARM
exit 1
```

The checks fire in order of their limits: Completeness after one missed day, Freshness after 36 h, Last
success after 48 h. Gaps stays PASS because it measures gaps between runs that happened; an open gap with no
later run is not seen until the next run lands (see Risks).

**Day 3, before the run**, 2026-12-03 at 07:53 local, monitor run by hand:

```text
MONITOR at 2026-12-03T04:53Z
[ALARM] Last success: last full successful run 2026-11-30T08:31Z (68.4 h before 2026-12-03T04:53Z; limit 48 h)
[PASS] Gaps: 2 scheduled runs in the last 7 days, none more than 36 h apart
[ALARM] Completeness: 3 of the last 7 days have no feed retrieval in the database: 2026-12-01, 2026-12-02, 2026-12-03
[ALARM] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-03T04:53Z: asteroids 2026-11-30T08:56:49.746259Z (67.9 h); …
MONITOR ALARM: 3 of 4 checks raised an ALARM
```

**Recovery**, 2026-12-03, the cron line came back on its own at 08:00 and ran `fcfa5fbd` (trigger `schedule`).
Nothing was run by hand. Ingest saw that the newest feed coverage ended on 2026-11-30 and fetched the missed
days in one request, with the 2-day overlap: `feed_20261203T050003851325Z_2026-11-29_to_2026-12-03.json`.

| Step | Started | Finished | Exit | SUMMARY |
|---|---|---|---|---|
| ingest | 05:00:01Z | 05:16:35Z | 0 | files_written=351 records=30 |
| load | 05:16:35Z | 05:16:58Z | 0 | rows_added=314 (asteroids +11, approaches +303), quarantined=+0 |
| clean | 05:16:58Z | 05:17:04Z | 0 | asteroid_clean=5182 orbit_clean=5000 approach_clean=152145 |
| validate | 05:17:04Z | 05:17:04Z | 0 | pass=5 warn=1 stop=0 status=PASS_WITH_WARNINGS |

The WARN is the known `designation` missingness (3.31%). Validate's Volume check reported `rows_added=314;
only 0 earlier scheduled runs, not judged`: the one earlier successful scheduled run (`30771b05`) predates
load's `rows_added=` SUMMARY, so there is no history to compare with yet.

**After**, the monitor's own 09:00 run:

```text
MONITOR at 2026-12-03T06:00Z
[PASS] Last success: last full successful run 2026-12-03T05:00Z (1.0 h before 2026-12-03T06:00Z; limit 48 h)
[ALARM] Gaps: 1 gap(s) over 36 h between scheduled runs in the last 7 days: 2026-11-30T05:00Z -> 2026-12-03T05:00Z (72.0 h)
[PASS] Completeness: each of the last 7 days is covered by a loaded feed retrieval
[PASS] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-03T06:00Z: asteroids 2026-12-03T05:16:34.524224Z (0.7 h); …
MONITOR ALARM: 1 of 4 checks raised an ALARM
```

Completeness before and after: 1, 2 and 3 December were missing before the run; all 7 days are covered after
it. The missed data came back with no manual step. Gaps now raises the 72 h hole, which became visible once a
run closed it; it stays in the 7-day window and clears after 2026-12-07T05:00Z. The normal crontab
(`ops/crontab.txt`) was installed again right after this check.

### Monitor: each check made to ALARM on purpose — *Elif*

| Check | How it was made to ALARM | Result |
|---|---|---|
| all four | 2026-11-28, before any full scheduled run: no full four-step run in the log, no scheduled run, raw data from 2026-10-17 | 4/4 ALARM, exit 1 (output below) |
| none (baseline) | 2026-11-29 05:54Z, right after the first scheduled run | 4/4 PASS, exit 0 |
| Freshness | `--now 2026-11-30T18:00Z`, 36.1 h after the newest `retrieved_at`. At 17:30Z (35.6 h) it still passed | ALARM, exit 1 |
| Last success | `--now 2026-12-01T06:00Z`, 48.5 h after the last successful run. At 05:30Z (48.0 h, exactly the limit) it still passed | ALARM, exit 1 |
| Gaps | Two scheduled runs were missed on 2026-12-01 and 2026-12-02. The next scheduled run on 2026-12-03 exposed a 72-hour gap. | ALARM, exit 1; verified in the 2026-12-03 monitor output |
| Completeness | `--now 2026-11-30T17:30Z`: the only ALARM, because 2026-11-30 had not been fetched yet (real missed days: the missed-runs drill) | ALARM, exit 1 |

```text
MONITOR at 2026-11-28T10:16Z
[ALARM] Last success: no run has ever completed all steps
[ALARM] Gaps: no scheduled run at all in the last 7 days
[ALARM] Completeness: 7 of the last 7 days have no feed retrieval: 2026-11-22, …, 2026-11-28
[ALARM] Freshness: newest retrieved_at per table, limit 26 h (old threshold) before 2026-11-28T10:16Z: asteroids 2026-10-17T13:32:21Z (1004.7 h); …
MONITOR ALARM: 4 of 4 checks raised an ALARM
```

The later `--now` values run the real monitor on the real log and database; nothing was edited, and the
checksums of both databases were the same before and after.

```text
MONITOR at 2026-12-01T06:00Z
[ALARM] Last success: last full successful run 2026-11-29T05:30Z (48.5 h before 2026-12-01T06:00Z; limit 48 h)
[PASS] Gaps: 1 scheduled runs in the last 7 days, none more than 36 h apart
[ALARM] Completeness: 2 of the last 7 days have no feed retrieval: 2026-11-30, 2026-12-01
[ALARM] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-01T06:00Z: asteroids 2026-11-29T05:54:08.002511Z (48.1 h); …
MONITOR ALARM: 3 of 4 checks raised an ALARM
```

### Monitor output on the submission day — *Elif*

2026-12-07, right after the catch-up run `edada292` (saved in `logs/monitor_submission_day.txt`):

```text
MONITOR at 2026-12-07T14:11Z
[PASS] Last success: last full successful run 2026-12-07T13:36Z (0.6 h before 2026-12-07T14:11Z; limit 48 h)
[PASS] Gaps: 2 scheduled runs in the last 7 days, none more than 36 h apart
[PASS] Completeness: each of the last 7 days is covered by a loaded feed retrieval
[PASS] Freshness: newest retrieved_at per table, limit 36 h before 2026-12-07T14:11Z: asteroids 2026-12-07T14:11:33.327800Z (-0.0 h); …
MONITOR OK: 0 of 4 checks raised an ALARM
```

4/4 PASS, but read it with the outage above in mind. Gaps counts only scheduled runs, and the two in the window
(12-03 and 12-04) are 24 h apart; the open gap since 12-04 is not seen until the next scheduled run closes it
(2026-12-08 08:00 will show 12-04 → 12-08, 96 h, as an ALARM). The data itself is complete and fresh.

### Rana's drill (wrong API key) · Burak's drills (step failure, old file reloaded)

#### Rana — Wrong API key drill

The ingestion step was first tested with a missing NASA API key. It reported the authentication configuration error and exited with code 1. A second test was performed through the pipeline runner using an invalid API key.

**Wrong API Key / Authorization Failure Drill (November 29, 2026)**

The pipeline was executed with an invalid NASA API key to test failure propagation.

- The ingestion step returned HTTP 403 (authorization failure).
- `src/ingest.py` exited with code 1.
- The runner detected the non-zero exit code and marked the pipeline as failed.
- The pipeline stopped at the ingestion step. Load, clean, and validate were not executed.
- No files were written during the test (`files_written=0`).

This confirms that an authorization failure is correctly detected and propagated by the runner, preventing downstream steps from executing.

#### Rana — Ingestion robustness fixes (December 2, 2026)

**Credential redaction and retry behavior**

The ingestion request handling was updated to prevent API credentials from appearing in connection and request error logs.

- Connection errors are logged using the exception type instead of the raw exception message.
- The maximum number of attempts was increased from 4 to 5.
- Exponential backoff delays were 2, 4, 8 and 16 seconds, resulting in 30 seconds of total waiting time.
- A simulated connection failure was used to verify the retry behavior.
- The test confirmed that the API key test value was not exposed in the output.
- After all retry attempts were exhausted, ingestion raised an explicit error instead of silently continuing.
- On December 7, 2026, a separate simulated error-message test verified that API key values in URL query parameters are replaced with `[REDACTED]`.

**Partial Lookup failure and SUMMARY count**

The ingestion summary was updated to count JSON files created during the current run, including files saved before a later step fails.

A simulated Lookup failure was tested after three Lookup files had been saved:

The following output was obtained from a controlled test using mocked ingestion functions:

```text
Feed files: 1
Browse files: 1
Lookup files before failure: 3

[ERROR] Ingestion failed: Simulated Lookup failure
SUMMARY files_written=5 records=10
TEST EXIT CODE: 1
```

**Result:** The summary correctly counted all five files created during the run, and the pipeline exited with a non-zero status after the simulated failure.

#### Burak — a step that fails, and an old file re-loaded (2026-11-29)

Both drills are in `ops/drills/load_clean_drills.py`. Each copies the repository (code, `data/raw`, `data/mappings`)
to a temporary folder and runs the real `src/run_pipeline.py --skip-ingest` there with fixed run times, so
the real database and run log are never touched. The log rows below are from the drill copy's `pipeline_run`.

**A step that fails.** A trigger injected into the database makes `clean.py` abort after writing 1,000
approaches, in the middle of its transaction. Expected: the runner stops at `clean.py` with its code,
`validate.py` does not run, the database is unchanged by that run.

```text
1. baseline run 2026-11-29T05:30Z: exit 0 | PIPELINE OK · 3 steps
2. injected: trigger drill_fail on approach_clean (aborts after 1,000 rows)
3. drill run 2026-11-30T05:30Z: runner exit 1 | PIPELINE FAILED at src/clean.py with exit code 1
  run log (drill copy), run time 2026-11-30T05:30Z
    src/load.py      exit 0   SUMMARY rows_added=0 rows_updated=0 asteroids=+0 orbits=+0 approaches=+0 ...
    src/clean.py     exit 1   SUMMARY error='IntegrityError: drill: injected failure in clean.py' ok=0
4. tables after the failed run vs before it: identical   (sha256 of all six tables equal)
RESULT: as expected
```

**An old file re-loaded.** A newer copy of a browse page lands (same records, retrieved one day later,
H of asteroid 2001620 revised from 15.27 to 15.77); then the original, older file is re-landed under a new
name (a backfill re-reading old data) and loaded again.

```text
1. run 2026-11-29T05:30Z: asteroid 2001620 H=15.27 retrieved_at=2026-10-17T13:26:39.877797Z
2. newer version landed as browse_20261018T133221Z_page0.json (one day after the newest raw file); run 2026-11-30T05:30Z: exit 0
   asteroid 2001620: H=15.77 retrieved_at=2026-10-18T12:00:00.000000Z   <- the newer value
   src/load.py exit 0  SUMMARY rows_added=0 rows_updated=717 ...   (the page's 20 asteroids, their orbits and approaches)
3. old file re-landed as browse_20261017T123742Z_page0_relanded.json (retrieved_at 2026-10-17T12:37:42Z);
   run 2026-12-01T05:30Z: exit 0
   asteroid 2001620: H=15.77 retrieved_at=2026-10-18T12:00:00.000000Z
   src/load.py exit 0  SUMMARY rows_added=0 rows_updated=0 ...
RESULT: as expected (the newer value 15.77 stays; the old value 15.27 does not come back)
```

**Found by these drills on Windows (Burak's PC): the runner crashed on a character.** The drill script reads the
runner's output through a pipe. On Windows a redirected stream uses the locale's encoding (cp1254), so a
step printed `·` in cp1254, the runner read it as UTF-8 (`�`), and then crashed writing it to its own cp1254
output: **exit 1, between running `clean.py` and logging it** — the step had no row in `pipeline_run`. The same
would happen to any run whose output goes to a file on Windows (Task Scheduler with `>> logs\pipeline.log`).
Fixed in `src/run_pipeline.py`: steps are started with `PYTHONIOENCODING=utf-8`, and the runner's own output
replaces a character it cannot encode instead of raising. Reproduced and re-tested on Linux with
`PYTHONIOENCODING=cp1254`: before the fix exit 1 with `UnicodeEncodeError`, after it `PIPELINE OK`.

## 5. What can still go wrong

* **A step's output in an unexpected encoding.** The runner now forces UTF-8 for its steps and never crashes on its
  own output (section 4, Burak's drills), but a step that writes binary or garbled text still ends up garbled in
  `detail`; only the exit code is trusted.
* **Full reload gets slower every day.** Every run re-reads all raw files, and ingest adds about 351 files a
  day. Load takes about 3 s today; it reaches a minute in three to four weeks and its 600 s timeout in about
  200 days. The runner would then exit 124 at `load.py` every day: loud, but nothing would load. See section 2.
* **A change in how `load.py` transforms a value does not reach rows already loaded**, because the guarded upsert
  only replaces a row when a *newer* file arrives. After such a change the database must be rebuilt from scratch
  (delete `data/asteroids.db`, then `--skip-ingest`). Nothing reminds us to do it.
* **The version rule trusts the file name.** A raw file renamed by hand, or a machine clock that was wrong when a
  file was saved, gives that file a wrong `retrieved_at`, and the wrong version may win.
* **A record NASA deletes is never deleted here.** Loading only inserts and updates. An asteroid or approach that
  disappears from the source stays in our tables, and no check looks for it.
* **Flags can change without new data being wrong.** The cleaned layer is rebuilt on the whole history, so a new
  extreme value moves a group's median and MAD, and an old value can change from `ok` to `unusual_*` or back.
* **Volume cannot judge the first runs.** With fewer than 3 earlier scheduled runs in the log, or for a manual run,
  `validate.py` only reports the row count (INFO); a drop in the first days would not raise a WARN.
* **The laptop is the server.** If it is asleep at 08:00, that day has no run, because cron does not
  catch up on runs it missed. Ingest's catch-up covers the data, and the monitor's Gaps
  check reports the missed runs, but only once the laptop is awake again, because the monitor runs on
  the same machine. This happened on 2026-12-05 to 12-07 (section 4): three days with no run and no ALARM.
  The fix is to run the monitor somewhere else (a free scheduled CI job reading a copy of the run log) or to
  run the pipeline on a machine that is always on.
* **The Gaps check cannot see a gap that is still open.** It compares runs that exist. Until the next run,
  a stopped pipeline is caught by Last success, Completeness and Freshness instead.
* **A run killed without a failing step raises no ALARM at once.** If the runner itself dies (power cut), the log has
  no non-zero exit code, and only the 36 to 48 h limits catch it.
* **Completeness infers loading from timestamps.** A file retrieved before the newest `retrieved_at` in the database
  is taken as loaded; the rows themselves are not matched to the file.
* **One lookup that keeps failing stops the whole run**, even when the feed was already saved (2026-11-30).
* **A gap older than 30 days is not filled.** Ingest looks back 30 days and only warns about older gaps
  (2026-10-18 to 2026-10-31 on 2026-11-30), so that WARN appears in every run.
* **The monitor can only raise an alarm in a log file.** `logs/monitor.log` has to be read; nothing
  sends a notification.
* **A move or rename of the repository silently stops cron**, because the crontab uses absolute paths.
  This happened on the first day. After a move, edit `ops/crontab.txt` and run `crontab ops/crontab.txt`
  again.
* **NASA API authentication failure.** If the API key is missing or invalid, ingestion cannot retrieve new data. The ingestion step reports the error and exits with a non-zero code. A failed ingestion prevents the later pipeline steps from proceeding when executed through the runner. This behavior was tested on November 29, 2026, using an invalid API key. The API returned HTTP 403, ingestion exited with code 1, and the runner stopped without executing load, clean or validate.
* **Incomplete historical recovery.** The ingestion process only attempts automatic catch-up within its configured 30-day window. Older missing date ranges are reported but may remain unrecovered.
* **Late changes outside the overlap.** If NASA modifies a previously retrieved record outside the 2-day overlap period, that change may not be detected by a regular run unless the affected date is fetched again.
* **Interrupted or unavailable API requests.** Rate limits, authentication failures, timeouts or server errors may prevent some Feed requests from completing. Retries help with temporary failures, but persistent errors or exhausted retries can leave date-range gaps to be recovered in a later run.
* **Monitor availability depends on the same machine.** If the laptop is unavailable, the scheduled monitor cannot run either. Therefore, it cannot report an alarm until the machine is available again.
* **The 2-day overlap is not a guarantee.** It is a conservative recovery measure, not a measured guarantee of NASA's update latency. Changes occurring outside the overlap may require a manual or broader re-fetch.

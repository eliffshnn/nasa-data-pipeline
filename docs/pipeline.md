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
    cron["cron · daily 08:30<br/>ops/run_pipeline.sh"] --> runner
    cron2["cron · daily 09:30<br/>ops/monitor.sh"] --> monitor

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
  "last N days" or "today" decision on it (as of 2026-11-29 only ingest does). `datetime.now()` is only for log timestamps.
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

### Load strategy, version rule, cleaning and backfill — *Burak*

_To be written._

### Schedule — *Elif*

The pipeline runs **once a day at 08:30 local time** (Europe/Istanbul, 05:30Z), and the monitor runs
60 minutes later at 09:30, because a normal run takes about 25 minutes (section 4). NeoWs data changes about once a day, so one run a day picks up every change.
One run is about 350 requests, well under the 1,000 requests per hour that one API key allows. The run
is at 08:30 rather than on the hour, to stay away from the top-of-the-hour load. The laptop has to be
awake from 08:30 to 09:30. A day it is not awake at 08:30 is a missed run: the monitor reports it, and the next run catches up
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
disk. It does not yet recreate the tables as they were at `T`, because load, clean and validate do not read
`--run-time` so far. A full run (with ingest) fetches the feed days missing from the last 30 days up to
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
| Last success | no run with all four steps at exit 0 within the limit | 48 h = 2 × the daily interval: two runs missed or failed in a row |
| Gaps | two consecutive scheduled runs in the last 7 days are more than the limit apart | 36 h = the 24 h interval + 12 h slack for a late start or a slow ingest, so one missed run (a 48 h gap) raises it |
| Completeness | a day in the last 7 has no feed file covering it | 7 days, because one NeoWs feed request covers at most 7 days |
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

_After 7 days of scheduled runs, this section will be completed. The schedule was installed on 2026-11-28 (the first
version pointed to an old path and never ran; it was fixed the same day). It was then changed from twice
a day to once a day at 08:30, so the first scheduled run is 2026-11-29 08:30._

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

### Missed runs — *Elif*

_After Rana's ingest change is merged: cron is turned off for two days, the monitor must raise an ALARM,
and the next run must fill in the missing days. Completeness query before and after._

### Monitor: each check made to ALARM on purpose — *Elif*

| Check | How it was made to ALARM | Result |
|---|---|---|
| all four | 2026-11-28, before any full scheduled run: no full four-step run in the log, no scheduled run, raw data from 2026-10-17 | 4/4 ALARM, exit 1 (output below) |
| none (baseline) | 2026-11-29 05:54Z, right after the first scheduled run | 4/4 PASS, exit 0 |
| Freshness | `--now 2026-11-30T18:00Z`, 36.1 h after the newest `retrieved_at`. At 17:30Z (35.6 h) it still passed | ALARM, exit 1 |
| Last success | `--now 2026-12-01T06:00Z`, 48.5 h after the last successful run. At 05:30Z (48.0 h, exactly the limit) it still passed | ALARM, exit 1 |
| Gaps | skip one scheduled run (cron line commented out for one slot). It compares runs that exist, so it can only raise the ALARM after the next run | _pending_ |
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

_To be added on the day of the m5 tag._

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

_Burak's drills (step failure, old file reloaded) to be written._

## 5. What can still go wrong

* **The laptop is the server.** If it is asleep at 08:30, that day has no run, because cron does not
  catch up on runs it missed. Ingest's catch-up covers the data, and the monitor's Gaps
  check reports the missed runs, but only once the laptop is awake again, because the monitor runs on
  the same machine.
* **The Gaps check cannot see a gap that is still open.** It compares runs that exist. Until the next run,
  a stopped pipeline is caught by Last success, Completeness and Freshness instead.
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

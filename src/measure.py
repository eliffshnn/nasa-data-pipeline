
from pathlib import Path
import sqlite3
import statistics
import time
import re
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "asteroids.db"
LOG_DB_PATH = ROOT / "data" / "pipeline_log.db"
QUERY_DIR = ROOT / "sql" / "queries"

REPEATS = 5
GROWTH_TABLE = "approach_clean"


def parse_utc_timestamp(value):
    """Convert an ISO timestamp from pipeline_log.db to UTC."""
    if not value:
        return None

    try:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def read_growth_observations():
    """
    Read successful clean.py summaries from pipeline_log.db.

    The approach_clean row count is extracted from the SUMMARY detail.
    The log database is opened read-only.
    """
    if not LOG_DB_PATH.exists():
        print(f"WARNING: Pipeline log not found: {LOG_DB_PATH}")
        return []

    uri = LOG_DB_PATH.resolve().as_uri() + "?mode=ro"
    log_con = sqlite3.connect(uri, uri=True)
    log_con.execute("PRAGMA query_only = ON")

    observations = []

    try:
        table_exists = log_con.execute("""
            SELECT COUNT(*)
            FROM sqlite_master
            WHERE type = 'table'
              AND name = 'pipeline_run'
        """).fetchone()[0]

        if not table_exists:
            print("WARNING: pipeline_run table not found.")
            return []

        rows = log_con.execute("""
            SELECT run_id, finished_at, detail
            FROM pipeline_run
            WHERE step = 'src/clean.py'
              AND exit_code = 0
            ORDER BY finished_at
        """).fetchall()

        for run_id, finished_at, detail in rows:
            if not detail:
                continue

            match = re.search(
                r"\bapproach_clean=(\d+)\b",
                detail
            )

            timestamp = parse_utc_timestamp(finished_at)

            if not match or timestamp is None:
                continue

            observations.append({
                "run_id": run_id,
                "timestamp": timestamp,
                "rows": int(match.group(1))
            })

    finally:
        log_con.close()

    observations.sort(key=lambda item: item["timestamp"])
    return observations


def report_growth(current_table_counts, database_size):
    """Calculate observed daily growth and the 100x row projection."""
    print("\n" + "=" * 72)
    print("DATA GROWTH AND 100x PROJECTION")
    print("=" * 72)

    if GROWTH_TABLE not in current_table_counts:
        print(f"WARNING: {GROWTH_TABLE} table not found.")
        return

    current_rows = current_table_counts[GROWTH_TABLE]

    largest_count = max(current_table_counts.values(), default=0)
    largest_tables = [
        name for name, count in current_table_counts.items()
        if count == largest_count
    ]

    print(f"Growth source table: {GROWTH_TABLE}")
    print(f"Current {GROWTH_TABLE} rows: {current_rows:,}")
    print(
        "Largest table(s): "
        + ", ".join(largest_tables)
        + f" ({largest_count:,} rows)"
    )

    if current_rows != largest_count:
        print(
            "WARNING: approach_clean is not currently the largest table. "
            "The growth rate below describes approach_clean."
        )

    observations = read_growth_observations()

    if len(observations) < 2:
        print(
            "Not enough successful clean.py observations "
            "to calculate daily growth."
        )
        return

    first = observations[0]
    latest = observations[-1]

    elapsed_seconds = (
        latest["timestamp"] - first["timestamp"]
    ).total_seconds()

    elapsed_days = elapsed_seconds / 86400

    print(f"\nSuccessful clean observations: {len(observations)}")
    print(
        f"First observation: "
        f"{first['timestamp'].isoformat()} | "
        f"{first['rows']:,} rows"
    )
    print(
        f"Latest observation: "
        f"{latest['timestamp'].isoformat()} | "
        f"{latest['rows']:,} rows"
    )

    print(f"Elapsed time: {elapsed_days:.2f} days")

    if elapsed_days <= 0:
        print("Cannot calculate growth: elapsed time is zero.")
        return

    net_growth = latest["rows"] - first["rows"]
    rows_per_day = net_growth / elapsed_days

    print(f"Net row increase: {net_growth:+,}")
    print(f"Average observed growth: {rows_per_day:.2f} rows/day")

    target_rows = current_rows * 100
    additional_rows = target_rows - current_rows

    print(f"\n100x target: {target_rows:,} rows")
    print(f"Additional rows required: {additional_rows:,}")

    if rows_per_day <= 0:
        print(
            "No positive net growth was observed. "
            "At this observed rate, the 100x target "
            "is not reached."
        )
    else:
        days_to_target = additional_rows / rows_per_day
        years_to_target = days_to_target / 365.2425

        print(f"Estimated time to 100x: {days_to_target:,.0f} days")
        print(f"Estimated time to 100x: {years_to_target:,.1f} years")

    estimated_size_gib = (
        database_size * 100 / (1024 ** 3)
    )

    print(
        "\n100x database file-size extrapolation: "
        f"{estimated_size_gib:.2f} GiB"
    )
    print(
        "NOTE: This is a linear extrapolation from observed "
        "growth, not a forecast or a 100x benchmark."
    )


def main():
    if not DB_PATH.exists():
        raise FileNotFoundError(DB_PATH)

    query_files = sorted(QUERY_DIR.glob("serving_q*.sql"))

    if len(query_files) != 5:
        raise RuntimeError(
            f"Expected 5 queries, found {len(query_files)}"
        )

    uri = DB_PATH.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only = ON")

    try:
        print("=" * 72)
        print("NASA DATA PIPELINE - PHYSICAL DESIGN MEASUREMENTS")
        print("=" * 72)

        database_size = DB_PATH.stat().st_size

        print(f"Database: {DB_PATH}")
        print(f"File size: {database_size:,} bytes")
        print(f"File size: {database_size / (1024**2):.3f} MiB")

        page_count = con.execute(
            "PRAGMA page_count"
        ).fetchone()[0]

        page_size = con.execute(
            "PRAGMA page_size"
        ).fetchone()[0]

        freelist = con.execute(
            "PRAGMA freelist_count"
        ).fetchone()[0]

        print(f"Page count: {page_count:,}")
        print(f"Page size: {page_size:,} bytes")
        print(f"Freelist pages: {freelist:,}")

        print("\n" + "=" * 72)
        print("ALL DATABASE TABLES AND ROW COUNTS")
        print("=" * 72)

        objects = con.execute("""
            SELECT type, name
            FROM sqlite_master
            WHERE type IN ('table', 'view')
              AND name NOT LIKE 'sqlite_%'
            ORDER BY type, name
        """).fetchall()

        table_counts = {}

        for obj_type, name in objects:
            count = con.execute(
                f'SELECT COUNT(*) FROM "{name}"'
            ).fetchone()[0]

            print(
                f"{obj_type.upper():5} | "
                f"{name:30} | "
                f"{count:>12,} rows"
            )

            if obj_type == "table":
                table_counts[name] = count

        # Growth is calculated from the separate pipeline log.
        report_growth(table_counts, database_size)

        print("\n" + "=" * 72)
        print("SERVING TABLE INDEXES")
        print("=" * 72)

        for table in (
            "serving_asteroid",
            "serving_earth_decade"
        ):
            print(f"\n{table}:")

            indexes = con.execute(
                f'PRAGMA index_list("{table}")'
            ).fetchall()

            if not indexes:
                print("  No indexes")

            for index in indexes:
                print(f"  {index}")

        print("\n" + "=" * 72)
        print("QUERY PLANS AND PERFORMANCE")
        print("=" * 72)

        for path in query_files:
            sql = path.read_text(
                encoding="utf-8-sig"
            ).strip()

            print(f"\n{'=' * 72}")
            print(f"QUERY: {path.name}")
            print("=" * 72)

            plan = con.execute(
                "EXPLAIN QUERY PLAN\n" + sql
            ).fetchall()

            print("\nEXPLAIN QUERY PLAN:")

            for row in plan:
                print(
                    f"  {row[0]} | {row[1]} | "
                    f"{row[2]} | {row[3]}"
                )

            # One warm-up run before measuring.
            rows = con.execute(sql).fetchall()
            result_count = len(rows)
            del rows

            timings = []

            for _ in range(REPEATS):
                start = time.perf_counter()

                rows = con.execute(sql).fetchall()

                elapsed = (
                    time.perf_counter() - start
                ) * 1000

                timings.append(elapsed)
                del rows

            print("\nPERFORMANCE:")
            print(f"  Result rows: {result_count:,}")
            print(f"  Measured runs: {REPEATS}")
            print(
                "  Five runs (ms): "
                + ", ".join(f"{t:.3f}" for t in timings)
            )
            print(
                f"  Median: "
                f"{statistics.median(timings):.3f} ms"
            )

        print("\n" + "=" * 72)
        print("MEASUREMENTS COMPLETED")
        print("Database connection: READ ONLY")
        print("Pipeline log connection: READ ONLY")
        print(f"Warm-up runs/query: 1")
        print(f"Measured runs/query: {REPEATS}")
        print("=" * 72)

    finally:
        con.close()


if __name__ == "__main__":
    main()

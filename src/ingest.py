import os
import sys
import time
import argparse
import re
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from db import run_time_from_args
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("NASA_API_KEY")

BASE_URL = "https://api.nasa.gov/neo/rest/v1"
RAW_DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "raw"

TARGET_ASTEROIDS = 5000
LOOKUP_LIMIT = int(os.getenv("LOOKUP_LIMIT", "100"))

MAX_RETRIES = 5
TIMEOUT = 20
OVERLAP_DAYS = 2
MAX_CATCHUP_DAYS = 30
MAX_FEED_DAYS = 7

RAW_DATA_DIR.mkdir(parents=True, exist_ok=True)


def utc_timestamp():
    """Timestamp used only for raw file naming."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def save_raw_response(content, prefix, identifier):
    """Save the original API response without overwriting existing files."""
    filename = f"{prefix}_{utc_timestamp()}_{identifier}.json"
    filepath = RAW_DATA_DIR / filename

    with filepath.open("xb") as file:
        file.write(content)

    return filepath


def fetch(url, params):
    """Retry transient HTTP and connection errors without logging credentials."""
    for attempt in range(MAX_RETRIES):
        try:
            response = requests.get(url, params=params, timeout=TIMEOUT)

            if response.status_code == 200:
                return response

            if response.status_code in (401, 403):
                raise RuntimeError(
                    f"NASA API authorization failed: HTTP {response.status_code}"
                )

            if response.status_code == 429 or 500 <= response.status_code < 600:
                if attempt == MAX_RETRIES - 1:
                    raise RuntimeError(
                        f"HTTP {response.status_code}; retry limit exceeded."
                    )

                retry_after = response.headers.get("Retry-After")

                try:
                    wait_seconds = float(retry_after)
                except (TypeError, ValueError):
                    wait_seconds = min(2 ** (attempt + 1), 60)

                print(
                    f"[WARN] HTTP {response.status_code}; "
                    f"retrying in {wait_seconds:g} seconds."
                )
                time.sleep(wait_seconds)
                continue

            raise RuntimeError(
                f"Request failed with HTTP {response.status_code}"
            )

        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as error:
            if attempt == MAX_RETRIES - 1:
                raise RuntimeError(
                    f"Request failed after retries ({type(error).__name__})."
                ) from None

            wait_seconds = min(2 ** (attempt + 1), 60)
            print(
                f"[WARN] Connection/timeout ({type(error).__name__}); "
                f"retrying in {wait_seconds:g} seconds."
            )
            time.sleep(wait_seconds)

        except requests.exceptions.RequestException as error:
            raise RuntimeError(
                f"Unexpected request error ({type(error).__name__})."
            ) from None

    raise RuntimeError("Request failed unexpectedly.")


def get_existing_feed_ranges():
    """Read all valid date ranges from saved Feed filenames."""
    ranges = []

    pattern = re.compile(
        r"feed_.*_(\d{4}-\d{2}-\d{2})_to_(\d{4}-\d{2}-\d{2})\.json$"
    )

    for filepath in RAW_DATA_DIR.glob("feed_*.json"):
        match = pattern.search(filepath.name)

        if not match:
            continue

        try:
            range_start = date.fromisoformat(match.group(1))
            range_end = date.fromisoformat(match.group(2))
        except ValueError:
            continue

        if range_start <= range_end:
            ranges.append((range_start, range_end))

    return sorted(ranges)


def merge_date_ranges(ranges):
    """Merge overlapping and consecutive date ranges."""
    if not ranges:
        return []

    sorted_ranges = sorted(ranges)
    merged = [sorted_ranges[0]]

    for current_start, current_end in sorted_ranges[1:]:
        previous_start, previous_end = merged[-1]

        if current_start <= previous_end + timedelta(days=1):
            merged[-1] = (
                previous_start,
                max(previous_end, current_end),
            )
        else:
            merged.append((current_start, current_end))

    return merged


def get_existing_feed_end():
    """Find the latest covered date in previously saved Feed files."""
    ranges = get_existing_feed_ranges()

    if not ranges:
        return None

    return max(end for _, end in ranges)


def find_missing_ranges(start_date, end_date, covered_ranges):
    """Find date ranges not covered by existing Feed files."""
    if start_date > end_date:
        return []

    merged = merge_date_ranges(covered_ranges)
    missing = []
    current = start_date

    for covered_start, covered_end in merged:
        if covered_end < current:
            continue

        if covered_start > end_date:
            break

        if covered_start > current:
            missing.append(
                (current, min(covered_start - timedelta(days=1), end_date))
            )

        current = max(current, covered_end + timedelta(days=1))

        if current > end_date:
            break

    if current <= end_date:
        missing.append((current, end_date))

    return missing


def generate_feed_ranges(start_date, end_date):
    """Generate inclusive date ranges no longer than seven days."""
    ranges = []
    current = start_date

    while current <= end_date:
        chunk_end = min(
            current + timedelta(days=MAX_FEED_DAYS - 1),
            end_date,
        )

        ranges.append((current, chunk_end))
        current = chunk_end + timedelta(days=1)

    return ranges


def fetch_feed(start_date, end_date):
    """Fetch and save a Feed date range."""
    response = fetch(
        f"{BASE_URL}/feed",
        {
            "api_key": API_KEY,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        },
    )

    data = response.json()

    if not isinstance(data, dict):
        raise RuntimeError("Unexpected Feed response format.")

    neo_objects = data.get("near_earth_objects")

    if not isinstance(neo_objects, dict):
        raise RuntimeError("Feed response missing near_earth_objects.")

    records = 0

    for items in neo_objects.values():
        if not isinstance(items, list):
            raise RuntimeError("Unexpected Feed date entry.")
        records += len(items)

    # A valid Feed response may contain zero records.
    filepath = save_raw_response(
        response.content,
        "feed",
        f"{start_date}_to_{end_date}",
    )

    print(
        f"Feed saved: {filepath.name}; "
        f"records={records}"
    )

    return records, filepath


def ingest_feed(run_date):
    """Recover missing Feed dates with overlap and catch-up limits."""
    covered_ranges = get_existing_feed_ranges()
    merged_coverage = merge_date_ranges(covered_ranges)

    earliest_allowed = run_date - timedelta(days=MAX_CATCHUP_DAYS - 1)

    if not covered_ranges:
        start_date = run_date - timedelta(days=6)
        print("[INFO] No previous Feed files found.")
        target_ranges = [(start_date, run_date)]
    else:
        latest_end = max(end for _, end in merged_coverage)

        print(f"[INFO] Latest Feed coverage ends: {latest_end}")

        # Detect missing dates inside the catch-up window.
        missing_ranges = find_missing_ranges(
            earliest_allowed,
            run_date,
            merged_coverage,
        )

        # Re-fetch the latest covered dates to capture NASA corrections.
        overlap_start = max(
            earliest_allowed,
            latest_end - timedelta(days=OVERLAP_DAYS - 1),
        )

        overlap_ranges = []

        if overlap_start <= run_date:
            overlap_ranges.append((overlap_start, run_date))

        target_ranges = missing_ranges + overlap_ranges

        # Merge gaps and overlap so dates are not unnecessarily duplicated.
        target_ranges = merge_date_ranges(target_ranges)

        # Report gaps only within the span of known historical coverage.
        # Do not start at date.min: that would report years before this
        # pipeline ever collected data as one enormous false-positive gap.
        historical_start = min(start for start, _ in merged_coverage)
        historical_end = earliest_allowed - timedelta(days=1)

        historical_gaps = (
            find_missing_ranges(
                historical_start,
                historical_end,
                covered_ranges,
            )
            if historical_start <= historical_end
            else []
        )

        if historical_gaps:
            print(
                "[WARN] Missing Feed coverage exists before the "
                f"{MAX_CATCHUP_DAYS}-day catch-up window."
            )
            for gap_start, gap_end in historical_gaps:
                print(f"[WARN] Historical gap: {gap_start} to {gap_end}")

    # Keep only ranges within the requested run-date window.
    bounded_ranges = []

    for range_start, range_end in target_ranges:
        range_start = max(range_start, earliest_allowed)
        range_end = min(range_end, run_date)

        if range_start <= range_end:
            bounded_ranges.append((range_start, range_end))

    bounded_ranges = merge_date_ranges(bounded_ranges)

    if not bounded_ranges:
        print("[INFO] Feed coverage is up to date.")
        return 0, 0

    # Split every selected interval into API-compatible chunks.
    chunks = []

    for range_start, range_end in bounded_ranges:
        chunks.extend(generate_feed_ranges(range_start, range_end))

    files_written = 0
    records_total = 0

    print(f"[INFO] Feed ranges to retrieve: {chunks}")

    for chunk_start, chunk_end in chunks:
        records, _ = fetch_feed(chunk_start, chunk_end)
        records_total += records
        files_written += 1

        time.sleep(1)

    return files_written, records_total


def ingest_browse():
    """Collect unique asteroid IDs using the Browse endpoint."""
    asteroid_ids = set()
    files_written = 0
    page_number = 0
    total_pages = None

    while len(asteroid_ids) < TARGET_ASTEROIDS:
        response = fetch(
            f"{BASE_URL}/neo/browse",
            {"api_key": API_KEY, "page": page_number},
        )

        data = response.json()

        if not isinstance(data, dict):
            raise RuntimeError("Unexpected Browse response.")

        page_info = data.get("page")
        asteroids = data.get("near_earth_objects")

        if not isinstance(page_info, dict) or not isinstance(asteroids, list):
            raise RuntimeError("Invalid Browse response structure.")

        if total_pages is None:
            total_pages = int(page_info["total_pages"])

        if not asteroids:
            raise RuntimeError(
                f"Browse page {page_number} unexpectedly empty."
            )

        save_raw_response(
            response.content,
            "browse",
            f"page{page_number}",
        )
        files_written += 1

        previous_count = len(asteroid_ids)

        for asteroid in asteroids:
            asteroid_id = asteroid.get("id")

            if asteroid_id is not None:
                asteroid_ids.add(str(asteroid_id))

        print(
            f"Browse page {page_number}: "
            f"{len(asteroids)} records; "
            f"unique asteroids={len(asteroid_ids)}"
        )

        if len(asteroid_ids) == previous_count:
            raise RuntimeError(
                "Browse stopped adding new asteroid IDs."
            )

        page_number += 1

        if total_pages is not None and page_number >= total_pages:
            break

        time.sleep(1)

    if len(asteroid_ids) < TARGET_ASTEROIDS:
        print(
            f"[WARN] Browse target not reached: "
            f"{len(asteroid_ids)} unique asteroids."
        )

    return asteroid_ids, files_written


def ingest_lookup(asteroid_ids):
    """Retrieve a limited set of asteroid detail records."""
    selected_ids = sorted(asteroid_ids)[:max(0, LOOKUP_LIMIT)]

    files_written = 0

    for asteroid_id in selected_ids:
        response = fetch(
            f"{BASE_URL}/neo/{asteroid_id}",
            {"api_key": API_KEY},
        )

        data = response.json()

        if not isinstance(data, dict) or "id" not in data:
            raise RuntimeError(
                f"Unexpected Lookup response for asteroid {asteroid_id}."
            )

        save_raw_response(
            response.content,
            "lookup",
            asteroid_id,
        )

        files_written += 1
        print(f"Lookup saved: {asteroid_id}")

        time.sleep(1)

    return files_written


def main():
    parser = argparse.ArgumentParser(description="NASA NEO ingestion")
    parser.add_argument("--run-time", default=None)
    args = parser.parse_args()

    # Use the shared pipeline clock.
    run_time = run_time_from_args(
        ["--run-time", args.run_time] if args.run_time else []
    )

    run_date = run_time.date()

    if not API_KEY:
        print(
            "[ERROR] NASA_API_KEY not found. Check the .env file.",
            file=sys.stderr,
        )
        print("SUMMARY files_written=0 records=0", file=sys.stderr)
        sys.exit(1)

    files_written = 0
    records_total = 0
    asteroid_ids = set()
    files_before = set(RAW_DATA_DIR.glob("*.json"))

    print("NASA Data Ingestion started.")
    print(f"Pipeline run time: {run_time.isoformat()}")
    print(f"Feed target date: {run_date}")

    try:
        # 1. Feed catch-up and gap recovery
        print("\n--- Feed ---")
        feed_files, feed_records = ingest_feed(run_date)
        files_written += feed_files
        records_total += feed_records

        # 2. Browse
        print("\n--- Browse ---")
        asteroid_ids, browse_files = ingest_browse()
        files_written += browse_files

        # 3. Lookup
        print("\n--- Lookup ---")
        lookup_files = ingest_lookup(asteroid_ids)
        files_written += lookup_files

    except Exception as error:
        files_written = len(
            set(RAW_DATA_DIR.glob("*.json")) - files_before
        )

        print(f"[ERROR] Ingestion failed: {error}", file=sys.stderr)
        print(
            f"SUMMARY files_written={files_written} records={records_total}",
            file=sys.stderr,
        )
        sys.exit(1)

    print("\nNASA DATA INGESTION SUMMARY")
    print(f"Unique asteroids: {len(asteroid_ids)}")
    print(f"Files written: {files_written}")
    print(f"Feed records: {records_total}")
    print("Status: Completed")
    print(f"SUMMARY files_written={files_written} records={records_total}")


if __name__ == "__main__":
    main()
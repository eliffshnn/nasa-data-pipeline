"""Compare complete NASA NeoWs Browse snapshots in data/raw.

Run from the repository root:
    python src/compare_snapshots.py

The script uses only local JSON files, makes no network requests, and does not
modify the raw files or the database. It compares the 5,000-record complete
snapshots from 2026-11-29 through 2026-12-07 used in docs/design.md.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
FIRST_DATE = "20261129"
LAST_DATE = "20261207"

FIELDS = [
    "name",
    "name_limited",
    "designation",
    "absolute_magnitude_h",
    "is_potentially_hazardous_asteroid",
    "is_sentry_object",
    "estimated_diameter.kilometers.estimated_diameter_min",
    "estimated_diameter.kilometers.estimated_diameter_max",
    "orbital_data.eccentricity",
    "orbital_data.inclination",
    "orbital_data.minimum_orbit_intersection",
    "orbital_data.semi_major_axis",
    "orbital_data.perihelion_distance",
    "orbital_data.aphelion_distance",
    "orbital_data.orbital_period",
    "orbital_data.orbit_class.orbit_class_type",
]

NAME_FIELDS = {"name", "name_limited"}
ORBIT_FIELDS = {
    "orbital_data.eccentricity",
    "orbital_data.inclination",
    "orbital_data.semi_major_axis",
    "orbital_data.perihelion_distance",
    "orbital_data.aphelion_distance",
    "orbital_data.orbital_period",
}


def nested_value(record: dict, dotted_path: str):
    value = record
    for part in dotted_path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def discover_complete_snapshots():
    pattern = re.compile(
        r"browse_(\d{8})T(\d+)Z_page(\d+)\.json$"
    )
    files = []

    for path in RAW_DIR.glob("browse_*.json"):
        match = pattern.match(path.name)
        if not match:
            continue
        date, timestamp, page_text = match.groups()
        if FIRST_DATE <= date <= LAST_DATE:
            files.append((date, timestamp, int(page_text), path))

    files.sort(key=lambda item: (item[0], item[1]))

    groups = []
    current = []
    previous_date = None
    previous_page = -1

    for item in files:
        date, _, page, _ = item
        if current and (date != previous_date or page <= previous_page):
            groups.append(current)
            current = []
        current.append(item)
        previous_date = date
        previous_page = page

    if current:
        groups.append(current)

    complete = []
    for group in groups:
        pages = sorted(item[2] for item in group)
        if pages != list(range(250)):
            continue

        records = {}
        for _, _, _, path in group:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Cannot read {path}: {exc}") from exc

            for asteroid in payload.get("near_earth_objects", []):
                asteroid_id = str(asteroid.get("id") or asteroid.get("neo_reference_id") or "")
                if asteroid_id:
                    records[asteroid_id] = asteroid

        complete.append({
            "date": group[0][0],
            "start": group[0][1],
            "end": group[-1][1],
            "records": records,
        })

    return complete


def compare_fields(old: dict, new: dict, common_ids: list[str]):
    changes = {}
    for field in FIELDS:
        changed = []
        for asteroid_id in common_ids:
            before = nested_value(old[asteroid_id], field)
            after = nested_value(new[asteroid_id], field)
            if before != after:
                changed.append((asteroid_id, before, after))
        changes[field] = changed
    return changes


def main():
    if not RAW_DIR.exists():
        raise FileNotFoundError(f"Raw directory not found: {RAW_DIR}")

    snapshots = discover_complete_snapshots()
    if len(snapshots) < 2:
        raise RuntimeError(
            "At least two complete 250-page Browse snapshots are required."
        )

    print("COMPLETE SNAPSHOTS")
    for index, snap in enumerate(snapshots, 1):
        print(
            f"{index}. {snap['date']} | {snap['start']} - {snap['end']} "
            f"| {len(snap['records']):,} asteroid records"
        )

    print("\nPAIRWISE HISTORY COMPARISON")
    for old, new in zip(snapshots, snapshots[1:]):
        old_records = old["records"]
        new_records = new["records"]
        common_ids = sorted(set(old_records) & set(new_records))
        only_old = set(old_records) - set(new_records)
        only_new = set(new_records) - set(old_records)
        changes = compare_fields(old_records, new_records, common_ids)

        print(
            f"\n{old['date']} ({old['start']}) -> "
            f"{new['date']} ({new['start']})"
        )
        print(
            f"Common IDs: {len(common_ids)} | "
            f"Only old: {len(only_old)} | Only new: {len(only_new)}"
        )

        for field, changed in changes.items():
            print(f"  {field}: {len(changed)} changed")
            for asteroid_id, before, after in changed[:3]:
                print(f"    ID {asteroid_id}: {before!r} -> {after!r}")

    first = snapshots[0]["records"]
    last = snapshots[-1]["records"]
    common_ids = sorted(set(first) & set(last))
    total_changes = compare_fields(first, last, common_ids)

    print(
        f"\nBASELINE-TO-LATEST: {snapshots[0]['date']} -> "
        f"{snapshots[-1]['date']}"
    )
    print(f"Common IDs: {len(common_ids)}")
    for field, changed in total_changes.items():
        print(f"{field}: {len(changed)} changed")


if __name__ == "__main__":
    main()

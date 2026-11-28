
import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "asteroids.db"
SCHEMA_PATH = PROJECT_ROOT / "sql" / "schema.sql"

# The pipeline's clock is written as ISO 8601 UTC to the minute, e.g. 2026-11-20T08:10Z.
RUN_TIME_FORMAT = "%Y-%m-%dT%H:%MZ"


def connect(db_path=DB_PATH, create=False):
    """Connect to SQLite and enable foreign-key enforcement.

    SQLite silently creates an empty database when the path is wrong. Only the step that builds the
    database (load.py, via initialize_database) passes create=True; every other step gets an error
    instead of an empty file.
    """
    if not create and not Path(db_path).exists():
        raise FileNotFoundError(f"database not found: {db_path} (build it first: python src/load.py)")
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database(db_path=DB_PATH):
    """Create the database schema if it does not already exist."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    schema = SCHEMA_PATH.read_text(encoding="utf-8")

    with connect(db_path, create=True) as connection:
        connection.executescript(schema)


# ---------------------------------------------------------------- the pipeline's clock

def parse_run_time(value=None):
    """The pipeline's clock as an aware UTC datetime.

    value: an ISO 8601 string such as '2026-11-20T08:10Z' (a trailing Z or an explicit offset), or None
    for now. Every decision a step makes ('since', 'last 24 hours', 'today') must use this one value,
    never datetime.now(); datetime.now() is for log timestamps only.
    """
    if value is None:
        return datetime.now(timezone.utc).replace(second=0, microsecond=0)
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"--run-time needs a time zone (end it with Z for UTC): {value!r}")
    return parsed.astimezone(timezone.utc)


def format_run_time(run_time):
    """ISO 8601 UTC text of the pipeline's clock, as stored in the run log."""
    return run_time.astimezone(timezone.utc).strftime(RUN_TIME_FORMAT)


def run_time_from_args(argv=None):
    """Read --run-time from the command line (other arguments are left alone); default now.

    Every step calls this, so the runner can pass one clock to all of them:
        from db import run_time_from_args
        RUN_TIME = run_time_from_args()
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--run-time", default=None)
    known, _ = parser.parse_known_args(argv)
    return parse_run_time(known.run_time)


if __name__ == "__main__":
    initialize_database()
    print(f"Database initialized: {DB_PATH}")

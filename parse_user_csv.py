"""
Re-export of load_watched_tconsts for clean imports.

Other modules (server.py, 03_build_database.py) do:
    from parse_user_csv import load_watched_tconsts
"""
from __future__ import annotations

import csv
import logging
import sqlite3

from config import USER_CSV_PATH  # noqa: F401 — re-exported

log = logging.getLogger(__name__)


def load_watched_tconsts(csv_path: str = USER_CSV_PATH) -> set[str]:
    """Return a set of tconst strings from the user's IMDb CSV export."""
    watched: set[str] = set()
    with open(csv_path, encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            tconst = row.get("Const", "").strip()
            if tconst.startswith("tt"):
                watched.add(tconst)
    log.info("Loaded %d watched titles from %s.", len(watched), csv_path)
    return watched


def load_watched_with_dates(csv_path: str = USER_CSV_PATH) -> dict[str, str | None]:
    """Return {tconst: date_string} from the user's IMDb CSV export.

    The 'Date Rated' column contains dates in YYYY-MM-DD format.
    Titles without a date get None.
    """
    result: dict[str, str | None] = {}
    with open(csv_path, encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            tconst = row.get("Const", "").strip()
            if tconst.startswith("tt"):
                date_str = row.get("Date Rated", "").strip() or None
                result[tconst] = date_str
    log.info("Loaded %d watched titles with dates from %s.", len(result), csv_path)
    return result


def import_watch_dates(conn: sqlite3.Connection, csv_path: str = USER_CSV_PATH) -> int:
    """Import 'Date Rated' from user CSV into titles.watched_at column.

    Returns the number of titles updated.
    """
    watched = load_watched_with_dates(csv_path)
    updated = 0
    for tconst, date_str in watched.items():
        if date_str:
            conn.execute(
                "UPDATE titles SET watched_at = ? WHERE tconst = ?",
                (date_str, tconst),
            )
            updated += 1
    conn.commit()
    log.info("Imported watch dates: %d titles updated.", updated)
    return updated

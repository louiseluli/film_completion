"""
Re-export of load_watched_tconsts for clean imports.

Other modules (server.py, pipeline/build_database.py) do:
    from parse_user_csv import load_watched_tconsts
"""
from __future__ import annotations

import csv
import logging
import sqlite3

from config import USER_CSV_PATH  # noqa: F401 — re-exported

log = logging.getLogger(__name__)


def _dict_reader(fh) -> csv.DictReader:
    """Open a DictReader and validate it has the 'Const' column.

    IMDb has changed its ratings-export column names before. Without this
    check, a renamed column makes row.get("Const", "") silently return ""
    for every row — the resulting watched set is empty and isWatched
    becomes 0 for the whole database with no error raised anywhere.
    """
    reader = csv.DictReader(fh)
    if reader.fieldnames is None or "Const" not in reader.fieldnames:
        raise ValueError(
            f"Expected a 'Const' column in the IMDb ratings CSV export, "
            f"found columns: {reader.fieldnames}. IMDb may have changed "
            "its export format."
        )
    return reader


def load_watched_tconsts(csv_path: str = USER_CSV_PATH) -> set[str]:
    """Return a set of tconst strings from the user's IMDb CSV export."""
    watched: set[str] = set()
    row_count = 0
    with open(csv_path, encoding="utf-8") as fh:
        reader = _dict_reader(fh)
        for row in reader:
            row_count += 1
            tconst = row.get("Const", "").strip()
            if tconst.startswith("tt"):
                watched.add(tconst)

    if row_count > 0 and not watched:
        log.warning(
            "%s has %d rows but produced zero watched tconsts — the CSV "
            "format may have changed. isWatched will be 0 for everything.",
            csv_path, row_count,
        )
    log.info("Loaded %d watched titles from %s.", len(watched), csv_path)
    return watched


def load_watched_with_dates(csv_path: str = USER_CSV_PATH) -> dict[str, str | None]:
    """Return {tconst: date_string} from the user's IMDb CSV export.

    The 'Date Rated' column contains dates in YYYY-MM-DD format.
    Titles without a date get None.
    """
    result: dict[str, str | None] = {}
    with open(csv_path, encoding="utf-8") as fh:
        reader = _dict_reader(fh)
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

"""
Re-export of load_watched_tconsts for clean imports.

Other modules (server.py, pipeline/build_database.py) do:
    from parse_user_csv import load_watched_tconsts
"""
from __future__ import annotations

import csv
import logging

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

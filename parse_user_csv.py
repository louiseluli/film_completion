"""
Re-export of load_watched_tconsts for clean imports.

Other modules (server.py, 03_build_database.py) do:
    from parse_user_csv import load_watched_tconsts
"""
from config import USER_CSV_PATH  # noqa: F401 — re-exported
from typing import Set
import csv


def load_watched_tconsts(csv_path: str = USER_CSV_PATH) -> Set[str]:
    """Return a set of tconst strings from the user's IMDb CSV export."""
    watched: Set[str] = set()
    with open(csv_path, "r", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            tconst = row.get("Const", "").strip()
            if tconst.startswith("tt"):
                watched.add(tconst)
    print(f"Loaded {len(watched)} watched titles from {csv_path}.")
    return watched

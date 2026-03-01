"""
Parse the user's IMDb export CSV and extract watched tconst identifiers.

Supports standard IMDb rating exports and watchlist exports — both use
a ``Const`` column containing the tconst (e.g. ``tt0079788``).
"""
import csv
from typing import Set

from config import USER_CSV_PATH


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


if __name__ == "__main__":
    watched = load_watched_tconsts()
    sample = sorted(list(watched))[:10]
    print(f"Sample tconsts: {sample}")

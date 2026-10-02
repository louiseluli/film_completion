"""Watched-title membership, derived from the authoritative personal
ledger (personal.watch_sessions) -- never from "every row in
core.titles is watched," an assumption that happened to be true while
core.titles held only the watched cohort but stops being true the
moment the first unwatched candidate (checkpoint A2) is imported.

A title counts as watched if the user has ANY watch_sessions row for
it, regardless of status (watched/watching/paused/abandoned) --
consistent with how the "watched cohort" has been defined and used
throughout this project (the one real 'watching' row has always been
part of the 2,358-title set everywhere else). Scoped to a single
pilot user (see pilot/reactions.py's PILOT_USER_ID for the same
convention) since this is a single-user app.
"""
from __future__ import annotations

WATCHED = "watched"
UNWATCHED = "unwatched"
ALL = "all"
VALID_STATUSES = (WATCHED, UNWATCHED, ALL)

PILOT_USER_ID = 1


def get_watched_tconsts(cur) -> set[str]:
    """Every tconst with at least one watch_sessions row for the pilot
    user. Queried fresh each call -- "changing a watched entry must
    immediately affect eligibility" means this can never be cached
    across requests."""
    cur.execute(
        "SELECT DISTINCT tconst FROM personal.watch_sessions WHERE user_id = %s", (PILOT_USER_ID,),
    )
    return {r[0] for r in cur.fetchall()}


def filter_tconsts_by_status(cur, tconsts: list[str], status: str) -> list[str]:
    """Applies the watched-status selector to a candidate list --
    BEFORE limiting or ranking, so the selector changes which titles
    are even eligible, not just which ones get shown after the fact."""
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {VALID_STATUSES}, got {status!r}")
    if status == ALL:
        return tconsts
    watched = get_watched_tconsts(cur)
    if status == WATCHED:
        return [t for t in tconsts if t in watched]
    return [t for t in tconsts if t not in watched]

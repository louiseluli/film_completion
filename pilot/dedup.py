"""De-duplicates recommendation results by (primary_title, start_year)
-- a personal watched catalog can legitimately contain the anchor
itself under a second tconst (a rewatch logged separately) or two
entries that are really the same film, and neither should appear as
if it were a distinct recommendation."""
from __future__ import annotations


def exclude_anchor_and_duplicate_titles(
    anchor_key: tuple, candidates: list[dict], key_fn,
) -> list[dict]:
    """candidates: already-ranked results, each with a 'tconst'.
    key_fn(tconst) -> (primary_title, start_year). Keeps the
    FIRST (highest-ranked) occurrence of any repeated key."""
    seen = {anchor_key}
    out = []
    for c in candidates:
        key = key_fn(c["tconst"])
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out

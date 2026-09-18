"""Pure diff logic for comparing a title's previously-stored canonical
fields against freshly-parsed values from a new IMDb snapshot. Used by
import_imdb_watched.py's snapshot-refresh path so a re-import reports
exactly what changed instead of silently overwriting history.
"""
from __future__ import annotations

TITLE_FIELDS = ["title_type", "primary_title", "original_title", "is_adult",
                 "start_year", "end_year", "runtime_minutes"]


def diff_title_record(old: dict | None, new: dict) -> dict:
    """Compares old vs new core.titles field values. Returns
    {"is_new": bool, "changed_fields": {field: (old, new)}}."""
    if old is None:
        return {"is_new": True, "changed_fields": {}}
    changed = {}
    for f in TITLE_FIELDS:
        if old.get(f) != new.get(f):
            changed[f] = (old.get(f), new.get(f))
    return {"is_new": False, "changed_fields": changed}


def diff_genre_set(old_genres: set[str], new_genres: set[str]) -> dict:
    return {
        "added": sorted(new_genres - old_genres),
        "removed": sorted(old_genres - new_genres),
    }


def diff_rating(old: tuple[float, int] | None, new: tuple[float, int] | None) -> dict | None:
    """old/new are (average_rating, num_votes) or None. Returns None if
    unchanged or both absent."""
    if old == new:
        return None
    return {"old": old, "new": new}


def diff_people_set(old_nconsts: set[str], new_nconsts: set[str]) -> dict:
    return {
        "added": sorted(new_nconsts - old_nconsts),
        "removed": sorted(old_nconsts - new_nconsts),
    }


def diff_akas_count(old_count: int, new_count: int) -> dict | None:
    if old_count == new_count:
        return None
    return {"old": old_count, "new": new_count}


def summarize_diff_report(per_title_diffs: dict[str, dict]) -> dict:
    """Aggregates per-title diffs into cohort-level counts for the report."""
    summary = {
        "new_titles": 0, "titles_with_field_changes": 0, "field_change_counts": {},
        "titles_with_genre_changes": 0, "titles_with_rating_changes": 0,
        "titles_with_people_changes": 0, "titles_with_akas_count_changes": 0,
    }
    for _t, d in per_title_diffs.items():
        if d["title"]["is_new"]:
            summary["new_titles"] += 1
        elif d["title"]["changed_fields"]:
            summary["titles_with_field_changes"] += 1
            for f in d["title"]["changed_fields"]:
                summary["field_change_counts"][f] = summary["field_change_counts"].get(f, 0) + 1
        if d["genres"]["added"] or d["genres"]["removed"]:
            summary["titles_with_genre_changes"] += 1
        if d.get("rating") is not None:
            summary["titles_with_rating_changes"] += 1
        if d["people"]["added"] or d["people"]["removed"]:
            summary["titles_with_people_changes"] += 1
        if d.get("akas_count") is not None:
            summary["titles_with_akas_count_changes"] += 1
    return summary

"""New, non-watched-scoped entry point for importing the checkpoint A2
candidate manifest's canonical IMDb data into film_completion_v2.

Deliberately a thin wrapper around `import_imdb_watched.import_watched_cohort`
rather than a reimplementation: that function already takes an explicit
tconst list and does nothing watched-specific internally (no
personal.watch_sessions write anywhere in it -- watch-ledger membership
is recorded by a separate caller entirely, e.g. watch_cli.py). Reusing
it means the already-tested title/genre/rating/akas/crew/principals/
character/person/profession/known-for/episode import logic (and its
real-bug history -- the csv.QUOTE_NONE fix, the FK-ordering fix for
title_principal_characters) is not duplicated or re-risked for this new
caller. `import_watched_cohort`'s own name stays as-is (it is called
correctly from import_imdb_watched.py's own watched-cohort path); this
module exists so NOTHING calling the candidate-import path ever has to
say "watched" to mean "the new unwatched candidates," which is exactly
the confusion the checkpoint A2 correction flagged.
"""
from __future__ import annotations

from pipeline.postgres.import_imdb_watched import ImportReport, import_watched_cohort


def import_candidate_titles(
    pg_conn, raw_dir: str, snapshot_id: str, candidate_tconsts: list[str], downloaded_at_iso: str,
) -> ImportReport:
    """Imports canonical IMDb title/person/credit data for exactly the
    given tconsts. Adds ZERO personal.watch_sessions rows -- these
    titles must remain Unwatched-eligible in pilot.watched_membership
    immediately after this call returns."""
    return import_watched_cohort(pg_conn, raw_dir, snapshot_id, candidate_tconsts, downloaded_at_iso)

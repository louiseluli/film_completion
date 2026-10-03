"""The in-app watch-entry flow (checkpoint C1) -- a thin wrapper around
the EXISTING, already-tested watch ledger (pipeline.postgres.watch_ledger),
never a parallel implementation. Reuses parse_imdb_reference (IMDb URL
or bare tconst), ensure_title_acquired (imports a not-yet-catalogued
title from the pinned IMDb snapshot, queuing it honestly rather than
fabricating a row if it's genuinely not in that snapshot either), and
start_watch/complete_watch (the real state machine CSV import and
rewatch history both already go through).

Two-step by design, matching "resolve and display before saving":
resolve_watch_entry_input() only parses/acquires and returns the
tconst -- the caller displays the real title (via title_display) and
the person confirms -- then add_watched_title() is the one call that
actually writes a watch_sessions row. A reaction is never created here
and never implicitly creates a watch entry either way; this module is
the ONLY path that adds a watch-ledger row from the pilot."""
from __future__ import annotations

from pipeline.postgres.watch_ledger import (
    InvalidImdbReferenceError,
    TitleNotYetAcquiredError,
    complete_watch,
    ensure_title_acquired,
    ensure_title_exists,
    parse_imdb_reference,
    start_watch,
)
from pilot.watched_membership import PILOT_USER_ID

__all__ = [
    "InvalidImdbReferenceError", "TitleNotYetAcquiredError",
    "resolve_watch_entry_input", "add_watched_title",
]

PINNED_SNAPSHOT_ID = "2026-09-17"


def _pinned_snapshot_dir() -> str:
    from pipeline.postgres.build_candidate_manifest_a2 import PINNED_SNAPSHOT_DIR
    return PINNED_SNAPSHOT_DIR


def resolve_watch_entry_input(conn, user_input: str) -> str:
    """Parses an IMDb URL or bare tconst and makes sure it exists in
    core.titles, importing it from the pinned snapshot if it's a real
    IMDb title we simply haven't catalogued yet. Raises
    InvalidImdbReferenceError for unparseable input, TitleNotYetAcquiredError
    if the tconst isn't in core.titles AND isn't in the pinned snapshot
    either (queued in provenance.pending_title_acquisitions rather than
    silently failing)."""
    tconst = parse_imdb_reference(user_input)
    cur = conn.cursor()
    if not ensure_title_exists(cur, tconst):
        ensure_title_acquired(conn, tconst, _pinned_snapshot_dir(), PINNED_SNAPSHOT_ID)
    return tconst


def add_watched_title(conn, tconst: str, occurred_at=None) -> dict:
    """Records tconst as watched NOW, immediately -- for "I already
    watched this, add it to my history," not a live in-progress
    session. Goes through the real start_watch -> complete_watch state
    transitions (never a direct INSERT bypassing them), so this
    produces the exact same watch_events trail a CSV-imported or
    CLI-recorded watch would."""
    session = start_watch(conn, PILOT_USER_ID, tconst, occurred_at=occurred_at, source="pilot_watch_entry")
    session = complete_watch(conn, session.session_id, occurred_at=occurred_at, source="pilot_watch_entry")
    return {"session_id": session.session_id, "tconst": session.tconst, "current_status": session.current_status}

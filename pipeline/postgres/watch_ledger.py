"""Watch ledger: PostgreSQL as the authoritative record of watch
history (migration 013). A watch is a session (personal.watch_sessions)
with an append-only event trail (personal.watch_events); "current
state" is never stored directly -- it's the personal.current_watch_state
view, computed fresh from sessions every time, so it can't drift.

`isWatched` on a title never existed in this schema (see migration 004's
own comment) -- watching is a relationship, not a title attribute.

Scope note: only IMDb URLs and bare tconsts are parsed here. "title and
year, followed by identity confirmation when ambiguous" (fuzzy title
search) is real future scope, not implemented in this pass -- it needs
a genuine search/ranking UX decision, not a rushed heuristic bolted on
to this bounded change.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

IMDB_URL_RE = re.compile(r"imdb\.com/title/(tt\d+)", re.IGNORECASE)
TCONST_RE = re.compile(r"^tt\d+$")


class InvalidImdbReferenceError(ValueError):
    pass


class TitleNotYetAcquiredError(LookupError):
    """Raised when a tconst is valid-shaped but not in core.titles and
    not recoverable from the currently-downloaded IMDb snapshot either
    -- the caller should queue it (see ensure_title_acquired) rather
    than silently failing or fabricating a title record."""


class NoActiveSessionError(LookupError):
    pass


def parse_imdb_reference(text: str) -> str:
    """Extracts a tconst from a full IMDb URL or a bare tconst.
    Raises InvalidImdbReferenceError for anything else (including a
    title+year string -- not supported yet, see module docstring)."""
    text = text.strip()
    url_match = IMDB_URL_RE.search(text)
    if url_match:
        return url_match.group(1)
    if TCONST_RE.match(text):
        return text
    raise InvalidImdbReferenceError(
        f"Could not extract an IMDb tconst from {text!r}. Provide a full IMDb URL "
        f"(https://www.imdb.com/title/tt.../) or a bare tconst (tt1234567)."
    )


def describe_rewatch_frequency(completion_count: int) -> str:
    """Qualitative label for a completion count, per Louise's request
    for words over raw numbers ('once', 'several times', ...)."""
    if completion_count <= 0:
        return "not yet watched"
    if completion_count == 1:
        return "watched once"
    if completion_count == 2:
        return "watched twice"
    if completion_count <= 4:
        return "watched a few times"
    if completion_count <= 9:
        return "watched several times"
    return "on repeat"


def ensure_title_exists(cur, tconst: str) -> bool:
    cur.execute("SELECT 1 FROM core.titles WHERE tconst = %s", (tconst,))
    return cur.fetchone() is not None


def ensure_title_acquired(conn, tconst: str, raw_dir: str, snapshot_id: str) -> None:
    """If `tconst` isn't in core.titles yet, tries to import it from
    the given (already-downloaded) IMDb snapshot directory -- real
    authoritative data, not a fabrication. If it's not in that snapshot
    either, queues it in provenance.pending_title_acquisitions and
    raises TitleNotYetAcquiredError rather than inventing a row."""
    from datetime import datetime, timezone

    from pipeline.postgres.import_imdb_watched import import_watched_cohort

    cur = conn.cursor()
    if ensure_title_exists(cur, tconst):
        return

    # Real bug, found live via checkpoint C1's watch-entry flow test:
    # downloaded_at_iso=None crashes with a NOT NULL violation on
    # provenance.imdb_snapshots.downloaded_at whenever this is the
    # FIRST time this snapshot_id is registered (the ON CONFLICT path
    # only no-ops the column when a row already exists, which happened
    # to mask this in the one database where this snapshot had already
    # been registered by the original watched-cohort import). A real
    # timestamp for "when this import call happened" is always
    # available and correct here, never fabricated data about the
    # title itself.
    downloaded_at_iso = datetime.now(timezone.utc).isoformat()
    report = import_watched_cohort(conn, raw_dir, snapshot_id, [tconst], downloaded_at_iso=downloaded_at_iso)
    if report.tconsts_found_in_basics == 1:
        return

    cur.execute(
        "INSERT INTO provenance.pending_title_acquisitions (tconst, requested_by) VALUES (%s, %s) "
        "ON CONFLICT (tconst) DO NOTHING", (tconst, "manual_conversation"),
    )
    conn.commit()
    raise TitleNotYetAcquiredError(
        f"{tconst} is not in core.titles and not in the {snapshot_id} snapshot on disk. "
        f"Queued in provenance.pending_title_acquisitions for the next snapshot refresh."
    )


@dataclass
class WatchSession:
    session_id: int
    tconst: str
    current_status: str
    started_at: object
    completed_at: object | None


def _fetch_session(cur, session_id: int) -> WatchSession:
    cur.execute(
        "SELECT session_id, tconst, current_status, started_at, completed_at "
        "FROM personal.watch_sessions WHERE session_id = %s", (session_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise NoActiveSessionError(f"No watch session with id {session_id}")
    return WatchSession(*row)


def _insert_event(cur, *, session_id, user_id, tconst, event_type, occurred_at, source,
                   progress_seconds=None, progress_percent=None, source_reference=None,
                   idempotency_key=None, metadata=None):
    import json as _json
    cur.execute(
        "INSERT INTO personal.watch_events (session_id, user_id, tconst, event_type, occurred_at, "
        "progress_seconds, progress_percent, source, source_reference, idempotency_key, metadata) "
        "VALUES (%s, %s, %s, %s, COALESCE(%s, now()), %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING event_id",
        (session_id, user_id, tconst, event_type, occurred_at, progress_seconds, progress_percent,
         source, source_reference, idempotency_key, _json.dumps(metadata) if metadata else None),
    )
    return cur.fetchone()


def start_watch(conn, user_id: int, imdb_url_or_tconst: str, *, occurred_at=None,
                 source: str = "manual_conversation", source_platform: str | None = None) -> WatchSession:
    """Starts a new watch session, or returns the existing one
    idempotently if the user already has an active ('watching' or
    'paused') session for this title -- never creates a duplicate."""
    tconst = parse_imdb_reference(imdb_url_or_tconst)
    cur = conn.cursor()
    if not ensure_title_exists(cur, tconst):
        raise TitleNotYetAcquiredError(
            f"{tconst} is not in core.titles yet -- call ensure_title_acquired() first."
        )

    cur.execute(
        "SELECT session_id, tconst, current_status, started_at, completed_at FROM personal.watch_sessions "
        "WHERE user_id = %s AND tconst = %s AND current_status IN ('watching', 'paused') "
        "ORDER BY started_at DESC LIMIT 1", (user_id, tconst),
    )
    existing = cur.fetchone()
    if existing:
        return WatchSession(*existing)

    cur.execute(
        "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
        "VALUES (%s, %s, COALESCE(%s, now()), 'watching', %s) RETURNING session_id, tconst, current_status, "
        "started_at, completed_at", (user_id, tconst, occurred_at, source_platform),
    )
    session = WatchSession(*cur.fetchone())
    _insert_event(cur, session_id=session.session_id, user_id=user_id, tconst=tconst, event_type="started",
                  occurred_at=occurred_at, source=source)
    conn.commit()
    return session


def update_progress(conn, session_id: int, *, minutes: float | None = None, percent: float | None = None,
                     source: str = "manual_conversation") -> WatchSession:
    cur = conn.cursor()
    session = _fetch_session(cur, session_id)
    cur.execute("SELECT user_id FROM personal.watch_sessions WHERE session_id = %s", (session_id,))
    user_id = cur.fetchone()[0]
    seconds = int(minutes * 60) if minutes is not None else None
    cur.execute(
        "UPDATE personal.watch_sessions SET progress_seconds = COALESCE(%s, progress_seconds), "
        "progress_percent = COALESCE(%s, progress_percent), updated_at = now() WHERE session_id = %s",
        (seconds, percent, session_id),
    )
    _insert_event(cur, session_id=session_id, user_id=user_id, tconst=session.tconst, event_type="progressed",
                  occurred_at=None, source=source, progress_seconds=seconds, progress_percent=percent)
    conn.commit()
    return _fetch_session(cur, session_id)


def _set_status(conn, session_id: int, new_status: str, event_type: str, *, occurred_at=None,
                 source="manual_conversation", notes=None, rating=None, rated_at=None):
    cur = conn.cursor()
    session = _fetch_session(cur, session_id)
    cur.execute("SELECT user_id FROM personal.watch_sessions WHERE session_id = %s", (session_id,))
    user_id = cur.fetchone()[0]

    completed_at_clause = ", completed_at = COALESCE(%s, now()), completed_at_precision = 'exact'" \
        if new_status == "watched" else ""
    rating_clause = ", rating = %s, rated_at = COALESCE(%s, now())" if rating is not None else ""
    notes_clause = ", notes = %s" if notes is not None else ""

    params = []
    sql = "UPDATE personal.watch_sessions SET current_status = %s, updated_at = now()"
    params.append(new_status)
    if completed_at_clause:
        sql += completed_at_clause
        params.append(occurred_at)
    if rating_clause:
        sql += rating_clause
        params.extend([rating, rated_at])
    if notes_clause:
        sql += notes_clause
        params.append(notes)
    sql += " WHERE session_id = %s"
    params.append(session_id)
    cur.execute(sql, params)

    _insert_event(cur, session_id=session_id, user_id=user_id, tconst=session.tconst, event_type=event_type,
                  occurred_at=occurred_at, source=source, metadata={"notes": notes} if notes else None)
    conn.commit()
    return _fetch_session(conn.cursor(), session_id)


def pause_watch(conn, session_id: int, *, source="manual_conversation") -> WatchSession:
    return _set_status(conn, session_id, "paused", "paused", source=source)


def resume_watch(conn, session_id: int, *, source="manual_conversation") -> WatchSession:
    return _set_status(conn, session_id, "watching", "resumed", source=source)


def complete_watch(conn, session_id: int, *, occurred_at=None, rating: int | None = None,
                    notes: str | None = None, source="manual_conversation") -> WatchSession:
    rated_at = occurred_at if rating is not None else None
    return _set_status(conn, session_id, "watched", "completed", occurred_at=occurred_at,
                        source=source, notes=notes, rating=rating, rated_at=rated_at)


def abandon_watch(conn, session_id: int, *, occurred_at=None, notes: str | None = None,
                   source="manual_conversation") -> WatchSession:
    return _set_status(conn, session_id, "abandoned", "abandoned", occurred_at=occurred_at,
                        source=source, notes=notes)


def correct_watch_event(conn, event_id: int, correction: str, *, source="manual_conversation") -> None:
    """Never mutates or deletes the original event -- appends a new
    'corrected' event referencing it, so history is never lost."""
    cur = conn.cursor()
    cur.execute("SELECT session_id, user_id, tconst FROM personal.watch_events WHERE event_id = %s", (event_id,))
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"No watch event with id {event_id}")
    session_id, user_id, tconst = row
    _insert_event(
        cur, session_id=session_id, user_id=user_id, tconst=tconst, event_type="corrected",
        occurred_at=None, source=source, metadata={"corrects_event_id": event_id, "correction": correction},
    )
    conn.commit()

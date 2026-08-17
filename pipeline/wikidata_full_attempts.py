"""
pipeline/wikidata_full_attempts.py — durable attempt-state for the FULL
Wikidata title pass (`enrich.enrich_title_wikidata`: genres, awards,
review scores, assessments, themes).

Deliberately a SEPARATE table from `pipeline.wikidata_attempts`'s
`title_wikidata_attempts` (the semantic-only genre-pilot table, already
installed in production with 2,210 real rows) rather than an extension of
it — changing that table's primary key or status vocabulary to also cover
the full-pass profile would require recreating an already-production-
installed table, a materially riskier operation than adding a new sibling
table. The two are independent identity spaces; a title's full-pass state
here says nothing about its semantic-only genre-pilot state and vice
versa.

Same rationale as `pipeline.wikidata_attempts` for why this is NOT part
of `db_migrations._MIGRATIONS`: production `schema_version` must stay at
6 until a controller explicitly authorizes installing this. Call
`apply_wikidata_full_attempts_schema` explicitly.

Why `title_wikidata_genres` row-presence alone is insufficient here (the
gap this table closes): a title can legitimately have zero P136 genre
claims but real awards/review-scores/themes/assessments — the old
heuristic ("has a title_wikidata_genres row") would never mark such a
title done, causing infinite re-fetching on every bulk resume."""
from __future__ import annotations

import sqlite3

WD_FULL_SUCCESS_WITH_DATA = "full_success_with_data"
WD_FULL_SUCCESS_EMPTY = "full_success_empty"
WD_FULL_NOT_APPLICABLE = "not_applicable"

_VALID_STATUSES = (WD_FULL_SUCCESS_WITH_DATA, WD_FULL_SUCCESS_EMPTY, WD_FULL_NOT_APPLICABLE)


def table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_wikidata_full_attempts'"
    ).fetchone() is not None


def apply_wikidata_full_attempts_schema(conn: sqlite3.Connection) -> None:
    """PROPOSED schema — see module docstring. One row per tconst holds
    its LATEST full-pass attempt state (not a history log)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_wikidata_full_attempts (
            tconst       TEXT PRIMARY KEY,
            status       TEXT NOT NULL,
            attempted_at TEXT,
            completed_at TEXT,
            reason       TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wikidata_full_attempts_status "
        "ON title_wikidata_full_attempts(status)"
    )


def record_attempt(
    conn: sqlite3.Connection,
    tconst: str,
    status: str,
    *,
    attempted_at: str | None = None,
    completed_at: str | None = None,
    reason: str | None = None,
) -> None:
    """Upsert the latest full-pass attempt state for one title. Raises on
    an unrecognized status rather than silently persisting garbage.
    Deliberately no SOURCE_FAILURE status — a failed attempt writes
    nothing at all here (same "absence means retryable" convention as
    `tmdb_attempt_state`), so a bulk resume automatically retries it
    without needing a distinct persisted-failure state."""
    if status not in _VALID_STATUSES:
        raise ValueError(f"invalid Wikidata full-attempt status: {status!r}")
    conn.execute(
        """INSERT INTO title_wikidata_full_attempts
               (tconst, status, attempted_at, completed_at, reason)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(tconst) DO UPDATE SET
               status=excluded.status,
               attempted_at=excluded.attempted_at,
               completed_at=excluded.completed_at,
               reason=excluded.reason
        """,
        (tconst, status, attempted_at, completed_at, reason),
    )


WD_FULL_NOT_ATTEMPTED = "not_attempted"


def full_attempt_state(conn: sqlite3.Connection, tconst: str) -> str:
    """Read-only. Returns WD_FULL_NOT_ATTEMPTED both when the table
    doesn't exist yet and when no row exists for this tconst — absence
    is always safely retryable, whether from a genuine first attempt or
    a prior source failure that intentionally wrote nothing."""
    if not table_exists(conn):
        return WD_FULL_NOT_ATTEMPTED
    row = conn.execute(
        "SELECT status FROM title_wikidata_full_attempts WHERE tconst = ?", (tconst,)
    ).fetchone()
    return row[0] if row else WD_FULL_NOT_ATTEMPTED

"""
pipeline/cinemorgue_attempts.py — durable title-level attempt-state for
Cinemorgue enrichment.

`cinemorgue_scraped` (pipeline/cinemorgue.py) already tracks which WIKI
PAGES have been scraped (`page_name TEXT PRIMARY KEY`) — it cannot
represent "this TITLE was searched and no Cinemorgue page exists for it"
at all, since a no-match title has no page_name to key a row off of.
Inspected per Batch 2 §19 and confirmed NOT cleanly reusable/extensible
for title-level no-match state (the key itself is the wrong shape); this
is a new, minimal, title-keyed sibling table rather than a `page_name`
schema change.

DELIBERATELY NOT part of `db_migrations._MIGRATIONS` — same rationale as
the other attempt-state modules. Call `apply_cinemorgue_attempts_schema`
explicitly."""
from __future__ import annotations

import sqlite3

CINEMORGUE_MATCHED = "matched"
CINEMORGUE_NO_MATCH = "no_match"

_VALID_STATUSES = (CINEMORGUE_MATCHED, CINEMORGUE_NO_MATCH)

CINEMORGUE_NOT_ATTEMPTED = "not_attempted"


def table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_cinemorgue_attempts'"
    ).fetchone() is not None


def apply_cinemorgue_attempts_schema(conn: sqlite3.Connection) -> None:
    """PROPOSED schema — see module docstring."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_cinemorgue_attempts (
            tconst       TEXT PRIMARY KEY,
            status       TEXT NOT NULL,
            attempted_at TEXT,
            completed_at TEXT,
            reason       TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cinemorgue_attempts_status "
        "ON title_cinemorgue_attempts(status)"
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
    """Upsert the latest Cinemorgue attempt state for one title. No
    persisted SOURCE_FAILURE status — a failed/inconclusive attempt
    writes nothing here (absence == retryable)."""
    if status not in _VALID_STATUSES:
        raise ValueError(f"invalid Cinemorgue attempt status: {status!r}")
    conn.execute(
        """INSERT INTO title_cinemorgue_attempts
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


def attempt_state(conn: sqlite3.Connection, tconst: str) -> str:
    """Read-only. Returns CINEMORGUE_NOT_ATTEMPTED both when the table
    doesn't exist yet and when no row exists for this tconst."""
    if not table_exists(conn):
        return CINEMORGUE_NOT_ATTEMPTED
    row = conn.execute(
        "SELECT status FROM title_cinemorgue_attempts WHERE tconst = ?", (tconst,)
    ).fetchone()
    return row[0] if row else CINEMORGUE_NOT_ATTEMPTED

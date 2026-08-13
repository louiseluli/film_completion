"""
pipeline/wikidata_attempts.py — R4-2C.3A.3B: minimal attempt-state
provenance for Wikidata genre enrichment.

`title_wikidata_genres` row-absence alone cannot distinguish "never
looked up" from "looked up, entity found, zero P136 genre claims" from
"lookup failed" — a real gap for a resumable bulk job (it must not
treat "genuinely has no genres" the same as "worth retrying"). This
module adds a narrow, latest-state-only table to close that gap.

DELIBERATELY NOT part of `db_migrations._MIGRATIONS`/`apply_migrations()`
— same pattern as `db_migrations.apply_feature_store_schema` (see its
docstring for the rationale): production `schema_version` must stay at
6 until a controller explicitly authorizes installing this. Call
`apply_wikidata_attempts_schema` explicitly; in this batch that is only
ever done against test/scratch databases.
"""
from __future__ import annotations

import sqlite3

WD_NOT_ATTEMPTED = "not_attempted"
WD_SUCCESS_WITH_GENRES = "success_with_genres"
WD_SUCCESS_NO_GENRES = "success_no_genres"
WD_FAILED = "failed"

_VALID_STATUSES = (WD_SUCCESS_WITH_GENRES, WD_SUCCESS_NO_GENRES, WD_FAILED)


def table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_wikidata_attempts'"
    ).fetchone() is not None


def apply_wikidata_attempts_schema(conn: sqlite3.Connection) -> None:
    """PROPOSED schema — see module docstring. One row per tconst holds
    its LATEST attempt state, not a full history log (this is a
    personal/local app, not an audit system) — a fresh attempt
    overwrites the previous row via `record_attempt`'s upsert."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_wikidata_attempts (
            tconst       TEXT PRIMARY KEY,
            status       TEXT NOT NULL,
            attempted_at TEXT,
            completed_at TEXT,
            reason       TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wikidata_attempts_status "
        "ON title_wikidata_attempts(status)"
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
    """Upsert the latest attempt state for one title. Raises on an
    unrecognized status rather than silently persisting garbage that a
    future planner would then also silently mis-skip or mis-retry."""
    if status not in _VALID_STATUSES:
        raise ValueError(f"invalid Wikidata attempt status: {status!r}")
    conn.execute(
        """INSERT INTO title_wikidata_attempts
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
    """Read-only, raw table state — does NOT consider
    `title_wikidata_genres` evidence. Returns `WD_NOT_ATTEMPTED` both
    when the table itself doesn't exist yet (production today) and
    when no row exists for this tconst. Planners should use
    `effective_attempt_state` below instead — this function is kept
    for direct table inspection / the backfill's own bookkeeping."""
    if not table_exists(conn):
        return WD_NOT_ATTEMPTED
    row = conn.execute(
        "SELECT status FROM title_wikidata_attempts WHERE tconst = ?", (tconst,)
    ).fetchone()
    return row[0] if row else WD_NOT_ATTEMPTED


class WikidataAttemptInconsistencyError(Exception):
    """Raised by `effective_attempt_state` when the durable attempts
    table's recorded status contradicts the actual
    `title_wikidata_genres` rows for the same tconst in a way that
    can't legitimately happen (e.g. SUCCESS_NO_GENRES recorded but
    genre rows exist). Fail closed rather than silently trusting one
    source over the other — a resumable bulk job must never plan work
    (or skip work) based on state it cannot reconcile.

    NOT raised for FAILED + existing genre rows — see
    `effective_attempt_state`'s docstring: FAILED is a LATEST-ATTEMPT
    outcome, not a claim about previously-persisted source evidence. A
    title can legitimately have real genre rows from an earlier
    successful lookup, then a later explicit retry that failed
    (network error, rate limit, ...) without those rows ever being
    deleted — the attempts table only ever holds one row per tconst
    (R4-2C.1's design: latest state, not a history log), so a failed
    retry's row does not and must not imply the prior source data was
    invalidated."""


def _genre_row_count(conn: sqlite3.Connection, tconst: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst = ?", (tconst,)
    ).fetchone()[0]


def effective_attempt_state(conn: sqlite3.Connection, tconst: str) -> str:
    """R4-2C.3A.3B correction: the state a planner should actually use.

    `title_wikidata_genres` rows are real historical evidence that
    predates and outlives `title_wikidata_attempts` — a title with
    >=1 such row was demonstrably, successfully looked up with
    genres found, whether or not the newer attempts table has been
    installed yet or has a row for it. That evidence must never be
    discarded merely because the durable table is absent.

    PRE-MIGRATION (table absent) or no attempts row for this tconst:
        >=1 genre row -> WD_SUCCESS_WITH_GENRES (inferred, grounded —
                          genre rows can only prove a *successful*
                          acquisition; they can never prove
                          WD_SUCCESS_NO_GENRES or WD_FAILED, so neither
                          is ever inferred)
        0 genre rows  -> WD_NOT_ATTEMPTED (absence alone is genuinely
                          ambiguous among not-attempted/failed/success-
                          no-genres — only the unambiguous "definitely
                          not attempted" case is claimed)

    POST-MIGRATION (attempts row present): that durable status is
    authoritative. Hard consistency invariants (contradiction ->
    `WikidataAttemptInconsistencyError`, never silently picking a
    side):
        SUCCESS_WITH_GENRES requires >=1 real genre row — a claimed
            success-with-genres that has none is a genuine contradiction.
        SUCCESS_NO_GENRES requires exactly 0 real genre rows — a
            claimed empty result that actually has rows is a genuine
            contradiction.
        FAILED is UNCONSTRAINED by genre-row count. FAILED describes
            only the latest attempt's outcome, not a claim about
            previously-persisted source evidence — a title can
            legitimately carry real genre rows from an earlier
            successful lookup and then a later failed retry, and the
            old rows must never be treated as invalidated by that.
    """
    genre_count = _genre_row_count(conn, tconst)

    if not table_exists(conn):
        return WD_SUCCESS_WITH_GENRES if genre_count > 0 else WD_NOT_ATTEMPTED

    row = conn.execute(
        "SELECT status FROM title_wikidata_attempts WHERE tconst = ?", (tconst,)
    ).fetchone()
    if row is None:
        return WD_SUCCESS_WITH_GENRES if genre_count > 0 else WD_NOT_ATTEMPTED

    status = row[0]
    if status == WD_SUCCESS_WITH_GENRES and genre_count == 0:
        raise WikidataAttemptInconsistencyError(
            f"{tconst}: attempt table says {WD_SUCCESS_WITH_GENRES!r} but 0 "
            f"title_wikidata_genres rows exist"
        )
    if status == WD_SUCCESS_NO_GENRES and genre_count != 0:
        raise WikidataAttemptInconsistencyError(
            f"{tconst}: attempt table says {WD_SUCCESS_NO_GENRES!r} but "
            f"{genre_count} title_wikidata_genres rows exist"
        )
    # WD_FAILED: deliberately no consistency check — see docstring.
    return status


def backfill_from_existing_genres(conn: sqlite3.Connection) -> int:
    """For titles that already have >=1 `title_wikidata_genres` row
    (real data that predates this attempt-state table), backfill
    `WD_SUCCESS_WITH_GENRES` — the only state existing rows can
    honestly support. Never infers `WD_SUCCESS_NO_GENRES` or
    `WD_NOT_ATTEMPTED` from absence (both would be fabricated claims
    about titles this function has no evidence for), and never invents
    a historical `attempted_at`/`completed_at` timestamp — both stay
    NULL, with `reason` recording that this row is migration-derived.
    Idempotent: only touches tconsts not already present in
    `title_wikidata_attempts`, safe to re-run. Returns the number of
    rows backfilled."""
    rows = conn.execute(
        """SELECT DISTINCT tconst FROM title_wikidata_genres
           WHERE tconst NOT IN (SELECT tconst FROM title_wikidata_attempts)"""
    ).fetchall()
    for r in rows:
        conn.execute(
            "INSERT INTO title_wikidata_attempts "
            "(tconst, status, attempted_at, completed_at, reason) "
            "VALUES (?, ?, NULL, NULL, ?)",
            (r[0], WD_SUCCESS_WITH_GENRES, "backfilled from pre-existing title_wikidata_genres rows"),
        )
    return len(rows)

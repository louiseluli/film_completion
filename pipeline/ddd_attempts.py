"""
pipeline/ddd_attempts.py — durable attempt-state for the standalone
DoesTheDogDie title enrichment path (`enrich.enrich_title_ddd`).

Closes a real gap in the pre-existing (still unchanged, still used by the
manual "🔄 Fetch metadata" single-title UX) `enrich_title()` DDD block:
that code cannot tell "genuinely matched, zero usable topics" apart from
"genuinely not found" apart from "the search/fetch itself failed" — and
worse, it deletes any existing `title_triggers` rows unconditionally
before even knowing which of those three happened. `enrich_title_ddd`
(pipeline/enrich.py) and `ddd_lookup_by_imdb` (pipeline/enrich.py) fix
this for the new bulk-safe path; this module is their durable-state
counterpart, same pattern as `pipeline.wikidata_attempts`.

DELIBERATELY NOT part of `db_migrations._MIGRATIONS` — same rationale as
`pipeline.wikidata_attempts`/`pipeline.wikidata_full_attempts`. Call
`apply_ddd_attempts_schema` explicitly."""
from __future__ import annotations

import sqlite3

DDD_MATCHED = "matched"
DDD_NO_MATCH = "no_match"

_VALID_STATUSES = (DDD_MATCHED, DDD_NO_MATCH)

DDD_NOT_ATTEMPTED = "not_attempted"


def table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_ddd_attempts'"
    ).fetchone() is not None


def apply_ddd_attempts_schema(conn: sqlite3.Connection) -> None:
    """PROPOSED schema — see module docstring."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_ddd_attempts (
            tconst       TEXT PRIMARY KEY,
            status       TEXT NOT NULL,
            attempted_at TEXT,
            completed_at TEXT,
            reason       TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ddd_attempts_status ON title_ddd_attempts(status)"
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
    """Upsert the latest DDD attempt state for one title. No persisted
    SOURCE_FAILURE status — a failed attempt writes nothing here, so a
    bulk resume retries it automatically (absence == retryable)."""
    if status not in _VALID_STATUSES:
        raise ValueError(f"invalid DDD attempt status: {status!r}")
    conn.execute(
        """INSERT INTO title_ddd_attempts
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
    """Read-only. Returns DDD_NOT_ATTEMPTED both when the table doesn't
    exist yet and when no row exists for this tconst."""
    if not table_exists(conn):
        return DDD_NOT_ATTEMPTED
    row = conn.execute(
        "SELECT status FROM title_ddd_attempts WHERE tconst = ?", (tconst,)
    ).fetchone()
    return row[0] if row else DDD_NOT_ATTEMPTED


def reconcile_legacy_ddd_matches(
    conn: sqlite3.Connection, tconsts: list[str] | None = None,
) -> list[str]:
    """Batch 10B: a title with >=1 `title_triggers` row and NO
    `title_ddd_attempts` row predates this table's existence — its
    trigger rows are DDD-native evidence that DDD was already
    successfully matched for that title (by either DDD writer:
    `enrich.persist_title_ddd_result` or the older single-title
    `enrich.enrich_title` DDD block; `title_triggers` has no other
    writer in this codebase). Recording that evidence as a durable
    DDD_MATCHED attempt is migration, not fabrication, and closes the
    exact gap that made a fresh DDD_NO_MATCH result destroy real
    historical signal (see scratchpad/full_catalog_enrichment/
    batch_10/legacy_ddd_safety.json) — once migrated, `ddd_state()`
    reports 'matched' and the bulk runner's own resume-safety filter
    (`pipeline.full_catalog_acquisition.ddd_unattempted`) skips the
    title with zero network calls, exactly like any other already-
    matched title.

    Idempotent by construction: only titles with NO existing attempt
    row are ever touched (the same `record_attempt` upsert this module
    already uses elsewhere, called only for the not-yet-attempted
    subset), so a second call finds nothing left to migrate. Never
    touches `title_triggers` itself — network-free, DB-only, one
    transaction for the whole call (rolled back as a unit on any
    exception, since there is no per-title network step to make partial
    progress worth preserving).

    `tconsts`, if given, scopes the migration to just that set (e.g. a
    single wave's cohort); `None` scopes it to the entire catalog.
    Returns the sorted list of tconsts actually migrated (empty if none
    needed it)."""
    if tconsts is not None:
        placeholders = ",".join("?" * len(tconsts))
        scope_clause = f"AND t.tconst IN ({placeholders})"
        params: tuple = tuple(tconsts)
    else:
        scope_clause = ""
        params = ()

    rows = conn.execute(
        f"""
        SELECT DISTINCT t.tconst FROM title_triggers t
        LEFT JOIN title_ddd_attempts a ON a.tconst = t.tconst
        WHERE a.tconst IS NULL {scope_clause}
        """,
        params,
    ).fetchall()
    to_migrate = sorted(r[0] for r in rows)
    if not to_migrate:
        return []

    try:
        for tconst in to_migrate:
            record_attempt(conn, tconst, DDD_MATCHED, reason="legacy_trigger_evidence_migration")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return to_migrate

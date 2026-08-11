"""
db_migrations.py — Versioned, idempotent database schema migrations.

Each migration is a function that takes a connection and applies changes.
Migrations are tracked in the `schema_version` table and never re-applied.

Usage:
    from db_migrations import apply_migrations
    apply_migrations(conn)
"""
from __future__ import annotations

import logging
import sqlite3

log = logging.getLogger(__name__)


def _get_current_version(conn: sqlite3.Connection) -> int:
    """Return the current schema version, creating the tracking table if needed."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            applied_at TEXT DEFAULT (datetime('now'))
        )
    """)
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def _record_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))


def _safe_add_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    col_type: str,
    default: str | None = None,
) -> None:
    """Add a column if it doesn't already exist (idempotent)."""
    default_clause = f" DEFAULT {default}" if default is not None else ""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}{default_clause}")
    except sqlite3.OperationalError:
        pass  # column already exists


# ── Migration functions ──────────────────────────────────

def _migrate_v2(conn: sqlite3.Connection) -> None:
    """v2: Add user annotation tables, feature columns, watched_at, and movie search support."""

    # User tags — free-form labels on titles
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            tag TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(tconst, tag)
        )
    """)

    # User notes — free-text notes on titles
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_notes (
            tconst TEXT PRIMARY KEY,
            note TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)

    # Taste clusters — K-Means centroids
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_taste_clusters (
            cluster_id INTEGER PRIMARY KEY,
            label TEXT,
            centroid BLOB,
            built_at TEXT DEFAULT (datetime('now'))
        )
    """)

    # Taste cluster assignments — which cluster each watched title belongs to
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_taste_assignments (
            tconst TEXT PRIMARY KEY,
            cluster_id INTEGER NOT NULL,
            distance REAL,
            FOREIGN KEY (cluster_id) REFERENCES user_taste_clusters(cluster_id)
        )
    """)

    # Feature metadata — persist TF-IDF vocabularies, model versions, etc.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feature_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    # Movie search — natural language description search index
    conn.execute("""
        CREATE TABLE IF NOT EXISTS movie_search_index (
            tconst TEXT PRIMARY KEY,
            search_text TEXT NOT NULL,
            search_embedding BLOB
        )
    """)

    # New feature columns on title_features
    _safe_add_column(conn, "title_features", "mood_vector", "BLOB")
    _safe_add_column(conn, "title_features", "quality_vector", "BLOB")
    _safe_add_column(conn, "title_features", "nn_embedding", "BLOB")
    _safe_add_column(conn, "title_features", "watch2vec", "BLOB")

    log.info("Migration v2 applied: user tables, feature columns, search index")


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """v3: Normalized title_genres junction table for indexed genre filtering.

    /api/discover filtered genres via `titles.genres LIKE '%X%'` — a
    leading-wildcard LIKE that can never use an index, forcing a
    string-scan over every candidate row. Confirmed live: baseline ~0.7s,
    spiking to several seconds under concurrent write load from background
    enrichment jobs, reading as a "dead" frontend. A normalized
    (tconst, genre) table with an index on genre lets the same filter run
    as an indexed EXISTS lookup instead.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_genres (
            tconst TEXT NOT NULL,
            genre  TEXT NOT NULL,
            PRIMARY KEY (tconst, genre)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_title_genres_genre ON title_genres(genre)")

    log.info("Backfilling title_genres from titles.genres (one-time)...")
    conn.execute("""
        INSERT OR IGNORE INTO title_genres (tconst, genre)
        SELECT tconst, value
        FROM titles, json_each('["' || REPLACE(genres, ',', '","') || '"]')
        WHERE genres IS NOT NULL AND genres != '' AND genres != '\\N'
    """)
    count = conn.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0]
    log.info("Migration v3 applied: title_genres backfilled with %d rows", count)


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """v4: Drop titles.watched_at — dead column, never populated.

    It was meant to hold a per-title "date watched", fed from IMDb's "Date
    Rated" CSV export column via parse_user_csv.import_watch_dates(), but
    that function was never actually called anywhere. Confirmed by the
    user it should be removed rather than fixed: their watch history spans
    a lifetime, while IMDb's "Date Rated" only reflects recent rating
    activity — so even a working import would only be accurate for a
    fraction of titles. isWatched remains the real, correctly-populated
    watched flag used throughout the app.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(titles)").fetchall()}
    if "watched_at" in cols:
        conn.execute("ALTER TABLE titles DROP COLUMN watched_at")
        log.info("Migration v4 applied: dropped titles.watched_at")
    else:
        log.info("Migration v4 applied: titles.watched_at already absent")


def _migrate_v5(conn: sqlite3.Connection) -> None:
    """v5: FTS5 index for person search.

    /api/search/person always fell back to a LIKE-based scan over the
    full persons table (13M+ rows) because persons_fts was referenced by
    server.py's search endpoint but never actually created anywhere —
    confirmed live: the table didn't exist, so the try/except fallback
    silently carried the whole search feature on every request.
    """
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS persons_fts USING fts5(
            nconst UNINDEXED, primaryName
        )
    """)
    log.info("Populating persons_fts (one-time)...")
    conn.execute("""
        INSERT INTO persons_fts (nconst, primaryName)
        SELECT nconst, primaryName FROM persons
        WHERE primaryName IS NOT NULL AND primaryName != ''
    """)
    count = conn.execute("SELECT COUNT(*) FROM persons_fts").fetchone()[0]
    log.info("Migration v5 applied: persons_fts populated with %d rows", count)


def _migrate_v6(conn: sqlite3.Connection) -> None:
    """v6: Supplemental credit provenance layer (Part 2 Repair R3-1).

    `principals` is IMDb-source-only in principle, but
    complete_person_filmography() (pipeline/enrich.py) had been inserting
    TMDB-derived rows directly into it — confirmed live: 203 rows across
    201 titles and 11 people as of this migration, none of them IMDb
    canonical data. This creates a separate, honestly-provenanced table
    for such facts instead, and a view that lets product consumers see
    IMDb-canonical + supplemental credits together without conflating
    where each one came from.

    No false uniqueness constraint is imposed: real IMDb `principals`
    data confirmed live to contain multiple legitimate rows for the same
    (tconst, nconst) — e.g. someone who both wrote and produced a film —
    and even the same (tconst, nconst, category) — e.g. one actor
    credited as two different characters in one film, distinguished only
    by IMDb's own `ordering`. A schema-level UNIQUE(tconst, nconst, ...)
    here would permanently encode today's completion-writer's incidental
    one-credit-per-title behavior as if it were a true structural
    property of what a "credit" is. The table's row identity is its
    surrogate `id`; duplicate prevention is an application-level concern
    for whichever writer is inserting, not a schema-level constraint.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_supplemental_credits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            nconst TEXT NOT NULL,
            category TEXT NOT NULL,
            job TEXT,
            characters TEXT,
            source TEXT NOT NULL,
            source_title_id TEXT,
            source_credit_id TEXT,
            source_order INTEGER,
            origin TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_supp_credits_nconst "
        "ON title_supplemental_credits(nconst)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_supp_credits_tconst "
        "ON title_supplemental_credits(tconst)"
    )

    # Canonical (IMDb) branch first, supplemental branch second, UNION ALL
    # (not UNION — no incidental whole-row deduplication). A supplemental
    # row is suppressed only when principals already has a row for the
    # exact same (tconst, nconst, category) — canonical wins on overlap,
    # unconditionally, never merged field-by-field with the supplemental
    # row. `ordering` is IMDb-specific and deliberately NULL on the
    # supplemental side — source_order (a different, source-native value)
    # is exposed instead of pretending to be IMDb ordering.
    conn.execute("""
        CREATE VIEW IF NOT EXISTS effective_principals AS
        SELECT
            p.tconst,
            p.nconst,
            p.ordering,
            p.category,
            p.job,
            p.characters,
            'imdb' AS credit_source,
            NULL AS source_title_id,
            NULL AS source_credit_id,
            NULL AS source_order
        FROM principals p
        UNION ALL
        SELECT
            sc.tconst,
            sc.nconst,
            NULL AS ordering,
            sc.category,
            sc.job,
            sc.characters,
            sc.source AS credit_source,
            sc.source_title_id,
            sc.source_credit_id,
            sc.source_order
        FROM title_supplemental_credits sc
        WHERE NOT EXISTS (
            SELECT 1 FROM principals p2
            WHERE p2.tconst = sc.tconst
              AND p2.nconst = sc.nconst
              AND p2.category = sc.category
        )
    """)
    log.info("Migration v6 applied: title_supplemental_credits + effective_principals view")


def apply_feature_store_schema(conn: sqlite3.Connection) -> None:
    """Feature-build manifest/version tracking schema (R4-2A, PROPOSED).

    R4-1/R4-1B (docs/CONTROLLER_HANDOFF.md) found the live feature store
    to be a single unmanifested 2026-08-09 build with no persisted
    version/vocabulary/dimension identity, and found that a plain
    non-force `build_features.py` run could mutate `feature_metadata`
    and insert dimensionally-incompatible rows before any safety check
    ran. `feature_builds` gives every build attempt a fingerprinted
    contract and an explicit lifecycle (BUILDING/COMPLETE/FAILED/ACTIVE/
    RETIRED); `pipeline/feature_manifest.py`'s compatibility gate reads
    it before any writer executes. `AT MOST ONE row may be ACTIVE at a
    time` is enforced by the partial unique index below, not just by
    application convention.

    DELIBERATELY NOT part of `_MIGRATIONS`/`apply_migrations()` (R4-2A.1
    controller closure gate): the authoritative production schema_version
    chain must stay at v6 and must not silently advance the next time
    anything that calls `apply_migrations()` (server startup,
    `build_features.py::_ensure_schema`, `repair_supplemental_credits.py`)
    runs — see `TestApplyMigrationsDoesNotAutoApplyFeatureStoreSchema` in
    tests/test_db_migrations.py for the regression proof. This function
    must be called explicitly (currently: only by tests, against
    temporary/scratch databases). A future controller-authorized
    migration batch decides the real version number and registers it in
    `_MIGRATIONS` — do not assume it will be "7" when that happens.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feature_builds (
            build_id      TEXT PRIMARY KEY,
            status        TEXT NOT NULL,
            manifest_json TEXT NOT NULL,
            fingerprint   TEXT NOT NULL,
            target_table  TEXT NOT NULL,
            created_at    TEXT NOT NULL DEFAULT (datetime('now')),
            completed_at  TEXT,
            row_count     INTEGER
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_feature_builds_fingerprint "
        "ON feature_builds(fingerprint)"
    )
    # At most one ACTIVE build at a time: a partial unique index on a
    # constant-valued column among matching rows enforces "no second row
    # with status='ACTIVE' may exist", which is exactly the invariant
    # get_active_manifest()/check_build_compatibility() depend on.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_feature_builds_one_active "
        "ON feature_builds(status) WHERE status = 'ACTIVE'"
    )
    # R4-2C.1A: at most one BUILDING generation at a time, DB-enforced —
    # a check-then-insert convention in application code is inherently
    # racy across processes; a partial unique index makes two concurrent
    # shadow builds (or a shadow build racing a legacy/other build)
    # impossible at the SQLite layer itself, not merely discouraged by
    # convention. A crashed/stale BUILDING row deliberately blocks
    # future builds rather than being auto-reclaimed — explicit
    # stale-build recovery is R4-2C.2 design work, not silently done here.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_feature_builds_one_building "
        "ON feature_builds(status) WHERE status = 'BUILDING'"
    )
    # R4-2C.1A: failure_reason persists WHY a build failed (source
    # drift, validation failure, ...) — previously only held in-memory
    # in the orchestrator's return value and lost once the process exited.
    _safe_add_column(conn, "feature_builds", "failure_reason", "TEXT")

    # Taste-cluster dependency tracking: which feature-build contract the
    # stored clusters were computed against, so a future feature-contract
    # change can mark existing clusters STALE/INCOMPATIBLE instead of a
    # new build silently implying old cluster assignments remain valid
    # (R4-1B found the current clusters already incompatible with the
    # live feature contract with no mechanism to detect that automatically).
    _safe_add_column(conn, "user_taste_clusters", "feature_build_fingerprint", "TEXT")

    log.info("Feature-store schema applied (PROPOSED, not yet a registered "
             "migration): feature_builds manifest tracking, "
             "user_taste_clusters.feature_build_fingerprint")


# ── Migration registry ───────────────────────────────────
#
# NOTE: apply_feature_store_schema() (above) is intentionally NOT
# registered here — see its docstring. The authoritative production
# schema stays at v6 until a controller explicitly authorizes registering
# it as a real migration.

_MIGRATIONS = {
    2: _migrate_v2,
    3: _migrate_v3,
    4: _migrate_v4,
    5: _migrate_v5,
    6: _migrate_v6,
}


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply all pending migrations in order."""
    current = _get_current_version(conn)
    applied = 0

    for version in sorted(_MIGRATIONS.keys()):
        if version > current:
            log.info("Applying migration v%d ...", version)
            _MIGRATIONS[version](conn)
            _record_version(conn, version)
            applied += 1

    if applied:
        conn.commit()
        log.info("Applied %d migration(s). Schema now at v%d", applied, max(_MIGRATIONS.keys()))
    else:
        log.debug("Schema up to date at v%d", current)

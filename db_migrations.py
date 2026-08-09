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


# ── Migration registry ───────────────────────────────────

_MIGRATIONS = {
    2: _migrate_v2,
    3: _migrate_v3,
    4: _migrate_v4,
    5: _migrate_v5,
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

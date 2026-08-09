"""Tests for db_migrations.py."""

from __future__ import annotations

import sqlite3

from db_migrations import apply_migrations


class TestMigrateV4DropsWatchedAt:
    """Regression coverage for: titles.watched_at was a dead column — added
    in v2 but never actually populated by any code path (its only writer,
    parse_user_csv.import_watch_dates, was never called). The user
    confirmed it should be dropped rather than fixed: their watch history
    spans a lifetime, while IMDb's "Date Rated" export only reflects
    recent rating activity, so even a working import would be inaccurate
    for most titles. isWatched remains the real watched flag."""

    def test_drops_watched_at_from_pre_v4_database(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY,
                primaryTitle TEXT,
                genres TEXT,
                isWatched INTEGER DEFAULT 0,
                watched_at TEXT
            )
        """)
        conn.commit()

        apply_migrations(conn)

        cols = {row[1] for row in conn.execute("PRAGMA table_info(titles)").fetchall()}
        assert "watched_at" not in cols
        assert "isWatched" in cols

    def test_idempotent_when_watched_at_already_absent(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY,
                primaryTitle TEXT,
                genres TEXT,
                isWatched INTEGER DEFAULT 0
            )
        """)
        conn.commit()

        apply_migrations(conn)  # must not raise
        apply_migrations(conn)  # re-running must also not raise

        cols = {row[1] for row in conn.execute("PRAGMA table_info(titles)").fetchall()}
        assert "watched_at" not in cols

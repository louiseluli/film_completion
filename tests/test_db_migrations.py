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
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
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
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()

        apply_migrations(conn)  # must not raise
        apply_migrations(conn)  # re-running must also not raise

        cols = {row[1] for row in conn.execute("PRAGMA table_info(titles)").fetchall()}
        assert "watched_at" not in cols


class TestMigrateV5BuildsPersonsFts:
    """Regression coverage for: /api/search/person's FTS5 query referenced
    a persons_fts virtual table that was never created anywhere — the
    endpoint always hit the OperationalError fallback and searched with
    LIKE over the full persons table (13M+ rows) on every request."""

    def _make_conn_with_persons(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, primaryTitle TEXT, genres TEXT,
                isWatched INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE persons (
                nconst TEXT PRIMARY KEY, primaryName TEXT,
                birthYear INTEGER, deathYear INTEGER, primaryProfession TEXT
            )
        """)
        conn.execute(
            "INSERT INTO persons VALUES (?, ?, ?, ?, ?)",
            ("nm0000001", "Kate Winslet", 1975, None, "actress"),
        )
        conn.execute(
            "INSERT INTO persons VALUES (?, ?, ?, ?, ?)",
            ("nm0000002", "Kate Bush", 1958, None, "singer"),
        )
        conn.commit()
        return conn

    def test_creates_and_populates_persons_fts(self):
        conn = self._make_conn_with_persons()
        apply_migrations(conn)

        count = conn.execute("SELECT COUNT(*) FROM persons_fts").fetchone()[0]
        assert count == 2

    def test_fts_match_finds_expected_person(self):
        conn = self._make_conn_with_persons()
        apply_migrations(conn)

        rows = conn.execute(
            """SELECT p.nconst FROM persons_fts fts
               JOIN persons p ON p.nconst = fts.nconst
               WHERE persons_fts MATCH ?""",
            ("Winslet",),
        ).fetchall()
        assert [r["nconst"] for r in rows] == ["nm0000001"]

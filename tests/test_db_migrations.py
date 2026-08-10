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


class TestMigrateV6SupplementalCredits:
    """Regression coverage for: complete_person_filmography() inserted
    TMDB-derived rows directly into the IMDb-canonical `principals` table
    — confirmed live: 203 rows across 201 titles and 11 people (Part 2
    Repair R3-1A audit). v6 adds a separate, honestly-provenanced table
    and a view exposing canonical + non-shadowed supplemental credits
    together, without a false uniqueness constraint (real IMDb data
    confirmed to contain multiple legitimate (tconst,nconst) and even
    (tconst,nconst,category) rows for one person/title)."""

    def _make_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE principals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, nconst TEXT NOT NULL,
                ordering INTEGER, category TEXT, job TEXT, characters TEXT
            )
        """)
        conn.execute("CREATE INDEX idx_principals_nc ON principals(nconst)")
        conn.execute("CREATE INDEX idx_principals_tc ON principals(tconst)")
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()
        return conn

    def _supp_insert(self, conn, **kw):
        defaults = {
            "tconst": "tt0001", "nconst": "nm0001", "category": "actor",
            "job": None, "characters": None, "source": "tmdb",
            "source_title_id": None, "source_credit_id": None, "source_order": None,
            "origin": "test", "recorded_at": "2026-01-01T00:00:00Z",
        }
        defaults.update(kw)
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES (:tconst,:nconst,:category,:job,:characters,:source,
                       :source_title_id,:source_credit_id,:source_order,
                       :origin,:recorded_at)""",
            defaults,
        )

    def test_v5_to_v6_creates_supplemental_table(self):
        conn = self._make_conn()
        apply_migrations(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(title_supplemental_credits)")}
        assert cols == {
            "id", "tconst", "nconst", "category", "job", "characters",
            "source", "source_title_id", "source_credit_id", "source_order",
            "origin", "recorded_at",
        }

    def test_nconst_index_exists(self):
        conn = self._make_conn()
        apply_migrations(conn)
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(title_supplemental_credits)")}
        assert "idx_supp_credits_nconst" in indexes

    def test_tconst_index_exists(self):
        conn = self._make_conn()
        apply_migrations(conn)
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(title_supplemental_credits)")}
        assert "idx_supp_credits_tconst" in indexes

    def test_effective_principals_view_exists(self):
        conn = self._make_conn()
        apply_migrations(conn)
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='view' AND name='effective_principals'"
        ).fetchone()
        assert row is not None

    def test_migration_is_idempotent(self):
        conn = self._make_conn()
        apply_migrations(conn)  # must not raise
        apply_migrations(conn)  # re-running must also not raise
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert version == 6

    def test_canonical_row_appears_with_imdb_credit_source(self):
        conn = self._make_conn()
        apply_migrations(conn)
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
            "VALUES ('tt0001','nm0001',1,'actor',NULL,'[\"A\"]')"
        )
        conn.commit()

        rows = conn.execute("SELECT * FROM effective_principals WHERE tconst='tt0001'").fetchall()
        assert len(rows) == 1
        assert rows[0]["credit_source"] == "imdb"
        assert rows[0]["ordering"] == 1

    def test_supplemental_row_appears_when_no_canonical_shadow(self):
        conn = self._make_conn()
        apply_migrations(conn)
        self._supp_insert(conn, tconst="tt0002", nconst="nm0001", category="director")
        conn.commit()

        rows = conn.execute("SELECT * FROM effective_principals WHERE tconst='tt0002'").fetchall()
        assert len(rows) == 1
        assert rows[0]["credit_source"] == "tmdb"
        assert rows[0]["ordering"] is None

    def test_canonical_row_suppresses_matching_supplemental_row(self):
        conn = self._make_conn()
        apply_migrations(conn)
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
            "VALUES ('tt0003','nm0001',5,'actor',NULL,'[\"Real\"]')"
        )
        self._supp_insert(conn, tconst="tt0003", nconst="nm0001", category="actor",
                           characters='["Shadowed"]')
        conn.commit()

        rows = conn.execute("SELECT * FROM effective_principals WHERE tconst='tt0003'").fetchall()
        assert len(rows) == 1, "supplemental row for the same (tconst,nconst,category) must be suppressed"
        assert rows[0]["credit_source"] == "imdb"
        assert rows[0]["characters"] == '["Real"]'

    def test_different_supplemental_category_coexists_with_canonical(self):
        conn = self._make_conn()
        apply_migrations(conn)
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
            "VALUES ('tt0004','nm0001',1,'actor',NULL,NULL)"
        )
        self._supp_insert(conn, tconst="tt0004", nconst="nm0001", category="director")
        conn.commit()

        rows = conn.execute(
            "SELECT category, credit_source FROM effective_principals WHERE tconst='tt0004'"
        ).fetchall()
        cats = {(r["category"], r["credit_source"]) for r in rows}
        assert cats == {("actor", "imdb"), ("director", "tmdb")}

    def test_multiple_supplemental_same_category_rows_are_structurally_allowed(self):
        """Protects against accidentally encoding a false uniqueness
        grain: real IMDb data can legitimately have multiple rows for
        the same (tconst,nconst,category) — e.g. one actor credited as
        two different characters — so the supplemental table must not
        reject this at the schema level either."""
        conn = self._make_conn()
        apply_migrations(conn)
        self._supp_insert(conn, tconst="tt0005", nconst="nm0001", category="actor",
                           characters='["First"]')
        self._supp_insert(conn, tconst="tt0005", nconst="nm0001", category="actor",
                           characters='["Second"]')
        conn.commit()  # must not raise a uniqueness violation

        count = conn.execute(
            "SELECT COUNT(*) FROM title_supplemental_credits WHERE tconst='tt0005'"
        ).fetchone()[0]
        assert count == 2

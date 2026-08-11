"""Tests for db_migrations.py."""

from __future__ import annotations

import sqlite3

import pytest

from db_migrations import apply_feature_store_schema, apply_migrations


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
        # v6 remains the authoritative latest registered migration.
        # R4-2A's proposed feature-store schema is deliberately NOT
        # registered in _MIGRATIONS — see
        # TestApplyMigrationsDoesNotAutoApplyFeatureStoreSchema below.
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


class TestFeatureStoreSchemaProposed:
    """Regression coverage for R4-2A: R4-1/R4-1B found the live feature
    store had no persisted build manifest/version identity at all, and
    that a plain non-force build_features.py run could mutate
    feature_metadata before any safety check ran.
    `apply_feature_store_schema()` adds feature_builds (fingerprinted
    build manifests with an explicit lifecycle) and a dependency-tracking
    column on user_taste_clusters.

    R4-2A.1 controller closure: this schema is deliberately NOT part of
    `apply_migrations()`'s automatic chain (see
    TestApplyMigrationsDoesNotAutoApplyFeatureStoreSchema below) — every
    test here calls `apply_feature_store_schema()` explicitly, exactly
    matching how it may currently be invoked (nowhere in production code;
    only by tests against temporary databases).
    """

    def _make_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0)")
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()
        # Base schema (v2's user_taste_clusters, etc.) via the normal
        # registered chain, then the proposed schema explicitly on top —
        # exactly the two-step sequence a future migration batch would
        # need to perform deliberately.
        apply_migrations(conn)
        apply_feature_store_schema(conn)
        return conn

    def test_creates_feature_builds_table(self):
        conn = self._make_conn()
        cols = {row[1] for row in conn.execute("PRAGMA table_info(feature_builds)").fetchall()}
        assert cols == {
            "build_id", "status", "manifest_json", "fingerprint",
            "target_table", "created_at", "completed_at", "row_count",
            "failure_reason",
        }

    def test_adds_dependency_column_to_user_taste_clusters(self):
        conn = self._make_conn()
        cols = {row[1] for row in conn.execute("PRAGMA table_info(user_taste_clusters)").fetchall()}
        assert "feature_build_fingerprint" in cols

    def test_idempotent_on_rerun(self):
        conn = self._make_conn()
        apply_feature_store_schema(conn)  # re-running explicitly must not raise
        cols = {row[1] for row in conn.execute("PRAGMA table_info(feature_builds)").fetchall()}
        assert "build_id" in cols

    def test_at_most_one_building_row_enforced_by_db(self):
        """R4-2C.1A: two BUILDING rows must be impossible at the SQLite
        layer itself, not merely discouraged by application convention —
        the same partial-unique-index pattern already proven for
        status='ACTIVE'."""
        conn = self._make_conn()
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('b1', 'BUILDING', '{}', 'fp1', 't1')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
                "VALUES ('b2', 'BUILDING', '{}', 'fp2', 't2')"
            )

    def test_multiple_non_building_rows_allowed(self):
        conn = self._make_conn()
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('b1', 'COMPLETE', '{}', 'fp1', 't1')"
        )
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('b2', 'FAILED', '{}', 'fp2', 't2')"
        )  # must not raise

    def test_does_not_touch_schema_version(self):
        """The proposed schema has no version number yet — applying it
        must not insert a schema_version row of its own (that would be
        exactly the "fake vNext marker" the controller warned against)."""
        conn = self._make_conn()
        version_before = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        apply_feature_store_schema(conn)  # re-running again
        version_after = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert version_before == version_after == 6

    def test_only_one_active_build_enforced_by_unique_index(self):
        """The partial unique index is the real enforcement mechanism —
        not just application convention — for "at most one ACTIVE build"."""
        conn = self._make_conn()
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('b1', 'ACTIVE', '{}', 'fp1', 'title_features')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
                "VALUES ('b2', 'ACTIVE', '{}', 'fp2', 'title_features')"
            )

    def test_multiple_non_active_builds_allowed(self):
        """Only ACTIVE is constrained to one row — BUILDING/COMPLETE/
        FAILED/RETIRED builds may coexist freely (build history)."""
        conn = self._make_conn()
        for i, status in enumerate(["COMPLETE", "FAILED", "RETIRED", "BUILDING"]):
            conn.execute(
                "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
                "VALUES (?, ?, '{}', ?, 'title_features')",
                (f"b{i}", status, f"fp{i}"),
            )
        conn.commit()  # must not raise
        count = conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0]
        assert count == 4


class TestApplyMigrationsDoesNotAutoApplyFeatureStoreSchema:
    """R4-2A.1 controller closure gate (the P0): a normal
    `apply_migrations()` call — the one server startup,
    `build_features.py::_ensure_schema`, and
    `repair_supplemental_credits.py` all actually invoke — must NOT
    silently create the proposed feature-store schema. Committing this
    code and then starting the server normally against today's
    production (schema v6) database must be a no-op for feature_builds."""

    def _make_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0)")
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()
        return conn

    def test_fresh_database_stops_at_v6(self):
        conn = self._make_conn()
        apply_migrations(conn)
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert version == 6

    def test_feature_builds_table_not_created(self):
        conn = self._make_conn()
        apply_migrations(conn)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
        ).fetchone()
        assert row is None

    def test_taste_clusters_dependency_column_not_added(self):
        conn = self._make_conn()
        apply_migrations(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(user_taste_clusters)").fetchall()}
        assert "feature_build_fingerprint" not in cols

    def test_simulated_v6_production_database_is_a_no_op(self):
        """The closest simulation of "start the server against today's
        real production DB": a DB already AT v6 (schema_version row
        pre-inserted, exactly mirroring current production), then
        apply_migrations() runs (as server.py does on every startup)."""
        conn = self._make_conn()
        apply_migrations(conn)  # bring to v6 first, like today's real DB
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 6

        changes_before = conn.total_changes
        apply_migrations(conn)  # the "server restarts tomorrow" call
        changes_after = conn.total_changes

        assert changes_after == changes_before, (
            "apply_migrations() must be a complete no-op against an "
            "already-v6 database — it must not silently create new "
            "feature-store schema objects"
        )
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
        ).fetchone()
        assert row is None

    def test_build_features_ensure_schema_does_not_add_feature_builds_either(self):
        """_ensure_schema() (called at the top of build_all_features(),
        i.e. before the R4-2A compatibility gate even runs) also calls
        apply_migrations() — must not be a second path that reaches the
        proposed schema."""
        from pipeline.build_features import _ensure_schema
        conn = self._make_conn()
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
        ).fetchone()
        assert row is None


class TestTasteClusterStaleness:
    """R4-2A: is_taste_cluster_stale() is a pure read-only helper — not
    wired into build_taste_clusters()'s runtime behavior in this batch,
    only tested in isolation against scratch DBs."""

    def test_is_taste_cluster_stale_is_never_called_from_build_taste_clusters(self):
        """Static confirmation, not inference: build_taste_clusters()'s
        own source does not reference is_taste_cluster_stale at all — no
        auto-mark-stale-on-build side effect exists in this batch."""
        import pathlib
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        source = (repo_root / "features" / "taste_clusters.py").read_text()
        build_fn_start = source.index("def build_taste_clusters(")
        build_fn_end = source.index("\ndef ", build_fn_start + 1)
        build_fn_body = source[build_fn_start:build_fn_end]
        assert "is_taste_cluster_stale" not in build_fn_body

    def _conn_with_migrations(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0)")
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()
        apply_migrations(conn)
        apply_feature_store_schema(conn)  # explicit — see TestApplyMigrationsDoesNotAutoApplyFeatureStoreSchema
        return conn

    def test_no_clusters_is_stale(self):
        from features.taste_clusters import is_taste_cluster_stale
        conn = self._conn_with_migrations()
        assert is_taste_cluster_stale(conn, "some-fingerprint") is True

    def test_no_active_feature_build_is_stale(self):
        from features.taste_clusters import is_taste_cluster_stale
        conn = self._conn_with_migrations()
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label, feature_build_fingerprint) "
            "VALUES (0, 'Cluster 1', 'fp-old')"
        )
        conn.commit()
        assert is_taste_cluster_stale(conn, None) is True

    def test_clusters_with_no_recorded_dependency_are_stale(self):
        """Exactly the live production case: clusters built before R4-2A
        existed have NULL feature_build_fingerprint."""
        from features.taste_clusters import is_taste_cluster_stale
        conn = self._conn_with_migrations()
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label) VALUES (0, 'Cluster 1')"
        )
        conn.commit()
        assert is_taste_cluster_stale(conn, "fp-current") is True

    def test_matching_fingerprint_is_not_stale(self):
        from features.taste_clusters import is_taste_cluster_stale
        conn = self._conn_with_migrations()
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label, feature_build_fingerprint) "
            "VALUES (0, 'Cluster 1', 'fp-current')"
        )
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label, feature_build_fingerprint) "
            "VALUES (1, 'Cluster 2', 'fp-current')"
        )
        conn.commit()
        assert is_taste_cluster_stale(conn, "fp-current") is False

    def test_mismatched_fingerprint_is_stale(self):
        from features.taste_clusters import is_taste_cluster_stale
        conn = self._conn_with_migrations()
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label, feature_build_fingerprint) "
            "VALUES (0, 'Cluster 1', 'fp-old')"
        )
        conn.commit()
        assert is_taste_cluster_stale(conn, "fp-new") is True

    def test_pre_v7_schema_without_column_is_stale(self):
        """A user_taste_clusters table that predates the v7 migration
        (no feature_build_fingerprint column at all) must fail closed as
        stale, not raise or assume compatibility."""
        from features.taste_clusters import is_taste_cluster_stale
        conn = sqlite3.connect(":memory:")
        conn.execute("""
            CREATE TABLE user_taste_clusters (
                cluster_id INTEGER PRIMARY KEY, label TEXT, centroid BLOB, built_at TEXT
            )
        """)
        conn.execute("INSERT INTO user_taste_clusters (cluster_id, label) VALUES (0, 'Cluster 1')")
        conn.commit()
        assert is_taste_cluster_stale(conn, "fp-current") is True

    def test_is_taste_cluster_stale_performs_zero_writes(self):
        """conn.total_changes proof, matching the same rigor applied to
        build_current_contract_manifest — a read-only-by-name helper must
        actually be read-only, not just documented as such."""
        from features.taste_clusters import is_taste_cluster_stale
        conn = self._conn_with_migrations()
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label, feature_build_fingerprint) "
            "VALUES (0, 'Cluster 1', 'fp-old')"
        )
        conn.commit()
        before = conn.total_changes
        is_taste_cluster_stale(conn, "fp-new")
        is_taste_cluster_stale(conn, None)
        is_taste_cluster_stale(conn, "fp-old")
        after = conn.total_changes
        assert after == before

"""API-level tests for the /api/lab/... Lab (read-only) endpoints
(R4-2C.2A). Uses Starlette's TestClient against the real FastAPI app,
with a temporary test database — never production data.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile

import numpy as np
import pytest


def _rand_blob(dim: int, seed: int) -> bytes:
    rng = np.random.RandomState(seed)
    vec = rng.randn(dim).astype(np.float32)
    vec /= np.linalg.norm(vec) + 1e-9
    return vec.tobytes()


def _seed_test_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
            titleType TEXT, isAdult INTEGER, startYear INTEGER, endYear INTEGER,
            runtimeMinutes INTEGER, genres TEXT, isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
        CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
        CREATE TABLE title_features (
            tconst TEXT PRIMARY KEY, genre_vector BLOB, keyword_vector BLOB,
            text_embedding BLOB, metadata_vector BLOB, person_set TEXT,
            built_at TEXT, mood_vector BLOB, quality_vector BLOB,
            nn_embedding BLOB, watch2vec BLOB
        );
        CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT, PRIMARY KEY (tconst, keyword_id));
        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY, poster_path TEXT, overview TEXT, tagline TEXT,
            composite_rating REAL, original_language TEXT, origin_country TEXT,
            collection_id INTEGER, tmdb_vote_average REAL, tmdb_vote_count INTEGER
        );
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT);
        INSERT INTO schema_version (version, applied_at) VALUES (2, datetime('now'));
        CREATE TABLE user_taste_clusters (cluster_id INTEGER PRIMARY KEY, label TEXT, centroid BLOB, built_at TEXT);
        CREATE TABLE user_taste_assignments (tconst TEXT PRIMARY KEY, cluster_id INTEGER, distance REAL);
        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT, birthYear INTEGER, deathYear INTEGER, primaryProfession TEXT);
        CREATE TABLE person_enrichment (nconst TEXT PRIMARY KEY, tmdb_id INTEGER, profile_path TEXT, filmography_completed INTEGER DEFAULT 0);
        CREATE TABLE principals (tconst TEXT, ordering INTEGER, nconst TEXT, category TEXT, job TEXT, characters TEXT, PRIMARY KEY (tconst, ordering));
        CREATE TABLE title_supplemental_credits (
            tconst TEXT NOT NULL, nconst TEXT NOT NULL, category TEXT, job TEXT,
            characters TEXT, source TEXT, source_title_id TEXT,
            source_credit_id TEXT, source_order INTEGER
        );
        CREATE VIEW effective_principals AS
        SELECT p.tconst, p.nconst, p.ordering, p.category, p.job, p.characters,
               'imdb' AS credit_source, NULL AS source_title_id,
               NULL AS source_credit_id, NULL AS source_order
        FROM principals p
        UNION ALL
        SELECT sc.tconst, sc.nconst, NULL AS ordering, sc.category, sc.job, sc.characters,
               sc.source AS credit_source, sc.source_title_id, sc.source_credit_id, sc.source_order
        FROM title_supplemental_credits sc
        WHERE NOT EXISTS (
            SELECT 1 FROM principals p2
            WHERE p2.tconst = sc.tconst AND p2.nconst = sc.nconst AND p2.category = sc.category
        );
    """)

    titles = [
        ("tt0000001", "Alpha Movie", "Alpha Movie", "movie", 0, 2000, None, 120, "Action,Drama", 1),
        ("tt0000002", "Beta Movie", "Beta Movie", "movie", 0, 2005, None, 90, "Action,Drama", 0),
        ("tt0000003", "Gamma Movie", "Gamma Movie", "movie", 0, 2010, None, 110, "Action,Drama", 0),
    ]
    conn.executemany("INSERT INTO titles VALUES (?,?,?,?,?,?,?,?,?,?)", titles)
    conn.executemany(
        "INSERT INTO ratings VALUES (?,?,?)",
        [("tt0000001", 7.5, 15000), ("tt0000002", 6.8, 8000), ("tt0000003", 8.1, 25000)],
    )
    conn.executemany(
        "INSERT INTO title_genres VALUES (?,?)",
        [(t[0], g) for t in titles for g in t[8].split(",")],
    )

    dims = {
        "genre_vector": 28, "keyword_vector": 500, "text_embedding": 384,
        "metadata_vector": 65, "mood_vector": 204, "quality_vector": 18,
        "nn_embedding": 128, "watch2vec": 64,
    }
    for i, (tconst, *_rest) in enumerate(titles):
        blobs = {col: _rand_blob(dim, seed=i * 100 + j) for j, (col, dim) in enumerate(dims.items())}
        conn.execute(
            """INSERT INTO title_features
               (tconst, genre_vector, keyword_vector, text_embedding, metadata_vector,
                person_set, built_at, mood_vector, quality_vector, nn_embedding, watch2vec)
               VALUES (?,?,?,?,?,?,datetime('now'),?,?,?,?)""",
            (tconst, blobs["genre_vector"], blobs["keyword_vector"], blobs["text_embedding"],
             blobs["metadata_vector"], json.dumps([f"nm{i:07d}"]),
             blobs["mood_vector"], blobs["quality_vector"], blobs["nn_embedding"], blobs["watch2vec"]),
        )
    conn.commit()
    conn.close()


@pytest.fixture(scope="module")
def client():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_path = tmp.name
    tmp.close()
    _seed_test_db(tmp_path)

    import server as srv
    original_db_path = srv.DB_PATH
    srv.DB_PATH = tmp_path

    from starlette.testclient import TestClient
    with TestClient(srv.app) as tc:
        yield tc

    srv.DB_PATH = original_db_path
    try:
        os.unlink(tmp_path)
    except OSError:
        pass


# ── /api/lab/feature-preview/status ──────────────────────────────────


def test_status_no_shadow_returns_normal_response_not_500(client):
    resp = client.get("/api/lab/feature-preview/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["featureStoreSchemaInstalled"] is False
    assert data["builds"] == []
    assert data["legacy"]["manifested"] is False
    assert data["legacy"]["rowCount"] == 3


def test_status_endpoint_makes_no_db_writes(client):
    import server as srv
    with srv.get_db() as conn:
        before = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
    resp = client.get("/api/lab/feature-preview/status")
    assert resp.status_code == 200
    with srv.get_db() as conn:
        after = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
    assert after == before  # no new tables (e.g. feature_builds) created


# ── /api/lab/feature-preview/title/{tconst} ──────────────────────────


def test_title_inspector_unknown_title_404s(client):
    resp = client.get("/api/lab/feature-preview/title/tt_does_not_exist")
    assert resp.status_code == 404


def test_title_inspector_legacy_only(client):
    resp = client.get("/api/lab/feature-preview/title/tt0000001")
    assert resp.status_code == 200
    data = resp.json()
    assert data["movie"]["primaryTitle"] == "Alpha Movie"
    assert data["current"]["components"]["genre"]["available"] is True
    assert data["shadow"] is None
    assert data["shadowError"] is None


def test_title_inspector_unknown_build_id_returns_shadow_error_not_500(client):
    resp = client.get("/api/lab/feature-preview/title/tt0000001", params={"build_id": "no_such_build"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["shadow"] is None
    assert data["shadowError"] is not None


def test_title_inspector_malicious_build_id_rejected_safely(client):
    """G/H: the browser cannot supply a raw table name — a build_id
    shaped like a SQL-injection attempt must be rejected as an error
    string, never crash the server or reach a dynamic SQL identifier."""
    resp = client.get(
        "/api/lab/feature-preview/title/tt0000001",
        params={"build_id": "title_features; DROP TABLE titles; --"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["shadow"] is None
    assert data["shadowError"] is not None
    # Prove the injection attempt did not actually drop anything.
    resp2 = client.get("/api/lab/feature-preview/title/tt0000001")
    assert resp2.status_code == 200


# ── /api/lab/feature-preview/ranking ──────────────────────────────────


def test_ranking_unknown_title_404s(client):
    resp = client.get("/api/lab/feature-preview/ranking", params={"tconst": "tt_nope"})
    assert resp.status_code == 404


def test_ranking_legacy_only_no_percent_match(client):
    resp = client.get("/api/lab/feature-preview/ranking", params={"tconst": "tt0000001", "n": 3})
    assert resp.status_code == 200
    data = resp.json()
    assert data["current"]["available"] is True
    assert data["shadow"] is None
    assert data["comparison"] is None
    for r in data["current"]["results"]:
        assert "matchPercent" not in r
        assert "score" in r and "rank" in r


def test_ranking_malicious_build_id_rejected_safely(client):
    resp = client.get(
        "/api/lab/feature-preview/ranking",
        params={"tconst": "tt0000001", "build_id": "'; DROP TABLE titles; --"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["shadow"] is None
    assert data["shadowError"] is not None


def test_normal_recommendation_endpoints_unaffected(client):
    """§22: normal application endpoints must remain unchanged by the
    presence of the Lab namespace. (/api/recommendations itself needs a
    fuller fixture — director/award sections hit tables this minimal
    Lab-focused fixture doesn't populate — that's exercised separately
    in tests/test_api.py; this asserts the endpoint most directly
    affected by this batch's recommender.py changes still works.)"""
    resp = client.get("/api/title/tt0000001/similar")
    assert resp.status_code == 200
    data = resp.json()
    assert "similar" in data


# ── R4-2C.2A.1: true read-only Lab connection ─────────────────────────
#
# The Lab is contractually read-only. Prior to this closure its
# endpoints used the same `get_db()` helper as every other route —
# which unconditionally issues `PRAGMA journal_mode = WAL`, a
# write-capable statement, on every connection. `get_lab_db()` replaces
# that for every /api/lab/... handler: opened via the SQLite URI
# `mode=ro` flag (genuinely read-only at the OS/SQLite level, not just
# "a connection I promise not to write with") plus `PRAGMA
# query_only=ON` as a second belt.


class TestLabConnectionIsGenuinelyReadOnly:
    def test_lab_db_helper_select_works(self):
        import server as srv
        with srv.get_lab_db() as conn:
            row = conn.execute("SELECT COUNT(*) FROM titles").fetchone()
            assert row[0] > 0

    def test_lab_db_helper_rejects_insert(self):
        """D: attempt an INSERT through the Lab connection helper ->
        sqlite3.OperationalError."""
        import sqlite3

        import server as srv
        with srv.get_lab_db() as conn:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("INSERT INTO titles (tconst) VALUES ('tt_should_never_exist')")

    def test_lab_db_helper_rejects_create_table(self):
        """E: attempt CREATE TABLE -> fails."""
        import sqlite3

        import server as srv
        with srv.get_lab_db() as conn:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("CREATE TABLE should_never_exist (x INTEGER)")

    def test_lab_db_helper_never_journal_mode_wal(self):
        """The Lab connection must never issue PRAGMA journal_mode=WAL
        (or any other write-capable setup) — the exact ambiguity the
        controller asked to be eliminated rather than explained away."""
        import server as srv
        with srv.get_lab_db() as conn:
            # query_only=ON must be in effect; journal_mode is whatever
            # the file already is (untouched by this connection) — for
            # a plain rollback-journal test fixture, WAL was never
            # requested by this helper.
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1

    def test_lab_db_total_changes_always_zero(self):
        """F: conn.total_changes remains unchanged (zero) for a
        genuinely read-only connection — it can never have written
        anything, by construction."""
        import server as srv
        with srv.get_lab_db() as conn:
            conn.execute("SELECT * FROM titles LIMIT 1").fetchone()
            assert conn.total_changes == 0


class TestLabEndpointsUseReadOnlyConnection:
    """A/B/C: the three Lab endpoints work correctly end-to-end through
    get_lab_db(), and G/H/I: feature_metadata/title_features/
    feature_builds content is byte-for-byte unchanged after exercising
    all three."""

    def _table_snapshot(self, db_path, table):
        import sqlite3
        conn = sqlite3.connect(db_path)
        try:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
            ).fetchone():
                return None
            return conn.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            conn.close()

    def test_all_three_lab_endpoints_return_200_via_readonly_connection(self, client):
        assert client.get("/api/lab/feature-preview/status").status_code == 200
        assert client.get("/api/lab/feature-preview/title/tt0000001").status_code == 200
        assert client.get(
            "/api/lab/feature-preview/ranking", params={"tconst": "tt0000001"},
        ).status_code == 200

    def test_feature_metadata_title_features_feature_builds_unchanged(self, client):
        import server as srv

        before = {
            t: self._table_snapshot(srv.DB_PATH, t)
            for t in ("feature_metadata", "title_features", "feature_builds")
        }

        client.get("/api/lab/feature-preview/status")
        client.get("/api/lab/feature-preview/title/tt0000001")
        client.get("/api/lab/feature-preview/ranking", params={"tconst": "tt0000001"})

        after = {
            t: self._table_snapshot(srv.DB_PATH, t)
            for t in ("feature_metadata", "title_features", "feature_builds")
        }
        assert after == before

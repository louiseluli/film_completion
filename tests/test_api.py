"""Integration tests for the Film Completion FastAPI server.

Uses Starlette's TestClient against the real FastAPI app, with a temporary
test database seeded with sample data.
"""

from __future__ import annotations

import csv
import os
import sqlite3
import tempfile
from unittest import mock

import pytest


def _seed_test_db(db_path: str) -> None:
    """Create a test database with minimal schema and sample data."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS titles (
            tconst TEXT PRIMARY KEY,
            primaryTitle TEXT,
            originalTitle TEXT,
            titleType TEXT,
            isAdult INTEGER,
            startYear INTEGER,
            endYear INTEGER,
            runtimeMinutes INTEGER,
            genres TEXT,
            isWatched INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS ratings (
            tconst TEXT PRIMARY KEY,
            averageRating REAL,
            numVotes INTEGER
        );

        CREATE TABLE IF NOT EXISTS title_features (
            tconst          TEXT PRIMARY KEY,
            genre_vector    BLOB,
            keyword_vector  BLOB,
            text_embedding  BLOB,
            metadata_vector BLOB,
            person_set      TEXT,
            built_at        TEXT,
            mood_vector     BLOB,
            quality_vector  BLOB,
            nn_embedding    BLOB,
            watch2vec       BLOB
        );

        CREATE TABLE IF NOT EXISTS title_keywords (
            tconst      TEXT NOT NULL,
            keyword_id  INTEGER NOT NULL,
            keyword     TEXT NOT NULL,
            PRIMARY KEY (tconst, keyword_id)
        );

        CREATE TABLE IF NOT EXISTS user_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            tag TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(tconst, tag)
        );

        CREATE TABLE IF NOT EXISTS user_notes (
            tconst TEXT PRIMARY KEY,
            note TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS title_enrichment (
            tconst TEXT PRIMARY KEY,
            tmdb_id INTEGER,
            imdb_rating REAL,
            tmdb_rating REAL,
            tmdb_vote_average REAL,
            rt_rating REAL,
            metacritic_rating REAL,
            composite_rating REAL,
            original_language TEXT,
            tagline TEXT,
            overview TEXT,
            poster_path TEXT,
            backdrop_path TEXT
        );

        CREATE TABLE IF NOT EXISTS title_awards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            award_qid TEXT,
            award_label TEXT,
            result TEXT,
            ceremony_qid TEXT,
            ceremony_label TEXT,
            year TEXT
        );

        CREATE TABLE IF NOT EXISTS principals (
            tconst TEXT NOT NULL,
            ordering INTEGER,
            nconst TEXT NOT NULL,
            category TEXT,
            job TEXT,
            characters TEXT,
            PRIMARY KEY (tconst, ordering)
        );

        CREATE TABLE IF NOT EXISTS names (
            nconst TEXT PRIMARY KEY,
            primaryName TEXT,
            birthYear INTEGER,
            deathYear INTEGER,
            primaryProfession TEXT,
            knownForTitles TEXT
        );

        CREATE TABLE IF NOT EXISTS person_enrichment (
            nconst TEXT PRIMARY KEY,
            tmdb_id INTEGER,
            profile_path TEXT,
            filmography_completed INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            applied_at TEXT
        );
        INSERT OR IGNORE INTO schema_version (version, applied_at) VALUES (2, datetime('now'));

        CREATE TABLE IF NOT EXISTS user_taste_clusters (
            cluster_id INTEGER PRIMARY KEY,
            label TEXT,
            centroid BLOB,
            built_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS user_taste_assignments (
            tconst TEXT PRIMARY KEY,
            cluster_id INTEGER NOT NULL,
            distance REAL
        );

        CREATE TABLE IF NOT EXISTS title_akas (
            titleId TEXT,
            ordering INTEGER,
            title TEXT,
            region TEXT,
            language TEXT,
            types TEXT,
            attributes TEXT,
            isOriginalTitle INTEGER,
            PRIMARY KEY (titleId, ordering)
        );

        CREATE TABLE IF NOT EXISTS persons (
            nconst TEXT PRIMARY KEY,
            primaryName TEXT,
            birthYear INTEGER,
            deathYear INTEGER,
            primaryProfession TEXT
        );
    """)

    # Sample titles
    titles = [
        ("tt0000001", "Alpha Movie", "Alpha Movie", "movie", 0, 2000, None, 120, "Action,Drama", 1),
        ("tt0000002", "Beta Movie", "Beta Movie", "movie", 0, 2005, None, 90, "Comedy,Romance", 0),
        ("tt0000003", "Gamma Movie", "Gamma Movie", "movie", 0, 2010, None, 110, "Horror,Thriller", 0),
        # Tagged Musical, deliberately NOT Music — regression fixture for the
        # discover genre filter's old LIKE '%Music%' substring bug, which
        # incorrectly matched this title on a "Music" genre search.
        ("tt0000004", "Delta Movie", "Delta Movie", "movie", 0, 2015, None, 100, "Musical,Drama", 0),
        # R4-2C.2B.2B regression fixture: a display title that differs from
        # its original-language title (e.g. "Masquerade in Vienna" /
        # "Maskerade") — search must find this row by EITHER title.
        ("tt0000005", "Foreign Display Title", "Titre Original Distinct", "movie", 0, 1970, None, 100, "Drama", 1),
        # R4-2C.2B.2B.1 regression fixture: a DIFFERENT title whose exact
        # primaryTitle collides with tt0000005's originalTitle, but with
        # fewer votes. Proves exact-original and exact-primary matches
        # share the same ranking tier (tie-broken by numVotes) rather
        # than primary unconditionally outranking original regardless of
        # votes.
        ("tt0000006", "Titre Original Distinct", "Titre Original Distinct", "movie", 0, 1980, None, 100, "Drama", 0),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO titles VALUES (?,?,?,?,?,?,?,?,?,?)",
        titles,
    )
    conn.executemany(
        "INSERT OR IGNORE INTO ratings VALUES (?,?,?)",
        [("tt0000001", 7.5, 15000), ("tt0000002", 6.8, 8000), ("tt0000003", 8.1, 25000),
         ("tt0000004", 7.0, 5000), ("tt0000005", 7.2, 900), ("tt0000006", 6.5, 100)],
    )

    # Keywords
    conn.executemany(
        "INSERT OR IGNORE INTO title_keywords VALUES (?,?,?)",
        [("tt0000001", 1, "violence"), ("tt0000001", 2, "hero"), ("tt0000003", 1, "ghost")],
    )

    # People
    conn.executemany(
        "INSERT OR IGNORE INTO principals VALUES (?,?,?,?,?,?)",
        [
            ("tt0000001", 1, "nm0000001", "actor", None, '["John"]'),
            ("tt0000002", 1, "nm0000001", "actor", None, '["Jane"]'),
            ("tt0000003", 1, "nm0000002", "director", None, None),
        ],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO names VALUES (?,?,?,?,?,?)",
        [
            ("nm0000001", "Test Actor", 1970, None, "actor", "tt0000001,tt0000002"),
            ("nm0000002", "Test Director", 1965, None, "director", "tt0000003"),
        ],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO persons VALUES (?,?,?,?,?)",
        [
            ("nm0000001", "Test Actor", 1970, None, "actor"),
            ("nm0000002", "Test Director", 1965, None, "director"),
        ],
    )

    conn.commit()
    conn.close()


@pytest.fixture(scope="module")
def client():
    """Create a Starlette TestClient against the FastAPI app.

    Uses a temporary test database so production data is untouched.
    """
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


# ── Tests ────────────────────────────────────────────────


def test_search_returns_results(client):
    """GET /api/search/title?q=Alpha should find Alpha Movie."""
    resp = client.get("/api/search/title", params={"q": "Alpha"})
    assert resp.status_code == 200
    data = resp.json()
    assert "results" in data
    tconsts = [r["tconst"] for r in data["results"]]
    assert "tt0000001" in tconsts


# ── R4-2C.2B.2B: original-title search (§6/§19) ────────────────────────
# A movie system built from IMDb data must not effectively erase a
# film's original-language title from search: querying either the
# display (primaryTitle) or original-language (originalTitle) name must
# surface the same title.


def test_search_by_primary_title_finds_title(client):
    resp = client.get("/api/search/title", params={"q": "Foreign Display Title"})
    assert resp.status_code == 200
    tconsts = [r["tconst"] for r in resp.json()["results"]]
    assert "tt0000005" in tconsts


def test_search_by_original_title_finds_same_title(client):
    """The core regression: searching the ORIGINAL-language title alone
    (never mentioning the display title) must still surface the row."""
    resp = client.get("/api/search/title", params={"q": "Titre Original Distinct"})
    assert resp.status_code == 200
    tconsts = [r["tconst"] for r in resp.json()["results"]]
    assert "tt0000005" in tconsts


def test_search_by_partial_original_title_works(client):
    """Partial/prefix original-title queries use the same LIKE semantics
    already established for primaryTitle."""
    resp = client.get("/api/search/title", params={"q": "Original Distinct"})
    assert resp.status_code == 200
    tconsts = [r["tconst"] for r in resp.json()["results"]]
    assert "tt0000005" in tconsts


def test_search_result_payload_includes_original_title_fields(client):
    resp = client.get("/api/search/title", params={"q": "Foreign Display Title"})
    result = next(r for r in resp.json()["results"] if r["tconst"] == "tt0000005")
    assert result["primaryTitle"] == "Foreign Display Title"
    assert result["originalTitle"] == "Titre Original Distinct"
    assert result["startYear"] == 1970
    assert result["titleType"] == "movie"


def test_search_result_payload_includes_original_title_even_when_identical(client):
    """When originalTitle == primaryTitle, the payload may still include
    it — de-duplication in display is a frontend concern, not a reason
    to omit the field from the API contract."""
    resp = client.get("/api/search/title", params={"q": "Alpha Movie"})
    result = next(r for r in resp.json()["results"] if r["tconst"] == "tt0000001")
    assert result["originalTitle"] == "Alpha Movie"


def test_search_exact_title_match_still_ranks_first_when_unambiguous(client):
    resp = client.get("/api/search/title", params={"q": "Alpha Movie"})
    results = resp.json()["results"]
    assert results[0]["tconst"] == "tt0000001"


def test_search_exact_original_title_has_parity_with_exact_primary_title(client):
    """R4-2C.2B.2B.1 controller correction: an exact originalTitle match
    is NOT intrinsically ranked below an exact primaryTitle match — both
    share the same top tier, tie-broken by the existing numVotes signal.
    tt0000005 (exact ORIGINAL title match, 900 votes) must outrank
    tt0000006 (exact PRIMARY title match, only 100 votes) — proving
    parity, not merely "originalTitle is searchable but always second
    class"."""
    resp = client.get("/api/search/title", params={"q": "Titre Original Distinct"})
    results = resp.json()["results"]
    tconsts = [r["tconst"] for r in results]
    assert "tt0000005" in tconsts and "tt0000006" in tconsts
    assert tconsts.index("tt0000005") < tconsts.index("tt0000006"), (
        "exact original-title match (higher votes) must outrank exact "
        "primary-title match (lower votes) — tier parity, not primary "
        "always winning"
    )
    # Both are top-tier exact matches — no looser match may be interleaved
    # between them.
    assert tconsts.index("tt0000006") <= 1


def test_search_deterministic_tie_break_stable_across_repeated_calls(client):
    """§11: identical queries must return byte-identical ordering."""
    first = client.get("/api/search/title", params={"q": "Movie"}).json()["results"]
    second = client.get("/api/search/title", params={"q": "Movie"}).json()["results"]
    assert [r["tconst"] for r in first] == [r["tconst"] for r in second]


def test_search_tconst_direct_lookup_still_includes_original_title(client):
    """The pre-existing direct tconst-lookup branch is unaffected by
    this batch — still returns originalTitle."""
    resp = client.get("/api/search/title", params={"q": "tt0000005"})
    results = resp.json()["results"]
    assert len(results) == 1
    assert results[0]["originalTitle"] == "Titre Original Distinct"


def test_person_search_falls_back_without_fts_table(client):
    """GET /api/search/person should still work when persons_fts is missing."""
    resp = client.get("/api/search/person", params={"q": "Test"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["query"] == "Test"
    assert any(r["nconst"] == "nm0000001" for r in data["results"])


def test_genres_no_commas(client):
    """GET /api/genres should return genres without commas in any genre name."""
    resp = client.get("/api/genres")
    assert resp.status_code == 200
    data = resp.json()
    assert "genres" in data
    for genre in data["genres"]:
        assert "," not in genre, f"Genre '{genre}' contains a comma"


def test_presets_returns_six(client):
    """GET /api/presets should return exactly 6 presets."""
    resp = client.get("/api/presets")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 6
    expected = {"default", "vibe_match", "hidden_gem",
                "award_circuit", "same_director", "genre_deep_dive"}
    assert set(data.keys()) == expected


def test_tag_lifecycle(client):
    """POST tag → GET tags → DELETE tag lifecycle."""
    tconst = "tt0000001"

    # Add a tag
    resp = client.post(f"/api/title/{tconst}/tags", json={"tag": "favorite"})
    assert resp.status_code == 200

    # GET tags — returns list of {tag, createdAt}
    resp = client.get(f"/api/title/{tconst}/tags")
    assert resp.status_code == 200
    data = resp.json()
    tag_names = [t["tag"] for t in data]
    assert "favorite" in tag_names

    # DELETE tag via path param
    resp = client.delete(f"/api/title/{tconst}/tags/favorite")
    assert resp.status_code == 200

    # Verify deleted
    resp = client.get(f"/api/title/{tconst}/tags")
    data = resp.json()
    tag_names = [t["tag"] for t in data]
    assert "favorite" not in tag_names


def test_discover_with_genre(client):
    """GET /api/discover?genres=Action should find Action movies."""
    resp = client.get("/api/discover", params={"genres": "Action"})
    assert resp.status_code == 200
    data = resp.json()
    assert "films" in data
    for film in data["films"]:
        assert "Action" in film["genres"]


def test_discover_genre_filter_is_exact_not_substring(client):
    """Regression: /api/discover used `t.genres LIKE '%Music%'`, which
    incorrectly matched titles tagged only "Musical" (confirmed live on a
    real title, "Carmen") since "Music" is a literal substring of
    "Musical". Fixed via the normalized title_genres table with exact
    genre matching."""
    resp = client.get("/api/discover", params={"genres": "Music"})
    assert resp.status_code == 200
    data = resp.json()
    matched_tconsts = [f["tconst"] for f in data["films"]]
    assert "tt0000004" not in matched_tconsts, (
        "a title tagged only 'Musical' must not match a 'Music' genre search"
    )


def test_discover_with_keyword(client):
    """GET /api/discover with keywords should not error."""
    resp = client.get("/api/discover", params={"keywords": "hero"})
    assert resp.status_code == 200
    data = resp.json()
    assert "films" in data


def test_title_detail(client):
    """GET /api/title/tt0000001 should return title details."""
    resp = client.get("/api/title/tt0000001")
    assert resp.status_code == 200
    data = resp.json()
    assert data["tconst"] == "tt0000001"
    assert data["primaryTitle"] == "Alpha Movie"


def test_title_not_found(client):
    """GET /api/title/tt9999999 should return 404."""
    resp = client.get("/api/title/tt9999999")
    assert resp.status_code == 404


class TestRecommendationsCache:
    """Regression coverage for: get_personalised_recommendations() recomputes
    all 6 home-page sections from scratch on every call — measured live at
    2.5-7s even after the ORDER BY RANDOM() fix. Added a short-TTL cache at
    the endpoint layer, keyed by (n, preset) and eagerly invalidated by the
    watch-toggle endpoints so a newly-watched title doesn't wait out the TTL."""

    def test_second_call_within_ttl_uses_cache(self, client):
        import server as srv
        srv._invalidate_recs_cache()
        fake_result = {"sections": [], "totalRecommendations": 0}

        with mock.patch.object(
            srv, "get_personalised_recommendations", return_value=fake_result
        ) as mocked:
            r1 = client.get("/api/recommendations", params={"n": 10, "preset": "default"})
            r2 = client.get("/api/recommendations", params={"n": 10, "preset": "default"})

        assert r1.status_code == 200 and r2.status_code == 200
        assert mocked.call_count == 1, "second call should have been served from cache"

    def test_different_preset_is_not_cached_together(self, client):
        import server as srv
        srv._invalidate_recs_cache()
        fake_result = {"sections": [], "totalRecommendations": 0}

        with mock.patch.object(
            srv, "get_personalised_recommendations", return_value=fake_result
        ) as mocked:
            client.get("/api/recommendations", params={"n": 10, "preset": "default"})
            client.get("/api/recommendations", params={"n": 10, "preset": "hidden_gem"})

        assert mocked.call_count == 2

    def test_marking_watched_invalidates_cache(self, client):
        import server as srv
        srv._invalidate_recs_cache()
        fake_result = {"sections": [], "totalRecommendations": 0}

        # CSV mirror reconciliation writes to the real USER_CSV_PATH
        # regardless of the test DB swap (it isn't parameterized by
        # DB_PATH) — mock it out so this test can't touch the user's
        # actual watched-list file.
        with (
            mock.patch.object(srv, "get_personalised_recommendations", return_value=fake_result) as mocked,
            mock.patch.object(srv, "_sync_csv_mirror_or_warn", return_value=(True, None)),
        ):
            client.get("/api/recommendations", params={"n": 10, "preset": "default"})
            client.put("/api/title/tt0000003/watched")  # tt0000003 starts unwatched
            client.get("/api/recommendations", params={"n": 10, "preset": "default"})
            client.delete("/api/title/tt0000003/watched")  # restore state

        assert mocked.call_count == 2, "watch-toggle should have invalidated the cache"


class TestCsvMirrorReconciliationPreservesFormatting:
    """Regression coverage for: the pre-R2 _sync_csv_remove round-tripped
    the whole file through csv.DictReader/DictWriter, which reformats
    every row to Python's own quoting convention regardless of whether
    that row changed. Confirmed live: unwatching a single title rewrote
    all 2,347 lines of the user's real watched-list CSV (quoting style
    and \r\n line endings both changed), even though only one row's
    content should have changed.

    R2 replaced _sync_csv_remove/_sync_csv_add with
    watched_csv.sync_watched_csv_from_db(), a DB-state reconciliation
    rather than an operation-replay mutation — this migrates the same
    protection to the new function. One behavior is deliberately
    different from the old code: kept rows' Position values are no
    longer renumbered on removal (see watched_csv._next_position's
    docstring) — Position is a compatibility field nothing reads back, so
    leaving gaps avoids rewriting survivor rows for a purely cosmetic
    reason.
    """

    HEADER = "Position,Const,Created,Modified,Description,Title,Original Title,URL,Title Type,IMDb Rating,Runtime (mins),Year,Genres,Num Votes,Release Date,Directors,Your Rating,Date Rated\r\n"
    ROW1 = '1,tt0000001,2020-01-01,2020-01-01,,"Alpha Movie","Alpha Movie",https://www.imdb.com/title/tt0000001/,Movie,8.0,100,2000,"Drama",1000,2000-01-01,"Some Director",,\r\n'
    ROW2 = '2,tt0000002,2020-01-02,2020-01-02,,"Beta Movie","Beta Movie",https://www.imdb.com/title/tt0000002/,Movie,7.0,90,2001,"Comedy",2000,2001-01-01,"Another Director",,\r\n'
    ROW3 = '3,tt0000003,2020-01-03,2020-01-03,,"Gamma Movie","Gamma Movie",https://www.imdb.com/title/tt0000003/,Movie,6.0,80,2002,"Horror",3000,2002-01-01,"Third Director",,\r\n'

    def _write_csv(self, path):
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(self.HEADER + self.ROW1 + self.ROW2 + self.ROW3)

    def _make_db(self, path, watched):
        conn = sqlite3.connect(str(path))
        conn.execute(
            "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
            "originalTitle TEXT, titleType TEXT, startYear INT, runtimeMinutes INT, "
            "genres TEXT, isWatched INT DEFAULT 0)"
        )
        conn.execute("CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INT)")
        for tc in ("tt0000001", "tt0000002", "tt0000003"):
            conn.execute(
                "INSERT INTO titles VALUES (?,?,?,?,?,?,?,?)",
                (tc, f"Title {tc}", f"Title {tc}", "movie", 2000, 100, "Drama", 1 if tc in watched else 0),
            )
        conn.commit()
        return conn

    def test_removes_target_row_only(self, tmp_path):
        csv_path = tmp_path / "user_ratings.csv"
        self._write_csv(csv_path)
        conn = self._make_db(tmp_path / "test.db", watched={"tt0000001", "tt0000003"})

        from watched_csv import sync_watched_csv_from_db
        sync_watched_csv_from_db(conn, str(csv_path))

        content = csv_path.read_text(encoding="utf-8")
        assert "tt0000002" not in content
        assert "tt0000001" in content
        assert "tt0000003" in content

    def test_preserves_exact_formatting_of_untouched_rows(self, tmp_path):
        csv_path = tmp_path / "user_ratings.csv"
        self._write_csv(csv_path)
        conn = self._make_db(tmp_path / "test.db", watched={"tt0000001", "tt0000003"})

        from watched_csv import sync_watched_csv_from_db
        sync_watched_csv_from_db(conn, str(csv_path))

        raw = csv_path.read_text(encoding="utf-8", newline="")
        # Row 1 is untouched (before the removed row) — must survive byte-for-byte.
        assert self.ROW1 in raw
        # \r\n line endings must survive, not be collapsed to \n.
        assert "\r\n" in raw

    def test_kept_rows_position_is_not_renumbered(self, tmp_path):
        """Deliberately different from the pre-R2 behavior: Position is
        no longer renumbered after a removal (see class docstring)."""
        csv_path = tmp_path / "user_ratings.csv"
        self._write_csv(csv_path)
        conn = self._make_db(tmp_path / "test.db", watched={"tt0000001", "tt0000003"})

        from watched_csv import sync_watched_csv_from_db
        sync_watched_csv_from_db(conn, str(csv_path))

        rows = list(csv.DictReader(csv_path.read_text(encoding="utf-8").splitlines()))
        assert [r["Const"] for r in rows] == ["tt0000001", "tt0000003"]
        assert [r["Position"] for r in rows] == ["1", "3"], (
            "surviving rows keep their original Position — gaps after a "
            "removal are expected, not a bug"
        )

    def test_no_watched_state_change_is_a_no_op_for_surviving_rows(self, tmp_path):
        csv_path = tmp_path / "user_ratings.csv"
        self._write_csv(csv_path)
        conn = self._make_db(tmp_path / "test.db", watched={"tt0000001", "tt0000002", "tt0000003"})

        from watched_csv import sync_watched_csv_from_db
        sync_watched_csv_from_db(conn, str(csv_path))

        raw = csv_path.read_text(encoding="utf-8", newline="")
        assert self.ROW1 in raw
        assert self.ROW2 in raw
        assert self.ROW3 in raw


class TestPersonWikidataApiExposure:
    """Regression coverage for: the person-level Wikidata pipeline (P27
    citizenship, P570/P1196/P509 death details, P22/25/etc relations,
    P106 occupations, P166/P1411 awards) was built and tested this
    session, but /api/person/{nconst} never queried any of the tables it
    writes to — none of it was reachable from the UI. Verified live
    against Bruno Ganz (nm0004486) before writing these: citizenship,
    deathDetails, occupations, and 15 awards all came back correctly."""

    def _conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        return conn

    def test_get_person_citizenship_returns_labels(self):
        import server as srv
        conn = self._conn()
        conn.execute("CREATE TABLE person_citizenship (nconst TEXT, country_qid TEXT, country_label TEXT)")
        conn.execute("INSERT INTO person_citizenship VALUES ('nm1', 'Q39', 'Switzerland')")
        assert srv._get_person_citizenship(conn, "nm1") == ["Switzerland"]

    def test_get_person_citizenship_missing_table_returns_empty(self):
        import server as srv
        conn = self._conn()
        assert srv._get_person_citizenship(conn, "nm1") == []

    def test_get_person_death_details_shape(self):
        import server as srv
        conn = self._conn()
        conn.execute("""
            CREATE TABLE person_death_details (
                nconst TEXT PRIMARY KEY, death_date TEXT,
                manner_of_death_label TEXT, cause_of_death_label TEXT
            )
        """)
        conn.execute(
            "INSERT INTO person_death_details VALUES ('nm1', '2019-02-16', 'natural causes', 'small intestine cancer')"
        )
        result = srv._get_person_death_details(conn, "nm1")
        assert result == {
            "date": "2019-02-16", "manner": "natural causes", "cause": "small intestine cancer",
        }

    def test_get_person_death_details_none_when_all_fields_empty(self):
        import server as srv
        conn = self._conn()
        conn.execute("""
            CREATE TABLE person_death_details (
                nconst TEXT PRIMARY KEY, death_date TEXT,
                manner_of_death_label TEXT, cause_of_death_label TEXT
            )
        """)
        conn.execute("INSERT INTO person_death_details VALUES ('nm1', NULL, NULL, NULL)")
        assert srv._get_person_death_details(conn, "nm1") is None

    def test_get_person_relations_resolves_type_labels_and_nconst(self):
        import server as srv
        conn = self._conn()
        conn.execute("""
            CREATE TABLE person_relations (
                nconst TEXT, relation_type TEXT, related_qid TEXT,
                related_label TEXT, related_nconst TEXT
            )
        """)
        conn.execute("INSERT INTO person_relations VALUES ('nm1', 'spouse', 'Q1', 'Some Spouse', 'nm2')")
        conn.execute("INSERT INTO person_relations VALUES ('nm1', 'father', 'Q2', 'Some Father', NULL)")
        result = srv._get_person_relations(conn, "nm1")
        by_type = {r["type"]: r for r in result}
        assert by_type["spouse"] == {
            "type": "spouse", "typeLabel": "Spouse", "label": "Some Spouse", "nconst": "nm2",
        }
        assert by_type["father"]["nconst"] is None

    def test_get_person_awards_shape_matches_title_awards(self):
        import server as srv
        conn = self._conn()
        conn.execute("""
            CREATE TABLE person_awards (
                nconst TEXT, award_label TEXT, result TEXT,
                ceremony_label TEXT, year TEXT
            )
        """)
        conn.execute("INSERT INTO person_awards VALUES ('nm1', 'Best Actor', 'won', 'Some Ceremony', '2015')")
        result = srv._get_person_awards(conn, "nm1")
        assert result == [
            {"award": "Best Actor", "result": "won", "ceremony": "Some Ceremony", "year": "2015"}
        ]

    def test_get_person_occupations_returns_sorted_labels(self):
        import server as srv
        conn = self._conn()
        conn.execute("CREATE TABLE person_occupations (nconst TEXT, occupation_qid TEXT, occupation_label TEXT)")
        conn.execute("INSERT INTO person_occupations VALUES ('nm1', 'Q1', 'director')")
        conn.execute("INSERT INTO person_occupations VALUES ('nm1', 'Q2', 'actor')")
        assert srv._get_person_occupations(conn, "nm1") == ["actor", "director"]

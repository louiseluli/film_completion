"""API-level tests for Part 2 Repair R3-1: the GET filmography endpoint
must be read-only (no more silent complete_person_filmography() side
effect), and POST /api/enrich/person/{nconst} must apply supplemental
credit writes + the filmography_completed flag as one coherent
transaction.

Regression coverage: the live mixed-principals footprint grew from 154
to 203 rows during the Part 2 audit specifically because of the GET side
effect (confirmed in R3-1A) — this is the fix that makes that impossible
going forward.
"""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest


def _seed_db(db_path, *, tmdb_id=555, filmography_completed=0):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
            titleType TEXT, isAdult INTEGER DEFAULT 0, startYear INTEGER,
            endYear INTEGER, runtimeMinutes INTEGER, genres TEXT,
            isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
        CREATE TABLE principals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL, nconst TEXT NOT NULL,
            ordering INTEGER, category TEXT, job TEXT, characters TEXT
        );
        CREATE TABLE crew (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL, nconst TEXT NOT NULL, role TEXT NOT NULL
        );
    """)
    conn.execute(
        "INSERT INTO titles VALUES ('tt0001','Movie One','Movie One','movie',0,2000,NULL,100,'Drama',0)"
    )
    conn.execute("INSERT INTO persons VALUES ('nm0001','Test Person')")
    conn.execute(
        "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
        "VALUES ('tt0001','nm0001',1,'actor',NULL,'[\"Hero\"]')"
    )
    conn.commit()
    conn.close()

    from db_migrations import apply_migrations
    import pipeline.enrich as enrich_module

    conn = sqlite3.connect(db_path)
    apply_migrations(conn)
    enrich_module.ensure_schema(conn)
    conn.execute(
        "INSERT INTO person_enrichment (nconst, tmdb_id, filmography_completed) VALUES (?,?,?)",
        ("nm0001", tmdb_id, filmography_completed),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def api(tmp_path):
    db_path = str(tmp_path / "test.db")
    _seed_db(db_path)

    import server as srv
    original_db = srv.DB_PATH
    srv.DB_PATH = db_path

    from starlette.testclient import TestClient
    with TestClient(srv.app) as client:
        yield client, db_path

    srv.DB_PATH = original_db


class TestGetFilmographyIsReadOnly:
    """Section 18 of the R3-1B order."""

    def test_get_does_not_invoke_completion(self, api):
        client, db_path = api
        import pipeline.enrich as enrich

        with mock.patch.object(enrich, "complete_person_filmography") as mocked:
            resp = client.get("/api/person/nm0001/filmography")

        assert resp.status_code == 200
        mocked.assert_not_called()

    def test_principals_unchanged_after_get(self, api):
        client, db_path = api
        conn = sqlite3.connect(db_path)
        before = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        conn.close()

        client.get("/api/person/nm0001/filmography")

        conn = sqlite3.connect(db_path)
        after = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        conn.close()
        assert after == before

    def test_supplemental_table_unchanged_after_get(self, api):
        client, db_path = api
        client.get("/api/person/nm0001/filmography")

        conn = sqlite3.connect(db_path)
        count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert count == 0

    def test_filmography_completed_flag_unchanged_after_get(self, api):
        client, db_path = api
        client.get("/api/person/nm0001/filmography")

        conn = sqlite3.connect(db_path)
        flag = conn.execute(
            "SELECT filmography_completed FROM person_enrichment WHERE nconst='nm0001'"
        ).fetchone()[0]
        conn.close()
        assert flag == 0

    def test_get_still_returns_existing_canonical_rows(self, api):
        client, db_path = api
        resp = client.get("/api/person/nm0001/filmography")
        body = resp.json()
        assert body["films"][0]["tconst"] == "tt0001"


class TestPostEnrichPersonAtomicity:
    """Section 19 of the R3-1B order."""

    def test_a_successful_completion_persists_credits_and_flag(self, api):
        client, db_path = api
        import pipeline.enrich as enrich

        with mock.patch.object(enrich, "enrich_person", return_value={"nconst": "nm0001"}), \
             mock.patch.object(enrich, "tmdb_person_detail", return_value={
                "id": 555,
                "movie_credits": {"cast": [{"id": 9002, "character": "Villain", "order": 1}], "crew": []},
             }), \
             mock.patch.object(enrich, "tmdb_movie_external_ids", return_value={"imdb_id": "tt0002"}):
            conn = sqlite3.connect(db_path)
            conn.execute("INSERT INTO titles VALUES ('tt0002','Movie Two','Movie Two','movie',0,2001,NULL,90,'Comedy',0)")
            conn.commit()
            conn.close()

            resp = client.post("/api/enrich/person/nm0001")

        assert resp.status_code == 200
        assert resp.json()["filmographyAdded"] == 1

        conn = sqlite3.connect(db_path)
        supp = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        flag = conn.execute(
            "SELECT filmography_completed FROM person_enrichment WHERE nconst='nm0001'"
        ).fetchone()[0]
        conn.close()
        assert supp == 1
        assert flag == 1

    def test_b_completion_raising_rolls_back_credits_and_flag(self, api):
        client, db_path = api
        import pipeline.enrich as enrich

        # TestClient re-raises server exceptions by default (useful for
        # catching bugs) rather than returning a 500 response — the point
        # of this test is the DB state after the exception, not the HTTP
        # status code, so we just need the exception to have actually
        # propagated (proving no exception-swallowing hides the failure).
        with mock.patch.object(enrich, "enrich_person", return_value={"nconst": "nm0001"}), \
             mock.patch.object(enrich, "complete_person_filmography", side_effect=RuntimeError("boom")), \
             pytest.raises(RuntimeError, match="boom"):
            client.post("/api/enrich/person/nm0001")

        conn = sqlite3.connect(db_path)
        supp = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        flag = conn.execute(
            "SELECT filmography_completed FROM person_enrichment WHERE nconst='nm0001'"
        ).fetchone()[0]
        conn.close()
        assert supp == 0, "a completion failure must roll back any partial supplemental writes"
        assert flag == 0, "flag must NOT be set if completion raised"

    def test_b2_enrich_person_own_commit_survives_a_later_completion_failure(self, api):
        """Controller gate section 10: enrich_person() commits its own
        writes BEFORE complete_person_filmography() runs — that earlier
        commit is a separate guarantee from the credits+flag atomicity
        and must NOT be expected to roll back just because completion
        later raises. Runs the REAL enrich_person() (only its outbound
        TMDB HTTP calls are mocked) so its real internal conn.commit()
        executes, then proves that write survives an unrelated later
        failure — distinguishing guarantee A (enrich_person itself,
        already committed) from guarantee B (credits+flag together)."""
        client, db_path = api
        import pipeline.enrich as enrich

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={
                "person_results": [{"id": 555}]}), \
             mock.patch.object(enrich, "tmdb_person_detail", return_value={
                "biography": "A real biography.", "also_known_as": [],
                "images": {"profiles": []},
             }), \
             mock.patch.object(enrich, "complete_person_filmography",
                                side_effect=RuntimeError("boom")), \
             pytest.raises(RuntimeError, match="boom"):
            client.post("/api/enrich/person/nm0001")

        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT tmdb_id, biography, filmography_completed "
            "FROM person_enrichment WHERE nconst='nm0001'"
        ).fetchone()
        conn.close()
        assert row[0] == 555, "enrich_person's own commit must survive the later failure"
        assert row[1] == "A real biography.", "enrich_person's own commit must survive the later failure"
        assert row[2] == 0, "the flag itself is still part of the credits+flag transaction (B), unset on failure"

    def test_c_zero_new_rows_still_marks_completed(self, api):
        """The flag means attempted/completed, not 'added at least one
        row' — a person with no missing TMDB credits still completes
        normally."""
        client, db_path = api
        import pipeline.enrich as enrich

        with mock.patch.object(enrich, "enrich_person", return_value={"nconst": "nm0001"}), \
             mock.patch.object(enrich, "tmdb_person_detail", return_value={
                "id": 555, "movie_credits": {"cast": [], "crew": []},
             }):
            resp = client.post("/api/enrich/person/nm0001")

        assert resp.status_code == 200
        assert resp.json()["filmographyAdded"] == 0

        conn = sqlite3.connect(db_path)
        flag = conn.execute(
            "SELECT filmography_completed FROM person_enrichment WHERE nconst='nm0001'"
        ).fetchone()[0]
        conn.close()
        assert flag == 1


class TestTitleDetailCastDeterministicOrdering:
    """Controller gate section 8 (+ final pre-commit correction): canonical
    rows must sort first (by IMDb ordering), supplemental rows after (by
    source_order when present, then source_credit_id), and — critically —
    recovered legacy rows (origin='legacy_principals_recovery', what the
    203-row repair will produce) deliberately have BOTH source_order AND
    source_credit_id NULL, so ties among those must still resolve
    deterministically via the final nconst/category/job/characters
    semantic fallback rather than incidental row-storage order."""

    def _seed(self, db_path):
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
                titleType TEXT, isAdult INTEGER DEFAULT 0, startYear INTEGER,
                endYear INTEGER, runtimeMinutes INTEGER, genres TEXT,
                isWatched INTEGER DEFAULT 0
            );
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
            CREATE TABLE principals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, nconst TEXT NOT NULL,
                ordering INTEGER, category TEXT, job TEXT, characters TEXT
            );
            CREATE TABLE crew (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, nconst TEXT NOT NULL, role TEXT NOT NULL
            );
            CREATE TABLE title_akas (
                titleId TEXT, ordering INTEGER, title TEXT, region TEXT,
                language TEXT, types TEXT, isOriginalTitle INTEGER
            );
        """)
        conn.execute("INSERT INTO titles VALUES "
                      "('tt0001','Movie One','Movie One','movie',0,2000,NULL,100,'Drama',0)")
        for nc, name in [
            ("nm0001", "Canon Two"), ("nm0002", "Canon One"),
            ("nm0003", "Supp Ordered Two"), ("nm0004", "Supp Ordered One"),
            ("nm0005", "Supp Tie B"), ("nm0006", "Supp Tie A"),
            ("nm0007", "Supp Recovered A"), ("nm0008", "Supp Recovered B"),
        ]:
            conn.execute("INSERT INTO persons VALUES (?,?)", (nc, name))
        # Two canonical rows — ordering 2 then 1, must sort by ordering (1,2)
        conn.execute("INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
                      "VALUES ('tt0001','nm0001',2,'actor',NULL,NULL)")
        conn.execute("INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
                      "VALUES ('tt0001','nm0002',1,'actor',NULL,NULL)")
        conn.commit()
        conn.close()

        from db_migrations import apply_migrations
        import pipeline.enrich as enrich_module
        conn = sqlite3.connect(db_path)
        apply_migrations(conn)
        enrich_module.ensure_schema(conn)  # title_enrichment/person_enrichment/etc.
        # Two supplemental rows with distinct source_order (2 then 1) —
        # must sort after canonical, by source_order (1,2).
        conn.execute("""INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0003','actor',NULL,NULL,'tmdb',NULL,'cccc',2,
                    'person_filmography_completion','2026-01-01')""")
        conn.execute("""INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0004','actor',NULL,NULL,'tmdb',NULL,'dddd',1,
                    'person_filmography_completion','2026-01-01')""")
        # Two supplemental crew rows with NULL source_order (ties) —
        # must still resolve deterministically via source_credit_id.
        conn.execute("""INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0005','producer','Producer',NULL,'tmdb',NULL,'bbbb',NULL,
                    'person_filmography_completion','2026-01-01')""")
        conn.execute("""INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0006','producer','Producer',NULL,'tmdb',NULL,'aaaa',NULL,
                    'person_filmography_completion','2026-01-01')""")
        # Two RECOVERED legacy rows — source_order=NULL, source_credit_id=NULL,
        # AND characters=NULL, exactly what origin='legacy_principals_recovery'
        # produces for the real 203-row repair. Deliberately inserted in
        # REVERSE lexical nconst order (nm0008 before nm0007) to prove the
        # API's returned order comes from the query's fallback, not insertion
        # order or physical storage order.
        conn.execute("""INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0008','actor',NULL,NULL,'tmdb',NULL,NULL,NULL,
                    'legacy_principals_recovery','2026-01-01')""")
        conn.execute("""INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0007','actor',NULL,NULL,'tmdb',NULL,NULL,NULL,
                    'legacy_principals_recovery','2026-01-01')""")
        conn.commit()
        conn.close()

    def test_canonical_first_then_supplemental_ordering_is_deterministic(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        self._seed(db_path)

        import server as srv
        original_db = srv.DB_PATH
        srv.DB_PATH = db_path
        try:
            from starlette.testclient import TestClient
            with TestClient(srv.app) as client:
                resp = client.get("/api/title/tt0001")
        finally:
            srv.DB_PATH = original_db

        assert resp.status_code == 200
        cast = resp.json()["cast"]
        nconsts = [c["nconst"] for c in cast]

        # Canonical rows first, by real IMDb ordering (nm0002 ord=1, nm0001 ord=2)
        assert nconsts[:2] == ["nm0002", "nm0001"]
        assert cast[0]["creditSource"] == "imdb"
        assert cast[1]["creditSource"] == "imdb"

        # Supplemental with source_order next, ordered 1 then 2
        assert nconsts[2:4] == ["nm0004", "nm0003"]
        assert cast[2]["creditSource"] == "tmdb"

        # Recovered-legacy rows (source_order AND source_credit_id both
        # NULL — exactly what the 203-row repair produces) tie all the way
        # down to the nconst fallback: inserted as nm0008-then-nm0007
        # (reverse lexical), must come back nm0007-then-nm0008 regardless
        # of insertion order, and sort ahead of rows that DO have a
        # source_credit_id (NULL sorts first in SQLite's default ASC).
        assert nconsts[4:6] == ["nm0007", "nm0008"]

        # Supplemental with NULL source_order but a real source_credit_id
        # resolved deterministically by that id ('aaaa' < 'bbbb')
        assert nconsts[6:8] == ["nm0006", "nm0005"]

        # Running it again must produce the exact same order (not incidental).
        import server as srv2
        srv2.DB_PATH = db_path
        try:
            from starlette.testclient import TestClient
            with TestClient(srv2.app) as client:
                resp2 = client.get("/api/title/tt0001")
        finally:
            srv2.DB_PATH = original_db
        assert [c["nconst"] for c in resp2.json()["cast"]] == nconsts

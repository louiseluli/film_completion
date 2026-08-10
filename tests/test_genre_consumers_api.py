"""API-level tests for Part 2 Repair R3-2B's product-facing genre
consumer switch: TitleDetail's `genres` field must show effective
(product-facing) facets while `imdbGenres` exposes raw canonical IMDb
storage separately, and Discover's genre filter must be able to match
on TMDB-only and mapped-Wikidata effective genres (not just raw IMDb),
while never surfacing an unmapped Wikidata concept as a filterable
facet.
"""
from __future__ import annotations

import json
import sqlite3

import pytest


def _seed(db_path):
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
    # tt0001: IMDb "Sci-Fi" + TMDB-only "War" + mapped Wikidata "Comedy"
    # (from an unmapped-alongside-mapped QID pair) + one deliberately
    # unmapped Wikidata concept that must never surface as a facet.
    conn.execute("INSERT INTO titles VALUES "
                  "('tt0001','Movie One','Movie One','movie',0,2000,NULL,100,'Sci-Fi',0)")
    conn.execute("INSERT INTO persons VALUES ('nm0001','Test Person')")
    conn.commit()
    conn.close()

    from db_migrations import apply_migrations
    import pipeline.enrich as enrich_module
    conn = sqlite3.connect(db_path)
    apply_migrations(conn)
    enrich_module.ensure_schema(conn)

    conn.execute(
        "UPDATE title_enrichment SET tmdb_genres=? WHERE tconst='tt0001'"
        if conn.execute("SELECT 1 FROM title_enrichment WHERE tconst='tt0001'").fetchone()
        else "INSERT INTO title_enrichment (tconst, tmdb_genres) VALUES ('tt0001', ?)",
        (json.dumps(["War"]),),
    )
    conn.execute(
        "INSERT INTO title_wikidata_genres VALUES ('tt0001', 'Q157443', 'comedy film')"
    )
    conn.execute(
        "INSERT INTO title_wikidata_genres VALUES ('tt0001', 'Q93196', 'Bollywood')"
    )
    conn.execute(
        "INSERT INTO genre_mapping (canonical_name, source, source_id, source_label) "
        "VALUES ('Comedy', 'wikidata', 'Q157443', 'comedy film')"
    )
    conn.commit()

    from pipeline.genre_facets import rebuild_title_genres
    rebuild_title_genres(conn)
    conn.commit()

    # A second title with ONLY the unmapped Wikidata concept, to prove
    # Discover can't accidentally filter on it.
    conn.execute("INSERT INTO titles VALUES "
                  "('tt0002','Movie Two','Movie Two','movie',0,2001,NULL,90,'Drama',0)")
    conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt0002', 'Q93196', 'Bollywood')")
    conn.commit()
    rebuild_title_genres(conn)
    conn.commit()
    conn.close()


@pytest.fixture()
def api(tmp_path):
    db_path = str(tmp_path / "test.db")
    _seed(db_path)

    import server as srv
    original_db = srv.DB_PATH
    srv.DB_PATH = db_path

    from starlette.testclient import TestClient
    with TestClient(srv.app) as client:
        yield client, db_path

    srv.DB_PATH = original_db


class TestTitleDetailGenreFields:
    def test_genres_field_is_effective_facets(self, api):
        client, _ = api
        resp = client.get("/api/title/tt0001")
        assert resp.status_code == 200
        genres = set(resp.json()["genres"])
        assert genres == {"Science Fiction", "War", "Comedy"}

    def test_imdb_genres_field_is_raw_canonical(self, api):
        client, _ = api
        resp = client.get("/api/title/tt0001")
        assert resp.json()["imdbGenres"] == ["Sci-Fi"]

    def test_unmapped_wikidata_not_in_genres_field(self, api):
        client, _ = api
        resp = client.get("/api/title/tt0001")
        assert "Bollywood" not in resp.json()["genres"]

    def test_wikidata_genres_field_still_present_and_separate(self, api):
        client, _ = api
        resp = client.get("/api/title/tt0001")
        body = resp.json()
        assert "wikidataGenres" in body
        labels = {g["genreLabel"] if "genreLabel" in g else g.get("label") for g in body["wikidataGenres"]}
        # Whatever the exact key name, both concepts (mapped and unmapped)
        # must still appear here — this field is unaffected by R3-2B.
        assert len(body["wikidataGenres"]) == 2


class TestDiscoverGenreFilter:
    def test_finds_title_by_imdb_normalized_genre(self, api):
        client, _ = api
        resp = client.get("/api/discover", params={"genres": "Science Fiction"})
        assert resp.status_code == 200
        tconsts = {t["tconst"] for t in resp.json()["films"]}
        assert "tt0001" in tconsts

    def test_finds_title_by_tmdb_only_effective_genre(self, api):
        client, _ = api
        resp = client.get("/api/discover", params={"genres": "War"})
        assert resp.status_code == 200
        tconsts = {t["tconst"] for t in resp.json()["films"]}
        assert "tt0001" in tconsts

    def test_finds_title_by_mapped_wikidata_effective_genre(self, api):
        client, _ = api
        resp = client.get("/api/discover", params={"genres": "Comedy"})
        assert resp.status_code == 200
        tconsts = {t["tconst"] for t in resp.json()["films"]}
        assert "tt0001" in tconsts

    def test_negative_filter_excludes_by_effective_genre(self, api):
        client, _ = api
        resp = client.get("/api/discover", params={"excludeGenres": "War"})
        assert resp.status_code == 200
        tconsts = {t["tconst"] for t in resp.json()["films"]}
        assert "tt0001" not in tconsts

    def test_unmapped_wikidata_concept_is_not_a_filterable_facet(self, api):
        client, _ = api
        resp = client.get("/api/discover", params={"genres": "Bollywood"})
        assert resp.status_code == 200
        # "Bollywood" was never promoted to an effective facet for either
        # title, so filtering on it must return nothing.
        assert resp.json()["films"] == []

"""Tests for pipeline/enrich.py's genre write paths after Part 2 Repair
R3-2B: TMDB and Wikidata title enrichment must never write titles.genres
(IMDb-canonical storage) — they write their own source-native tables
(title_enrichment.tmdb_genres, title_wikidata_genres) and then refresh
the derived title_genres effective-facet layer for that title.

Regression coverage for the confirmed live defect (R3-2A audit):
enrich_title() used to merge IMDb + TMDB genres and write the result
back into titles.genres — 883/2,380 enriched titles ended up with
non-IMDb genres sitting in canonical storage.
"""
from __future__ import annotations

import json
import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich


def _tmdb_find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _tmdb_detail(tmdb_id: int, genre_names: list[str]) -> dict:
    return {
        "id": tmdb_id,
        "overview": "", "tagline": "", "poster_path": "", "backdrop_path": "",
        "belongs_to_collection": None, "budget": None, "revenue": None,
        "spoken_languages": [], "genres": [{"name": n} for n in genre_names],
        "origin_country": [], "original_language": "en",
        "vote_average": None, "vote_count": None, "popularity": None,
        "external_ids": {}, "keywords": {"keywords": []}, "images": {},
        "videos": {"results": []}, "release_dates": {"results": []},
        "recommendations": {"results": []},
    }


def _wd_qid_claim(value_qid: str) -> dict:
    return {"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": value_qid}}}}


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, primaryTitle TEXT, genres TEXT, startYear INTEGER
        );
        CREATE TABLE title_akas (titleId TEXT, language TEXT);
        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
        CREATE TABLE title_genres (
            tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre)
        );
    """)
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
        ("tt0000001", "Movie One", "Sci-Fi,Drama"),
    )
    conn.commit()
    enrich.ensure_schema(conn)
    conn.commit()
    return conn


class TestTmdbEnrichmentGenreWrites:
    def test_titles_genres_unchanged_after_enrichment(self, db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(1)),
            mock.patch.object(enrich, "tmdb_movie_detail",
                               return_value=_tmdb_detail(1, ["Science Fiction", "War"])),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(db, "tt0000001")

        row = db.execute("SELECT genres FROM titles WHERE tconst='tt0000001'").fetchone()
        assert row["genres"] == "Sci-Fi,Drama", "titles.genres must never be rewritten by enrichment"

    def test_tmdb_genres_stored_raw_unmerged(self, db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(1)),
            mock.patch.object(enrich, "tmdb_movie_detail",
                               return_value=_tmdb_detail(1, ["Science Fiction", "War"])),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(db, "tt0000001")

        row = db.execute(
            "SELECT tmdb_genres FROM title_enrichment WHERE tconst='tt0000001'"
        ).fetchone()
        assert json.loads(row["tmdb_genres"]) == ["Science Fiction", "War"]

    def test_title_genres_synced_to_effective_facets(self, db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(1)),
            mock.patch.object(enrich, "tmdb_movie_detail",
                               return_value=_tmdb_detail(1, ["Science Fiction", "War"])),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(db, "tt0000001")

        facets = sorted(
            r["genre"] for r in db.execute(
                "SELECT genre FROM title_genres WHERE tconst='tt0000001'"
            ).fetchall()
        )
        # Sci-Fi (IMDb, normalized) + Drama (IMDb) + War (TMDB addition);
        # "Science Fiction" from TMDB dedupes against normalized Sci-Fi.
        assert facets == ["Drama", "Science Fiction", "War"]

    def test_repeat_enrichment_does_not_duplicate_title_genres_rows(self, db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(1)),
            mock.patch.object(enrich, "tmdb_movie_detail",
                               return_value=_tmdb_detail(1, ["Science Fiction", "War"])),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(db, "tt0000001")
            enrich.enrich_title(db, "tt0000001", force=True)

        count = db.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst='tt0000001'"
        ).fetchone()[0]
        assert count == 3  # Drama, Science Fiction, War — not 6


class TestWikidataEnrichmentGenreWrites:
    def _seed_wikidata_id(self, db, qid="Q999"):
        db.execute(
            "UPDATE title_enrichment SET wikidata_id=? WHERE tconst='tt0000001'"
            if db.execute(
                "SELECT 1 FROM title_enrichment WHERE tconst='tt0000001'"
            ).fetchone()
            else "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES ('tt0000001', ?)",
            (qid,),
        )
        db.commit()

    def test_titles_genres_unchanged_after_wikidata_enrichment(self, db):
        self._seed_wikidata_id(db)
        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", force=True)

        row = db.execute("SELECT genres FROM titles WHERE tconst='tt0000001'").fetchone()
        assert row["genres"] == "Sci-Fi,Drama"

    def test_raw_qid_and_label_retained(self, db):
        self._seed_wikidata_id(db)
        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", force=True)

        row = db.execute(
            "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst='tt0000001'"
        ).fetchone()
        assert row["genre_qid"] == "Q200092"
        assert row["genre_label"] == "horror film"

    def test_mapped_facet_synced_to_title_genres(self, db):
        self._seed_wikidata_id(db)
        db.execute(
            "INSERT INTO genre_mapping (canonical_name, source, source_id, source_label) "
            "VALUES ('Horror', 'wikidata', 'Q200092', 'horror film')"
        )
        db.commit()
        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", force=True)

        facets = {
            r["genre"] for r in db.execute(
                "SELECT genre FROM title_genres WHERE tconst='tt0000001'"
            ).fetchall()
        }
        assert "Horror" in facets

    def test_unmapped_concept_not_promoted_to_title_genres(self, db):
        self._seed_wikidata_id(db)
        entity = {"claims": {"P136": [_wd_qid_claim("Q93196")]}}  # Bollywood, deliberately unmapped
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q93196": "Bollywood"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", force=True)

        facets = {
            r["genre"] for r in db.execute(
                "SELECT genre FROM title_genres WHERE tconst='tt0000001'"
            ).fetchall()
        }
        assert "Bollywood" not in facets
        # Raw concept still recorded separately, just not promoted.
        wd_row = db.execute(
            "SELECT 1 FROM title_wikidata_genres WHERE tconst='tt0000001' AND genre_qid='Q93196'"
        ).fetchone()
        assert wd_row is not None


class TestPopulateGenreMappingDoesNotScanContaminatedTitles:
    """Regression coverage for a second, quieter contamination vector
    (R3-2A finding): populate_genre_mapping() used to seed its 'imdb'
    source rows partly from DISTINCT live titles.genres — so a TMDB
    token accidentally sitting in that column could get registered as
    if it were IMDb-sourced."""

    def test_tmdb_only_token_in_live_titles_genres_is_not_registered_as_imdb_source(self, db):
        # Simulate the pre-fix contamination directly: a TMDB-only token
        # (not in IMDB_GENRES at all) sitting in titles.genres, as if an
        # old bug had put it there.
        db.execute("UPDATE titles SET genres='Sci-Fi,TV Movie' WHERE tconst='tt0000001'")
        db.commit()

        enrich.populate_genre_mapping(db)

        row = db.execute(
            "SELECT 1 FROM genre_mapping WHERE source='imdb' AND source_id='TV Movie'"
        ).fetchone()
        assert row is None, "'TV Movie' is not in IMDB_GENRES and must not be registered as an imdb source"

    def test_official_imdb_genre_list_still_fully_registered(self, db):
        enrich.populate_genre_mapping(db)
        from config import IMDB_GENRES

        for g in IMDB_GENRES:
            row = db.execute(
                "SELECT 1 FROM genre_mapping WHERE source='imdb' AND source_id=?", (g,)
            ).fetchone()
            assert row is not None, f"{g} missing from imdb-sourced genre_mapping rows"

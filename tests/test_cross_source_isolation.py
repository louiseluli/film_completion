"""Batch 2 §25: one integrated title run through all four bulk-safe
sources in sequence (TMDB identity -> TMDB full detail -> Wikidata full
-> DDD -> Cinemorgue), with every source response mocked, snapshotting
unrelated tables after each step. Proves no source mutates another
source's storage, IMDb canonical tables are never touched, and
title_genres stays frozen throughout when genre sync is disabled."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.cinemorgue as cm
import pipeline.enrich as enrich
from pipeline.cinemorgue_attempts import apply_cinemorgue_attempts_schema
from pipeline.ddd_attempts import apply_ddd_attempts_schema
from pipeline.wikidata_full_attempts import apply_wikidata_full_attempts_schema

TCONST = "tt0068646"

ALL_TABLES = (
    "titles",
    "title_enrichment", "title_keywords", "title_images", "title_videos",
    "title_certifications", "title_recommendations",
    "title_genres",
    "title_wikidata_genres", "title_wikidata_themes", "title_wikidata_assessments",
    "title_awards", "title_review_scores",
    "title_triggers",
    "cinemorgue_deaths", "cinemorgue_death_categories",
)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
            titleType TEXT, genres TEXT, startYear INTEGER, isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE title_akas (titleId TEXT, language TEXT);
        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
        CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
    """)
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, genres, startYear, isWatched) "
        "VALUES (?, 'The Godfather', 'The Godfather', 'movie', 'Crime,Drama', 1972, 1)",
        (TCONST,),
    )
    conn.commit()
    enrich.ensure_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_cinemorgue_attempts_schema(conn)
    cm.ensure_schema(conn)
    conn.commit()
    yield conn
    conn.close()


def _snapshot(conn, exclude=()):
    snap = {}
    for table in ALL_TABLES:
        if table in exclude:
            continue
        snap[table] = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
    return snap


def _canonical_titles_row(conn):
    return dict(conn.execute("SELECT * FROM titles WHERE tconst=?", (TCONST,)).fetchone())


class TestCrossSourceIsolation:
    def test_full_sequence_isolation(self, db):
        canonical_before = _canonical_titles_row(db)

        # ── Step 1: TMDB identity resolution ──
        before = _snapshot(db, exclude=("title_enrichment",))
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": [{"id": 238}]}):
            result = enrich.resolve_title_tmdb_identity(db, TCONST)
        assert result.outcome == "matched"
        after = _snapshot(db, exclude=("title_enrichment",))
        assert before == after, "TMDB identity resolution touched a table it doesn't own"
        assert _canonical_titles_row(db) == canonical_before

        # ── Step 2: TMDB full detail ──
        before = _snapshot(db, exclude=(
            "title_enrichment", "title_keywords", "title_images",
            "title_videos", "title_certifications", "title_recommendations",
        ))
        detail = {
            "overview": "A crime family epic.", "tagline": "", "poster_path": "/p.jpg",
            "backdrop_path": "/b.jpg", "belongs_to_collection": None, "budget": 6000000,
            "revenue": 250000000, "spoken_languages": [{"iso_639_1": "en", "english_name": "English"}],
            "genres": [{"name": "Crime"}, {"name": "Drama"}], "origin_country": ["US"],
            "original_language": "en", "vote_average": 8.7, "vote_count": 18000, "popularity": 100.0,
            "external_ids": {"wikidata_id": "Q47703"},
            "keywords": {"keywords": [{"id": 1, "name": "mafia"}]},
            "images": {"backdrops": [], "posters": [], "logos": []},
            "videos": {"results": []}, "release_dates": {"results": []}, "recommendations": {"results": []},
        }
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            full_result = enrich.enrich_title_full_detail(db, TCONST, sync_effective_genres=False)
        assert full_result.outcome == "success"
        after = _snapshot(db, exclude=(
            "title_enrichment", "title_keywords", "title_images",
            "title_videos", "title_certifications", "title_recommendations",
        ))
        assert before == after, "TMDB full detail touched a table it doesn't own"
        assert _canonical_titles_row(db) == canonical_before
        assert db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0] == 0

        # ── Step 3: Wikidata full pass ──
        before = _snapshot(db, exclude=(
            "title_wikidata_genres", "title_wikidata_themes", "title_wikidata_assessments",
            "title_awards", "title_review_scores",
        ))
        wd_entity = {
            "claims": {
                "P136": [{"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": "Q959790"}}}}],
            }
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=wd_entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q959790": "crime film"}),
        ):
            wd_ok = enrich.enrich_title_wikidata(db, TCONST, sync_effective_genres=False)
        assert wd_ok is True
        after = _snapshot(db, exclude=(
            "title_wikidata_genres", "title_wikidata_themes", "title_wikidata_assessments",
            "title_awards", "title_review_scores",
        ))
        assert before == after, "Wikidata full pass touched a table it doesn't own"
        assert _canonical_titles_row(db) == canonical_before
        assert db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0] == 0
        # TMDB's own tables from step 2 are untouched by Wikidata.
        assert db.execute("SELECT COUNT(*) FROM title_keywords WHERE tconst=?", (TCONST,)).fetchone()[0] == 1

        # ── Step 4: DDD ──
        before = _snapshot(db, exclude=("title_triggers",))
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 7, "imdbId": TCONST}]}),
            mock.patch.object(enrich, "ddd_media", return_value={"topicItemStats": [
                {"TopicId": 1, "yesSum": 3, "noSum": 0, "TopicCategory": {"name": "Violence"},
                 "doesName": "Someone dies", "slug": "someone-dies", "comment": ""},
            ]}),
        ):
            ddd_result = enrich.enrich_title_ddd(db, TCONST)
        assert ddd_result.outcome == "matched"
        after = _snapshot(db, exclude=("title_triggers",))
        assert before == after, "DDD touched a table it doesn't own"
        assert _canonical_titles_row(db) == canonical_before
        # Wikidata's own tables from step 3 are untouched by DDD.
        assert db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst=?", (TCONST,)).fetchone()[0] == 1

        # ── Step 5: Cinemorgue ──
        before = _snapshot(db, exclude=("cinemorgue_deaths",))
        godfather_wikitext = (
            "[http://www.imdb.com/title/tt0068646/ The Godfather]\n"
            "==Male Deaths==\n*[[Marlon Brando]] [''Don Vito Corleone'']\n"
        )
        with (
            # find_cinemorgue_film_page_structured (called first by
            # enrich_title_cinemorgue) does its own network search via
            # get_wikitext_or_raise/search_pages_or_raise -- this was
            # previously unmocked, silently depending on live network
            # access to the real Cinemorgue site for this "all sources
            # mocked" test to pass.
            mock.patch.object(cm, "get_wikitext_or_raise", return_value=godfather_wikitext),
            mock.patch.object(cm, "search_pages_or_raise", return_value=[]),
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=godfather_wikitext),
        ):
            cm_result = cm.enrich_title_cinemorgue(db, TCONST)
        assert cm_result == "matched"
        after = _snapshot(db, exclude=("cinemorgue_deaths",))
        assert before == after, "Cinemorgue touched a table it doesn't own"
        assert _canonical_titles_row(db) == canonical_before
        # DDD's own table from step 4 is untouched by Cinemorgue.
        assert db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst=?", (TCONST,)).fetchone()[0] == 1

        # ── Final: title_genres frozen throughout, IMDb canonical untouched ──
        assert db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0] == 0
        assert _canonical_titles_row(db) == canonical_before

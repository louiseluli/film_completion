"""Tests for the genre_mapping crosswalk and its wiring into genre_vector.

Regression coverage for two related bugs found during the data-accuracy
audit:

1. genre_mapping was 1-to-1 (PRIMARY KEY (source, source_label)), so a
   compound Wikidata/TMDB genre like "war comedy film" or "Action &
   Adventure" could only ever pick one canonical bucket. The existing code
   worked around this by inventing combined buckets ("Action Comedy") or
   silently dropping the second genre ("crime comedy film" -> Crime only).
   Fixed by making canonical_name part of the primary key so one source
   label can map to multiple canonical genres.

2. _build_genre_vectors's canonical binary layer only ever read from
   titles.genres (raw IMDb string) — TMDB's tmdb_genres and Wikidata's
   title_wikidata_genres never touched the canonical dimensions at all,
   only their own separate QID-indexed and TF-IDF layers. So a title
   enriched only via Wikidata/TMDB (no IMDb genre string, or a genre IMDb
   doesn't carry) would show zero canonical genre signal despite the data
   being present elsewhere in the same row.
"""

from __future__ import annotations

import json
import sqlite3

import numpy as np
import pytest

import pipeline.build_features as build_features
import pipeline.enrich as enrich


class TestPopulateGenreMappingMultiGenre:
    @pytest.fixture()
    def conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);
        """)
        enrich.ensure_schema(c)
        c.commit()
        yield c
        c.close()

    def test_tuple_value_produces_one_row_per_canonical_name(self, conn, monkeypatch):
        monkeypatch.setattr(enrich, "_WD_GENRE_MAP", {"Q999999": ("War", "Comedy")})
        monkeypatch.setattr(enrich, "_TMDB_GENRE_MAP", {})
        enrich.populate_genre_mapping(conn)

        rows = conn.execute(
            "SELECT canonical_name FROM genre_mapping WHERE source='wikidata' AND source_id='Q999999'"
        ).fetchall()
        assert {r["canonical_name"] for r in rows} == {"War", "Comedy"}

    def test_string_value_still_produces_single_row(self, conn, monkeypatch):
        monkeypatch.setattr(enrich, "_WD_GENRE_MAP", {"Q111111": "Horror"})
        monkeypatch.setattr(enrich, "_TMDB_GENRE_MAP", {})
        enrich.populate_genre_mapping(conn)

        rows = conn.execute(
            "SELECT canonical_name FROM genre_mapping WHERE source='wikidata' AND source_id='Q111111'"
        ).fetchall()
        assert [r["canonical_name"] for r in rows] == ["Horror"]

    def test_tmdb_tuple_value_produces_two_rows(self, conn, monkeypatch):
        monkeypatch.setattr(enrich, "_WD_GENRE_MAP", {})
        monkeypatch.setattr(enrich, "_TMDB_GENRE_MAP", {10759: ("Action", "Adventure")})
        enrich.populate_genre_mapping(conn)

        rows = conn.execute(
            "SELECT canonical_name FROM genre_mapping WHERE source='tmdb' AND source_id='10759'"
        ).fetchall()
        assert {r["canonical_name"] for r in rows} == {"Action", "Adventure"}


class TestPopulateGenreMappingPreservesRealCompoundMappings:
    """R3-2B controller gate section 8: verify against the ACTUAL static
    _TMDB_GENRE_MAP/_WD_GENRE_MAP (not monkeypatched substitutes) that
    every real compound entry produces one genre_mapping row per
    canonical facet — the static tuple must not be serialized as one
    string or collapsed to one facet."""

    @pytest.fixture()
    def conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);")
        enrich.ensure_schema(c)
        c.commit()
        enrich.populate_genre_mapping(c)
        yield c
        c.close()

    @pytest.mark.parametrize("tmdb_id,expected", [
        (10759, {"Action", "Adventure"}),
        (10765, {"Science Fiction", "Fantasy"}),
        (10768, {"War", "Political"}),
    ])
    def test_real_tmdb_compound_entries_produce_one_row_per_facet(self, conn, tmdb_id, expected):
        assert isinstance(enrich._TMDB_GENRE_MAP[tmdb_id], tuple), (
            "test assumption: this TMDB id must actually be a compound entry"
        )
        rows = conn.execute(
            "SELECT canonical_name FROM genre_mapping WHERE source='tmdb' AND source_id=?",
            (str(tmdb_id),),
        ).fetchall()
        assert {r["canonical_name"] for r in rows} == expected

    def test_real_wikidata_q4765076_produces_documentary_and_animation(self, conn):
        assert isinstance(enrich._WD_GENRE_MAP["Q4765076"], tuple)
        rows = conn.execute(
            "SELECT canonical_name FROM genre_mapping WHERE source='wikidata' AND source_id='Q4765076'"
        ).fetchall()
        assert {r["canonical_name"] for r in rows} == {"Documentary", "Animation"}

    def test_all_compound_static_entries_are_multi_row_in_genre_mapping(self, conn):
        """Exhaustive: every tuple-valued entry in either static map must
        appear as >1 genre_mapping row, not serialized/collapsed."""
        for source, static_map, id_col in (
            ("tmdb", enrich._TMDB_GENRE_MAP, lambda k: str(k)),
            ("wikidata", enrich._WD_GENRE_MAP, lambda k: k),
        ):
            for key, value in static_map.items():
                if not isinstance(value, tuple):
                    continue
                rows = conn.execute(
                    "SELECT COUNT(DISTINCT canonical_name) FROM genre_mapping "
                    "WHERE source=? AND source_id=?",
                    (source, id_col(key)),
                ).fetchone()[0]
                assert rows == len(value), (
                    f"{source} {key}: expected {len(value)} distinct canonical "
                    f"rows for {value}, got {rows}"
                )


@pytest.fixture()
def genre_vector_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, titleType TEXT, genres TEXT,
            isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE ratings (
            tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER
        );
        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY, tmdb_genres TEXT
        );
        CREATE TABLE title_wikidata_genres (
            tconst TEXT, genre_qid TEXT, genre_label TEXT
        );
        CREATE TABLE genre_mapping (
            canonical_name TEXT NOT NULL, source TEXT NOT NULL,
            source_id TEXT, source_label TEXT NOT NULL,
            PRIMARY KEY (source, source_label, canonical_name)
        );
        CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT);
    """)
    yield conn
    conn.close()


class TestGenreVectorCanonicalLayerWiring:
    def test_wikidata_only_title_gets_canonical_signal(self, genre_vector_db):
        """A title with no usable IMDb genre string but a mapped Wikidata
        genre must still light up the canonical dimension."""
        conn = genre_vector_db
        conn.execute(
            "INSERT INTO titles VALUES ('tt0000001', 'movie', 'Drama', 1)"
        )
        conn.execute(
            "INSERT INTO title_wikidata_genres VALUES ('tt0000001', 'Q200092', 'horror film')"
        )
        conn.execute(
            "INSERT INTO genre_mapping VALUES ('Horror', 'wikidata', 'Q200092', 'horror film')"
        )
        conn.commit()

        vectors, names = build_features._build_genre_vectors(conn)
        vec = vectors["tt0000001"]
        assert vec[names.index("Horror")] == 1.0

    def test_compound_wikidata_genre_sets_both_canonical_dims(self, genre_vector_db):
        conn = genre_vector_db
        conn.execute("INSERT INTO titles VALUES ('tt0000002', 'movie', 'Comedy', 1)")
        conn.execute(
            "INSERT INTO title_wikidata_genres VALUES ('tt0000002', 'Q131393611', 'war comedy film')"
        )
        conn.executemany(
            "INSERT INTO genre_mapping VALUES (?, 'wikidata', 'Q131393611', 'war comedy film')",
            [("War",), ("Comedy",)],
        )
        conn.commit()

        vectors, names = build_features._build_genre_vectors(conn)
        vec = vectors["tt0000002"]
        assert vec[names.index("War")] == 1.0
        assert vec[names.index("Comedy")] == 1.0

    def test_tmdb_genre_sets_canonical_dim(self, genre_vector_db):
        """TMDB's own genre list must also reach the canonical layer, not
        just IMDb's genres string. Note: the pool-entry query still
        requires a non-empty titles.genres to be considered at all — a
        title with a real IMDb genre but a *different* TMDB genre should
        get both canonical dims set."""
        conn = genre_vector_db
        conn.execute("INSERT INTO titles VALUES ('tt0000003', 'movie', 'Drama', 1)")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_genres) VALUES "
            "('tt0000003', ?)", (json.dumps(["Crime"]),)
        )
        conn.execute(
            "INSERT INTO genre_mapping VALUES ('Crime', 'tmdb', '80', 'Crime')"
        )
        conn.commit()

        vectors, names = build_features._build_genre_vectors(conn)
        vec = vectors["tt0000003"]
        assert vec[names.index("Drama")] == 1.0
        assert vec[names.index("Crime")] == 1.0

    def test_unmapped_wikidata_qid_does_not_crash_and_stays_zero_on_canonical_layer(self, genre_vector_db):
        """A QID with no genre_mapping row (the ~250 deliberately-unmapped
        national-industry / production-format labels) must not error, and
        must not fabricate a canonical genre. It still legitimately sets
        its own raw QID-layer dimension (a separate, granular part of the
        vector) — that's by design, not what this test is checking."""
        conn = genre_vector_db
        conn.execute("INSERT INTO titles VALUES ('tt0000004', 'movie', 'Drama', 1)")
        conn.execute(
            "INSERT INTO title_wikidata_genres VALUES ('tt0000004', 'Q93196', 'Bollywood')"
        )
        conn.commit()

        vectors, names = build_features._build_genre_vectors(conn)
        vec = vectors["tt0000004"]
        canonical_names = [n for n in names if not n.startswith("Q") and not n.startswith("wd_tfidf_")]
        canonical_dims = vec[: len(canonical_names)]
        assert names[canonical_names.index("Drama")] == "Drama"
        assert vec[names.index("Drama")] == 1.0
        # No other canonical dim should have been set from the unmapped QID.
        assert canonical_dims.sum() == 1.0


class TestLegacyWikidataDictCompoundGenres:
    """Regression coverage for: the original (pre-audit) _WD_GENRE_MAP had
    39 entries whose own inline comment named a compound genre (e.g.
    "comedy drama", "crime drama film", "historical drama") but were mapped
    to only ONE canonical genre, silently dropping the other — confirmed
    live on a real title (Wild Tales, tt3011894): its Wikidata "comedy
    drama" genre showed up as Drama only, never Comedy. Fixed by auditing
    every entry's own comment against a keyword classifier and splitting
    the genuinely compound ones into tuples."""

    def test_comedy_drama_maps_to_both_genres(self):
        # Q859369 = Wikidata QID for "comedy drama", confirmed live on
        # Wild Tales (tt3011894).
        assert enrich._WD_GENRE_MAP["Q859369"] == ("Drama", "Comedy")

    def test_crime_drama_film_maps_to_both_genres(self):
        assert enrich._WD_GENRE_MAP["Q113485322"] == ("Crime", "Drama")

    def test_action_adventure_film_maps_to_both_genres(self):
        assert enrich._WD_GENRE_MAP["Q78461348"] == ("Action", "Adventure")

"""Tests for pipeline/enrich.py::enrich_title_full_detail — the dedicated
full-TMDB-detail enrichment path for the bulk "Full TMDB Detail" job.

Distinct from enrich_title() (re-resolves TMDB ID via /find every time,
unconditionally syncs effective genres, unconditionally calls DDD) and
from enrich_title_semantic() (deliberately narrow: no images/videos/
certifications/recommendations, never sets enriched_at). This function
uses an already-known tmdb_id (from a prior semantic match), makes
exactly one tmdb_movie_detail() request, writes the full TMDB payload,
and never touches DDD or Wikidata.
"""

from __future__ import annotations

import json
import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.wikidata_attempts import apply_wikidata_attempts_schema
from pipeline.enrich import (
    FULL_DETAIL_ALREADY_FULL,
    FULL_DETAIL_NO_TMDB_ID,
    FULL_DETAIL_SOURCE_FAILURE,
    FULL_DETAIL_SUCCESS,
    enrich_title_full_detail,
)


def _full_detail(tmdb_id: int, **overrides) -> dict:
    """A realistic complete tmdb_movie_detail() response — every field
    the full-detail path is supposed to consume, with sentinel values
    distinct enough to catch a field being written to the wrong column."""
    base = {
        "id": tmdb_id,
        "overview": "SENTINEL_OVERVIEW",
        "tagline": "SENTINEL_TAGLINE",
        "poster_path": "/SENTINEL_POSTER.jpg",
        "backdrop_path": "/SENTINEL_BACKDROP.jpg",
        "belongs_to_collection": {"id": 4242, "name": "SENTINEL_COLLECTION"},
        "budget": 123456789,
        "revenue": 987654321,
        "spoken_languages": [{"iso_639_1": "en", "english_name": "English"}],
        "genres": [{"name": "Action"}, {"name": "Thriller"}],
        "origin_country": ["US", "GB"],
        "original_language": "en",
        "vote_average": 8.25,
        "vote_count": 99887,
        "popularity": 654.321,
        "external_ids": {"wikidata_id": "Q999999"},
        "keywords": {"keywords": [{"id": 1, "name": "sentinel-keyword"}]},
        "images": {
            "backdrops": [{"file_path": "/bd1.jpg", "width": 1920, "height": 1080,
                            "vote_average": 5.0, "vote_count": 3, "iso_639_1": None}],
            "posters": [{"file_path": "/p1.jpg", "width": 500, "height": 750,
                         "vote_average": 6.0, "vote_count": 2, "iso_639_1": "en"}],
            "logos": [],
        },
        "videos": {"results": [
            {"key": "yt123", "site": "YouTube", "type": "Trailer",
             "name": "Official Trailer", "official": True, "size": 1080},
        ]},
        "release_dates": {"results": [
            {"iso_3166_1": "US", "release_dates": [{"certification": "PG-13", "type": 3}]},
        ]},
        "recommendations": {"results": [
            {"id": 5555, "title": "Rec Movie", "vote_average": 7.0,
             "vote_count": 100, "poster_path": "/rec.jpg"},
        ]},
    }
    base.update(overrides)
    return base


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, primaryTitle TEXT, genres TEXT,
            startYear INTEGER, isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE title_akas (titleId TEXT, language TEXT);
        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
        CREATE TABLE title_genres (
            tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre)
        );
        CREATE TABLE title_ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
    """)
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
        ("tt0000001", "Alpha Movie", "Action,Drama"),
    )
    conn.commit()
    enrich.ensure_schema(conn)
    apply_wikidata_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


def _seed_semantic_row(conn, tconst="tt0000001", tmdb_id=999, enriched_at=None):
    """A title_enrichment row exactly as enrich_title_semantic would have
    left it: semantic fields populated, enriched_at NULL (unless
    overridden to simulate an already-full row)."""
    conn.execute(
        """INSERT INTO title_enrichment
               (tconst, tmdb_id, overview, tagline, tmdb_genres, origin_country,
                original_language, wikidata_id, enriched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (tconst, tmdb_id, "existing semantic overview", "existing tagline",
         json.dumps(["Action"]), json.dumps(["US"]), "en", "Q12345", enriched_at),
    )
    conn.execute(
        "INSERT INTO title_keywords (tconst, keyword_id, keyword) VALUES (?, ?, ?)",
        (tconst, 1, "existing-keyword"),
    )
    conn.commit()


class TestColumnContract:
    """B. Every title_enrichment column is written with the exact value
    from the response — not just row-count checks."""

    def test_every_column_written_correctly(self, db):
        _seed_semantic_row(db)
        detail = _full_detail(999)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            result = enrich_title_full_detail(db, "tt0000001")

        assert result.outcome == FULL_DETAIL_SUCCESS
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["tmdb_id"] == 999
        assert row["overview"] == "SENTINEL_OVERVIEW"
        assert row["tagline"] == "SENTINEL_TAGLINE"
        assert row["poster_path"] == "/SENTINEL_POSTER.jpg"
        assert row["backdrop_path"] == "/SENTINEL_BACKDROP.jpg"
        assert row["collection_id"] == 4242
        assert row["collection_name"] == "SENTINEL_COLLECTION"
        assert row["budget"] == 123456789
        assert row["revenue"] == 987654321
        assert json.loads(row["spoken_languages"]) == [{"iso": "en", "name": "English"}]
        assert json.loads(row["tmdb_genres"]) == ["Action", "Thriller"]
        assert json.loads(row["origin_country"]) == ["US", "GB"]
        assert row["original_language"] == "en"
        assert row["tmdb_vote_average"] == 8.25
        assert row["tmdb_vote_count"] == 99887
        assert row["tmdb_popularity"] == 654.321
        assert row["wikidata_id"] == "Q999999"
        assert row["enriched_at"] is not None

    def test_tmdb_id_never_changes(self, db):
        _seed_semantic_row(db, tmdb_id=999)
        detail = _full_detail(999)  # response's own "id" doesn't matter — WHERE clause uses stored id
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            enrich_title_full_detail(db, "tt0000001")
        row = db.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["tmdb_id"] == 999

    def test_no_collection_leaves_collection_fields_null(self, db):
        _seed_semantic_row(db)
        detail = _full_detail(999, belongs_to_collection=None)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            enrich_title_full_detail(db, "tt0000001")
        row = db.execute("SELECT collection_id, collection_name FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["collection_id"] is None
        assert row["collection_name"] is None


class TestChildTables:
    """C. Exact rows written for keywords/images/videos/certifications/recommendations."""

    def test_keywords_written(self, db):
        _seed_semantic_row(db)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            result = enrich_title_full_detail(db, "tt0000001")
        rows = list(db.execute("SELECT keyword FROM title_keywords WHERE tconst='tt0000001'"))
        assert [r["keyword"] for r in rows] == ["sentinel-keyword"]
        assert result.keyword_count == 1

    def test_images_written_by_type(self, db):
        _seed_semantic_row(db)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            result = enrich_title_full_detail(db, "tt0000001")
        rows = list(db.execute("SELECT type, file_path, width, height FROM title_images WHERE tconst='tt0000001' ORDER BY type"))
        types = {r["type"] for r in rows}
        assert types == {"backdrop", "poster"}
        backdrop = next(r for r in rows if r["type"] == "backdrop")
        assert backdrop["file_path"] == "/bd1.jpg"
        assert backdrop["width"] == 1920
        assert result.image_count == 2

    def test_videos_written_skips_missing_key(self, db):
        _seed_semantic_row(db)
        detail = _full_detail(999)
        detail["videos"] = {"results": [
            {"key": "abc123", "site": "YouTube", "type": "Trailer", "name": "T", "official": True, "size": 1080},
            {"key": "", "site": "YouTube", "type": "Clip", "name": "no key, skip"},
        ]}
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            result = enrich_title_full_detail(db, "tt0000001")
        rows = list(db.execute("SELECT video_key, official FROM title_videos WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["video_key"] == "abc123"
        assert rows[0]["official"] == 1
        assert result.video_count == 1

    def test_duplicate_image_in_tmdb_response_not_stored_twice(self, db):
        """Batch 9 live finding: TMDB's own response can list the exact
        same image (same file_path) twice within one images.<type>
        array (observed live in production for tt1754055, and 4 other
        pre-existing titles) -- title_images has no UNIQUE constraint,
        so a naive insert loop durably duplicates it. Must be deduped
        at the point of insertion."""
        _seed_semantic_row(db)
        detail = _full_detail(999)
        detail["images"] = {
            "backdrops": [],
            "posters": [
                {"file_path": "/dup.jpg", "width": 500, "height": 750,
                 "vote_average": 6.0, "vote_count": 2, "iso_639_1": "en"},
                {"file_path": "/dup.jpg", "width": 500, "height": 750,
                 "vote_average": 6.0, "vote_count": 2, "iso_639_1": "en"},
            ],
            "logos": [],
        }
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            result = enrich_title_full_detail(db, "tt0000001")
        rows = list(db.execute(
            "SELECT type, file_path FROM title_images WHERE tconst='tt0000001' AND file_path='/dup.jpg'"
        ))
        assert len(rows) == 1
        assert result.image_count == 1

    def test_same_file_path_different_type_both_stored(self, db):
        """The dedup key is (type, file_path), not file_path alone --
        the same image legitimately appearing as both a poster and a
        backdrop (TMDB does this) must not be conflated."""
        _seed_semantic_row(db)
        detail = _full_detail(999)
        detail["images"] = {
            "backdrops": [{"file_path": "/shared.jpg", "width": 1920, "height": 1080}],
            "posters": [{"file_path": "/shared.jpg", "width": 500, "height": 750}],
            "logos": [],
        }
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            result = enrich_title_full_detail(db, "tt0000001")
        rows = list(db.execute(
            "SELECT type FROM title_images WHERE tconst='tt0000001' AND file_path='/shared.jpg'"
        ))
        assert {r["type"] for r in rows} == {"backdrop", "poster"}
        assert result.image_count == 2

    def test_duplicate_video_key_in_tmdb_response_not_stored_twice(self, db):
        """Same class of gap as images -- title_videos also has no
        UNIQUE constraint on video_key."""
        _seed_semantic_row(db)
        detail = _full_detail(999)
        detail["videos"] = {"results": [
            {"key": "dupkey", "site": "YouTube", "type": "Trailer", "name": "T", "official": True, "size": 1080},
            {"key": "dupkey", "site": "YouTube", "type": "Trailer", "name": "T", "official": True, "size": 1080},
        ]}
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            result = enrich_title_full_detail(db, "tt0000001")
        rows = list(db.execute("SELECT video_key FROM title_videos WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert result.video_count == 1

    def test_certifications_one_per_country(self, db):
        _seed_semantic_row(db)
        detail = _full_detail(999)
        detail["release_dates"] = {"results": [
            {"iso_3166_1": "US", "release_dates": [
                {"certification": "", "type": 1}, {"certification": "PG-13", "type": 3},
            ]},
            {"iso_3166_1": "GB", "release_dates": [{"certification": "12A", "type": 3}]},
        ]}
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            result = enrich_title_full_detail(db, "tt0000001")
        certs = {r["country"]: r["certification"] for r in db.execute(
            "SELECT country, certification FROM title_certifications WHERE tconst='tt0000001'"
        )}
        assert certs == {"US": "PG-13", "GB": "12A"}
        assert result.certification_count == 2

    def test_recommendations_written_with_imdb_resolution(self, db):
        _seed_semantic_row(db)
        # Seed a second title whose tmdb_id matches the recommendation's id,
        # so recommended_tconst should resolve.
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000002', 5555)"
        )
        db.commit()
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            result = enrich_title_full_detail(db, "tt0000001")
        row = db.execute(
            "SELECT recommended_tconst, recommended_tmdb_id, title FROM title_recommendations WHERE tconst='tt0000001'"
        ).fetchone()
        assert row["recommended_tconst"] == "tt0000002"
        assert row["recommended_tmdb_id"] == 5555
        assert row["title"] == "Rec Movie"
        assert result.recommendation_count == 1

    def test_empty_arrays_clear_stale_rows_on_success(self, db):
        _seed_semantic_row(db)
        # Pre-populate stale child rows as if from an earlier (different) response.
        db.execute("INSERT INTO title_images (tconst, type, file_path) VALUES ('tt0000001', 'poster', '/stale.jpg')")
        db.execute("INSERT INTO title_videos (tconst, video_key) VALUES ('tt0000001', 'stalekey')")
        db.execute("INSERT INTO title_certifications (tconst, country, certification) VALUES ('tt0000001', 'US', 'R')")
        db.execute("INSERT INTO title_recommendations (tconst, recommended_tmdb_id, title) VALUES ('tt0000001', 111, 'Stale Rec')")
        db.commit()

        detail = _full_detail(999)
        detail["images"] = {"backdrops": [], "posters": [], "logos": []}
        detail["videos"] = {"results": []}
        detail["release_dates"] = {"results": []}
        detail["recommendations"] = {"results": []}
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            enrich_title_full_detail(db, "tt0000001")

        assert db.execute("SELECT COUNT(*) FROM title_images WHERE tconst='tt0000001'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM title_videos WHERE tconst='tt0000001'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM title_certifications WHERE tconst='tt0000001'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM title_recommendations WHERE tconst='tt0000001'").fetchone()[0] == 0


class TestFailureBehaviorPreservesEverything:
    """E. A source failure must leave every existing field/row exactly
    as it was — no blanking, no enriched_at, no child-table deletion."""

    def test_transport_failure_preserves_semantic_row_and_returns_source_failure(self, db):
        _seed_semantic_row(db)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=None):
            result = enrich_title_full_detail(db, "tt0000001")

        assert result.outcome == FULL_DETAIL_SOURCE_FAILURE
        assert result.tmdb_id == 999
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["overview"] == "existing semantic overview"
        assert row["tagline"] == "existing tagline"
        assert row["enriched_at"] is None
        assert row["poster_path"] is None  # never touched — still the pre-existing NULL
        kws = list(db.execute("SELECT keyword FROM title_keywords WHERE tconst='tt0000001'"))
        assert [r["keyword"] for r in kws] == ["existing-keyword"]

    def test_404_case_no_special_case_title_logic(self, db):
        """The real production run hit a genuine TMDB 404 for one title
        (tt15168124) — tmdb_movie_detail() returning None on any non-200
        status (including 404) is the exact same code path as any other
        transport/API failure; no special-casing needed or present."""
        _seed_semantic_row(db, tconst="tt15168124", tmdb_id=878564)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=None) as m:
            result = enrich_title_full_detail(db, "tt15168124")

        m.assert_called_once_with(878564)
        assert result.outcome == FULL_DETAIL_SOURCE_FAILURE
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt15168124'").fetchone()
        assert row["enriched_at"] is None
        assert row["overview"] == "existing semantic overview"
        target_genre_rows = db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0]
        assert target_genre_rows == 0  # untouched — never had any rows to begin with

    def test_no_tmdb_id_row_untouched_no_network_call(self, db):
        # Title has no title_enrichment row at all — never TMDB-matched.
        with mock.patch.object(enrich, "tmdb_movie_detail") as m:
            result = enrich_title_full_detail(db, "tt0000001")
        m.assert_not_called()
        assert result.outcome == FULL_DETAIL_NO_TMDB_ID
        assert result.tmdb_id is None
        assert db.execute("SELECT COUNT(*) FROM title_enrichment WHERE tconst='tt0000001'").fetchone()[0] == 0

    def test_attempted_no_match_row_is_also_no_tmdb_id(self, db):
        # ATTEMPTED_NO_MATCH state: a title_enrichment row exists but tmdb_id is NULL.
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, overview) VALUES ('tt0000001', NULL, '')"
        )
        db.commit()
        with mock.patch.object(enrich, "tmdb_movie_detail") as m:
            result = enrich_title_full_detail(db, "tt0000001")
        m.assert_not_called()
        assert result.outcome == FULL_DETAIL_NO_TMDB_ID


class TestDatabaseExceptionAtomicity:
    """D/§17. Any unexpected DB exception during writes must roll back
    the whole per-title transaction and re-raise — never swallowed,
    never left partially committed."""

    def test_exception_mid_write_rolls_back_and_raises(self, db):
        """A genuine DB constraint violation (title_images.file_path is
        NOT NULL) partway through the write sequence — after the
        title_enrichment UPDATE and keyword writes already ran in the
        same uncommitted transaction — rather than mocking Connection.execute
        (not mockable: it's a read-only C-level attribute)."""
        _seed_semantic_row(db)
        detail = _full_detail(999)
        detail["images"]["backdrops"] = [
            {"file_path": None, "width": 1920, "height": 1080,
             "vote_average": 5.0, "vote_count": 3, "iso_639_1": None},
        ]
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail):
            with pytest.raises(sqlite3.IntegrityError):
                enrich_title_full_detail(db, "tt0000001")

        # Roll back must have restored the ORIGINAL semantic-only state —
        # not the partially-applied enrichment.
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["overview"] == "existing semantic overview"
        assert row["enriched_at"] is None
        assert row["poster_path"] is None
        # No orphaned images from the partial write survived the rollback.
        assert db.execute("SELECT COUNT(*) FROM title_images WHERE tconst='tt0000001'").fetchone()[0] == 0
        # Keywords (written before the failure point) were rolled back too.
        kws = list(db.execute("SELECT keyword FROM title_keywords WHERE tconst='tt0000001'"))
        assert [r["keyword"] for r in kws] == ["existing-keyword"]

    def test_next_title_commit_not_polluted_by_prior_rollback(self, db):
        """Reproduces the exact hazard §6 warns about: a failed title's
        uncommitted writes must not leak into a subsequent title's
        commit() if the caller keeps using the same connection."""
        _seed_semantic_row(db, tconst="tt0000001", tmdb_id=111)
        db.execute("INSERT INTO titles (tconst, primaryTitle, genres) VALUES ('tt0000002', 'Beta', 'Drama')")
        _seed_semantic_row(db, tconst="tt0000002", tmdb_id=222)
        db.commit()

        bad_detail = _full_detail(111)
        bad_detail["images"]["backdrops"] = [{"file_path": None}]
        good_detail = _full_detail(222)

        with mock.patch.object(enrich, "tmdb_movie_detail", side_effect=[bad_detail, good_detail]):
            with pytest.raises(sqlite3.IntegrityError):
                enrich_title_full_detail(db, "tt0000001")
            # Second title succeeds normally on the SAME connection.
            result2 = enrich_title_full_detail(db, "tt0000002")

        assert result2.outcome == FULL_DETAIL_SUCCESS
        row1 = db.execute("SELECT enriched_at, overview FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        row2 = db.execute("SELECT enriched_at, overview FROM title_enrichment WHERE tconst='tt0000002'").fetchone()
        assert row1["enriched_at"] is None, "title 1's failed write must not have leaked into title 2's commit"
        assert row1["overview"] == "existing semantic overview"
        assert row2["enriched_at"] is not None
        assert row2["overview"] == "SENTINEL_OVERVIEW"


class TestEnrichedAtContract:
    """F/§14. NULL -> set on success. Failure leaves NULL. Existing full
    row is skipped and its enriched_at is untouched."""

    def test_semantic_only_becomes_full_on_success(self, db):
        _seed_semantic_row(db, enriched_at=None)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            enrich_title_full_detail(db, "tt0000001")
        row = db.execute("SELECT enriched_at FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["enriched_at"] is not None

    def test_failure_leaves_enriched_at_null(self, db):
        _seed_semantic_row(db, enriched_at=None)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=None):
            enrich_title_full_detail(db, "tt0000001")
        row = db.execute("SELECT enriched_at FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["enriched_at"] is None

    def test_existing_full_row_skipped_by_default(self, db):
        _seed_semantic_row(db, enriched_at="2026-01-01T00:00:00+00:00")
        with mock.patch.object(enrich, "tmdb_movie_detail") as m:
            result = enrich_title_full_detail(db, "tt0000001")
        m.assert_not_called()
        assert result.outcome == FULL_DETAIL_ALREADY_FULL
        row = db.execute("SELECT enriched_at, overview FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["enriched_at"] == "2026-01-01T00:00:00+00:00"
        assert row["overview"] == "existing semantic overview"

    def test_force_refreshes_existing_full_row(self, db):
        _seed_semantic_row(db, enriched_at="2026-01-01T00:00:00+00:00")
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            result = enrich_title_full_detail(db, "tt0000001", force=True)
        assert result.outcome == FULL_DETAIL_SUCCESS
        row = db.execute("SELECT overview, enriched_at FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["overview"] == "SENTINEL_OVERVIEW"
        assert row["enriched_at"] != "2026-01-01T00:00:00+00:00"


class TestGenreDeferral:
    """G/§11. sync_effective_genres=False (the future bulk-job default)
    must leave title_genres untouched; =True must invoke the real sync."""

    def test_default_false_leaves_title_genres_untouched(self, db):
        _seed_semantic_row(db)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            enrich_title_full_detail(db, "tt0000001")
        assert db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0] == 0

    def test_explicit_true_invokes_real_sync(self, db):
        _seed_semantic_row(db)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            enrich_title_full_detail(db, "tt0000001", sync_effective_genres=True)
        rows = {r["genre"] for r in db.execute("SELECT genre FROM title_genres WHERE tconst='tt0000001'")}
        # IMDb canonical (Action,Drama) union TMDB (Action,Thriller) via the real sync helper.
        assert "Action" in rows and "Drama" in rows


class TestNoRedundantTmdbFind:
    """H/§12. Must never call tmdb_find_by_imdb — the stored tmdb_id is
    used directly."""

    def test_tmdb_find_by_imdb_never_called(self, db):
        _seed_semantic_row(db)
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError("must not be called")),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)) as m,
        ):
            result = enrich_title_full_detail(db, "tt0000001")
        assert result.outcome == FULL_DETAIL_SUCCESS
        m.assert_called_once_with(999)


class TestNoDDDNoWikidata:
    def test_ddd_never_called(self, db):
        _seed_semantic_row(db)
        with (
            mock.patch.object(enrich, "ddd_find_by_imdb", side_effect=AssertionError("must not be called")),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)),
        ):
            result = enrich_title_full_detail(db, "tt0000001")
        assert result.outcome == FULL_DETAIL_SUCCESS
        assert db.execute("SELECT COUNT(*) FROM title_triggers").fetchone()[0] == 0

    def test_wikidata_functions_never_called(self, db):
        _seed_semantic_row(db)
        with (
            mock.patch.object(enrich, "wikidata_get_entity", side_effect=AssertionError("must not be called")),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)),
        ):
            result = enrich_title_full_detail(db, "tt0000001")
        assert result.outcome == FULL_DETAIL_SUCCESS
        assert db.execute("SELECT COUNT(*) FROM title_wikidata_genres").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM title_wikidata_attempts").fetchone()[0] == 0


class TestSourcePreservation:
    """I/§10. Successful full-detail write must leave completely
    unrelated tables/columns untouched."""

    def test_unrelated_tables_untouched_on_success(self, db):
        _seed_semantic_row(db)
        db.execute("UPDATE titles SET isWatched=1 WHERE tconst='tt0000001'")
        db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt0000001', 'Q1', 'test')"
        )
        db.execute(
            "INSERT INTO title_wikidata_attempts (tconst, status) VALUES ('tt0000001', 'success_with_genres')"
        )
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 1, 'cat', 'topic', 'yes')"
        )
        db.commit()

        genres_before = db.execute("SELECT genres FROM titles WHERE tconst='tt0000001'").fetchone()[0]
        watched_before = db.execute("SELECT isWatched FROM titles WHERE tconst='tt0000001'").fetchone()[0]

        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            enrich_title_full_detail(db, "tt0000001")

        assert db.execute("SELECT genres FROM titles WHERE tconst='tt0000001'").fetchone()[0] == genres_before
        assert db.execute("SELECT isWatched FROM titles WHERE tconst='tt0000001'").fetchone()[0] == watched_before
        assert db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM title_wikidata_attempts WHERE tconst='tt0000001'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0] == 1


class TestSchemaContract:
    """J/§15. Fails loudly if a required column is missing from the
    fixture schema, rather than silently ignoring it."""

    REQUIRED_COLUMNS = {
        "title_enrichment": {
            "tconst", "tmdb_id", "overview", "tagline", "poster_path", "backdrop_path",
            "collection_id", "collection_name", "budget", "revenue", "spoken_languages",
            "tmdb_genres", "origin_country", "original_language", "tmdb_vote_average",
            "tmdb_vote_count", "tmdb_popularity", "wikidata_id", "enriched_at",
        },
        "title_keywords": {"tconst", "keyword_id", "keyword"},
        "title_images": {"tconst", "type", "file_path", "width", "height", "vote_average", "vote_count", "iso_639_1"},
        "title_videos": {"tconst", "video_key", "site", "video_type", "name", "official", "size"},
        "title_certifications": {"tconst", "country", "certification"},
        "title_recommendations": {
            "tconst", "recommended_tconst", "recommended_tmdb_id", "title",
            "vote_average", "vote_count", "poster_path",
        },
    }

    def test_all_required_columns_present_in_real_schema(self, db):
        for table, required in self.REQUIRED_COLUMNS.items():
            cols = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
            missing = required - cols
            assert not missing, f"{table} is missing required columns: {missing}"


class TestResultContract:
    def test_success_result_has_all_counts(self, db):
        _seed_semantic_row(db)
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value=_full_detail(999)):
            result = enrich_title_full_detail(db, "tt0000001")
        assert result.outcome == FULL_DETAIL_SUCCESS
        assert result.tconst == "tt0000001"
        assert result.tmdb_id == 999
        assert result.keyword_count == 1
        assert result.image_count == 2
        assert result.video_count == 1
        assert result.certification_count == 1
        assert result.recommendation_count == 1

    def test_outcomes_are_distinguishable_strings(self):
        assert len({FULL_DETAIL_SUCCESS, FULL_DETAIL_ALREADY_FULL, FULL_DETAIL_SOURCE_FAILURE, FULL_DETAIL_NO_TMDB_ID}) == 4

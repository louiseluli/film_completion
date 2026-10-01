"""Tests for pipeline/enrich.py::resolve_title_tmdb_identity — the
/find-only TMDB identity cache for the full 892,060-title catalog (as
opposed to enrich_title_semantic's find+detail combined, and
enrich_title_full_detail's detail-only requiring an existing tmdb_id)."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.enrich import (
    TMDB_IDENTITY_CACHED_MATCH,
    TMDB_IDENTITY_CACHED_NO_MATCH,
    TMDB_IDENTITY_MATCHED,
    TMDB_IDENTITY_NO_MATCH,
    TMDB_IDENTITY_SOURCE_FAILURE,
    resolve_title_tmdb_identity,
)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);")
    conn.execute("INSERT INTO titles (tconst) VALUES ('tt0000001')")
    conn.commit()
    enrich.ensure_schema(conn)
    yield conn
    conn.close()


def _find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _empty_find_result() -> dict:
    return {"movie_results": []}


class TestFreshResolution:
    def test_successful_match_persisted(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(555)) as m:
            result = resolve_title_tmdb_identity(db, "tt0000001")
        m.assert_called_once_with("tt0000001")
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 555
        row = db.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["tmdb_id"] == 555

    def test_genuine_no_match_persisted(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_empty_find_result()):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_NO_MATCH
        assert result.tmdb_id is None
        row = db.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row is not None
        assert row["tmdb_id"] is None

    def test_source_failure_writes_nothing(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_SOURCE_FAILURE
        assert result.tmdb_id is None
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row is None

    def test_never_calls_tmdb_movie_detail(self, db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(555)),
            mock.patch.object(enrich, "tmdb_movie_detail", side_effect=AssertionError("must not be called")),
        ):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_MATCHED


class TestCacheHitZeroHttp:
    def test_cached_match_makes_zero_http_calls(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', 777)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError("must not be called")):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_CACHED_MATCH
        assert result.tmdb_id == 777

    def test_cached_no_match_makes_zero_http_calls(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', NULL)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError("must not be called")):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_CACHED_NO_MATCH
        assert result.tmdb_id is None


class TestForceRefresh:
    def test_force_bypasses_cached_match(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', 777)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(888)) as m:
            result = resolve_title_tmdb_identity(db, "tt0000001", force=True)
        m.assert_called_once()
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 888

    def test_force_bypasses_cached_no_match(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', NULL)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(999)) as m:
            result = resolve_title_tmdb_identity(db, "tt0000001", force=True)
        m.assert_called_once()
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 999

    def test_force_re_no_match_never_overwrites_existing_real_id(self, db):
        """A later transient re-verification that genuinely comes back
        empty must never regress a previously-good tmdb_id."""
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, overview) VALUES ('tt0000001', 777, 'real data')")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_empty_find_result()):
            result = resolve_title_tmdb_identity(db, "tt0000001", force=True)
        assert result.outcome == TMDB_IDENTITY_CACHED_MATCH
        row = db.execute("SELECT tmdb_id, overview FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["tmdb_id"] == 777
        assert row["overview"] == "real data"


class TestDoesNotClobberOtherFields:
    def test_matching_only_writes_tmdb_id_column(self, db):
        """A title that already has semantic/full data must not have any
        other column disturbed by a bare identity resolution call."""
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, overview, enriched_at) "
            "VALUES ('tt0000001', 555, 'existing overview', '2026-01-01T00:00:00+00:00')"
        )
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError):
            resolve_title_tmdb_identity(db, "tt0000001")  # cached match, no call
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["overview"] == "existing overview"
        assert row["enriched_at"] == "2026-01-01T00:00:00+00:00"


class TestMediaTypeAwareResolution:
    """The bug this guards against: /find's response carries movie_
    results, tv_results, and tv_episode_results as separate keys --
    reading only movie_results (the pre-fix behavior) silently
    classified every TV title as a confirmed no-match, even when TMDB
    had a real match under tv_results. Confirmed as the actual root
    cause of 18 TV-type watched titles showing tmdb_identity=
    'no_match' in the W2 completeness matrix. No live API calls here --
    every response is a saved/fixture dict, per the batch's own
    constraint not to fetch providers."""

    def test_tv_result_is_matched_not_a_false_no_match(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb",
                                return_value={"movie_results": [], "tv_results": [{"id": 4321}], "tv_episode_results": []}):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 4321
        assert result.media_type == "tv"
        row = db.execute(
            "SELECT tmdb_id, tmdb_media_type FROM title_enrichment WHERE tconst='tt0000001'"
        ).fetchone()
        assert (row["tmdb_id"], row["tmdb_media_type"]) == (4321, "tv")

    def test_tv_episode_result_is_matched_with_its_own_media_type(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb",
                                return_value={"movie_results": [], "tv_results": [], "tv_episode_results": [{"id": 777}]}):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.media_type == "tv_episode"

    def test_tv_episode_parent_show_season_and_number_are_preserved(self, db):
        # /find's own tv_episode_results entry already carries the
        # parent show id plus season/episode number -- no extra
        # request needed, and it must not be lost.
        episode_item = {"id": 777, "show_id": 42, "season_number": 3, "episode_number": 9}
        with mock.patch.object(enrich, "tmdb_find_by_imdb",
                                return_value={"movie_results": [], "tv_results": [], "tv_episode_results": [episode_item]}):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.episode_parent == {"show_id": 42, "season_number": 3, "episode_number": 9}
        row = db.execute(
            "SELECT tmdb_episode_show_id, tmdb_episode_season_number, tmdb_episode_number "
            "FROM title_enrichment WHERE tconst='tt0000001'"
        ).fetchone()
        assert (row["tmdb_episode_show_id"], row["tmdb_episode_season_number"], row["tmdb_episode_number"]) == (42, 3, 9)

        # And it survives a cached re-read with zero API access.
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError):
            cached = resolve_title_tmdb_identity(db, "tt0000001")
        assert cached.episode_parent == {"show_id": 42, "season_number": 3, "episode_number": 9}

    def test_movie_match_has_no_episode_parent(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(1)):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.episode_parent is None

    def test_movie_result_still_takes_priority_and_tags_movie(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb",
                                return_value={"movie_results": [{"id": 1}], "tv_results": [{"id": 2}]}):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.tmdb_id == 1
        assert result.media_type == "movie"

    def test_empty_across_all_three_keys_is_a_genuine_no_match(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb",
                                return_value={"movie_results": [], "tv_results": [], "tv_episode_results": []}):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_NO_MATCH

    def test_cached_match_preserves_media_type_across_calls(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb",
                                return_value={"movie_results": [], "tv_results": [{"id": 4321}]}):
            resolve_title_tmdb_identity(db, "tt0000001")
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError):
            cached = resolve_title_tmdb_identity(db, "tt0000001")  # cache hit, no call
        assert cached.outcome == TMDB_IDENTITY_CACHED_MATCH
        assert cached.tmdb_id == 4321
        assert cached.media_type == "tv"


class TestDetailRoutingByMediaType:
    def test_movie_media_type_routes_to_movie_detail(self):
        with mock.patch.object(enrich, "tmdb_movie_detail", return_value={"ok": "movie"}) as m:
            result = enrich.tmdb_detail_for_media_type(123, "movie")
        m.assert_called_once_with(123)
        assert result == {"ok": "movie"}

    def test_tv_media_type_routes_to_tv_detail(self):
        with mock.patch.object(enrich, "tmdb_tv_detail", return_value={"ok": "tv"}) as m:
            result = enrich.tmdb_detail_for_media_type(123, "tv")
        m.assert_called_once_with(123)
        assert result == {"ok": "tv"}

    def test_tv_episode_media_type_has_no_route_yet(self):
        # A tv_episode needs the parent show's id plus season/episode
        # number, not just its own id -- raising here (instead of
        # silently calling the wrong endpoint) is deliberate until
        # parent-relationship resolution is built.
        with pytest.raises(ValueError, match="tv_episode"):
            enrich.tmdb_detail_for_media_type(123, "tv_episode")

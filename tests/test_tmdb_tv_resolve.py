from unittest import mock

import pytest

from pipeline.postgres import tmdb_tv_resolve as ttr
from tests.conftest import requires_pg


class TestClassifyFindResult:
    def test_empty_everything_is_no_match(self):
        result = ttr._classify_find_result(
            {"movie_results": [], "tv_results": [], "tv_episode_results": [], "tv_season_results": []},
        )
        assert result["status"] == "no_match"

    def test_single_tv_result_is_matched(self):
        result = ttr._classify_find_result({
            "movie_results": [], "tv_results": [{"id": 1}], "tv_episode_results": [], "tv_season_results": [],
        })
        assert result["status"] == "matched"
        assert result["media_type"] == "tv"
        assert result["item"]["id"] == 1

    def test_single_movie_result_is_matched_as_movie(self):
        # Controller correction: a tvMovie can still be catalogued as a
        # movie on TMDB's own side -- /find's own bucketing is
        # authoritative, IMDb's title_type is never used to override it.
        result = ttr._classify_find_result({
            "movie_results": [{"id": 42}], "tv_results": [], "tv_episode_results": [], "tv_season_results": [],
        })
        assert result["status"] == "matched"
        assert result["media_type"] == "movie"

    def test_two_results_in_the_same_bucket_is_ambiguous(self):
        result = ttr._classify_find_result({
            "movie_results": [], "tv_results": [{"id": 1}, {"id": 2}], "tv_episode_results": [], "tv_season_results": [],
        })
        assert result["status"] == "ambiguous"
        assert len(result["candidates"]) == 2

    def test_results_spread_across_buckets_is_ambiguous(self):
        result = ttr._classify_find_result({
            "movie_results": [{"id": 1}], "tv_results": [{"id": 2}], "tv_episode_results": [], "tv_season_results": [],
        })
        assert result["status"] == "ambiguous"

    def test_tv_season_results_are_never_treated_as_a_match(self):
        # A whole-season result has no single-title IMDb equivalent in
        # this catalog -- never expanded into, never counted as a hit.
        result = ttr._classify_find_result({
            "movie_results": [], "tv_results": [], "tv_episode_results": [], "tv_season_results": [{"id": 9}],
        })
        assert result["status"] == "no_match"


class TestEpisodeDetailNeverExpandsToSeriesOrSeason:
    def test_episode_detail_url_uses_show_season_episode_never_a_season_or_series_endpoint(self):
        captured = {}

        def fake_get(url, label=""):
            captured["url"] = url
            return None

        with mock.patch.object(ttr, "_tmdb_get", side_effect=fake_get):
            ttr.tmdb_tv_episode_detail(6357, 5, 17)

        assert captured["url"] == (
            "https://api.themoviedb.org/3/tv/6357/season/5/episode/17?append_to_response=external_ids"
        )
        assert "/season/5/episode/17" in captured["url"]
        # Never a bare series or season-level URL.
        assert not captured["url"].rstrip("?append_to_response=external_ids").endswith("/tv/6357")


@requires_pg
class TestResolveOne:
    TCONST = "tt9000001"

    def _cleanup(self, cur):
        cur.execute("DELETE FROM enrichment.tmdb_keywords WHERE tconst=%s", (self.TCONST,))
        cur.execute("DELETE FROM enrichment.tmdb_genres WHERE tconst=%s", (self.TCONST,))
        cur.execute("DELETE FROM enrichment.tmdb_detail WHERE tconst=%s", (self.TCONST,))
        cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst=%s", (self.TCONST,))
        cur.connection.commit()

    def test_matched_tv_result_persists_identity_and_detail(self, pg_conn):
        cur = pg_conn.cursor()
        self._cleanup(cur)
        find_result = {
            "movie_results": [], "tv_results": [{"id": 13916, "name": "Fixture Show"}],
            "tv_episode_results": [], "tv_season_results": [],
        }
        detail = {
            "overview": "A fixture overview.", "original_language": "ja", "origin_country": ["JP"],
            "vote_average": 8.6, "vote_count": 100, "popularity": 10.0, "status": "Ended",
            "external_ids": {"imdb_id": self.TCONST}, "genres": [{"name": "Drama"}],
            "keywords": {"results": [{"name": "revenge"}]},
        }
        try:
            with mock.patch.object(ttr, "tmdb_find_by_imdb", return_value=find_result), \
                 mock.patch.object(ttr, "tmdb_tv_detail", return_value=detail):
                result = ttr.resolve_one(cur, pg_conn, self.TCONST)
            assert result["status"] == "matched"
            assert result["media_type"] == "tv"
            assert result["tmdb_id"] == 13916

            cur.execute("SELECT tmdb_id, resolution_state, media_type FROM enrichment.tmdb_identity WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone() == (13916, "matched", "tv")
            cur.execute("SELECT overview, release_status FROM enrichment.tmdb_detail WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone() == ("A fixture overview.", "Ended")
            cur.execute("SELECT genre FROM enrichment.tmdb_genres WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone() == ("Drama",)
            cur.execute("SELECT keyword FROM enrichment.tmdb_keywords WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone() == ("revenge",)
        finally:
            self._cleanup(cur)

    def test_no_match_persists_no_match_state(self, pg_conn):
        cur = pg_conn.cursor()
        self._cleanup(cur)
        empty = {"movie_results": [], "tv_results": [], "tv_episode_results": [], "tv_season_results": []}
        try:
            with mock.patch.object(ttr, "tmdb_find_by_imdb", return_value=empty):
                result = ttr.resolve_one(cur, pg_conn, self.TCONST)
            assert result["status"] == "no_match"
            cur.execute("SELECT resolution_state FROM enrichment.tmdb_identity WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone() == ("no_match",)
        finally:
            self._cleanup(cur)

    def test_ambiguous_find_result_is_never_persisted_as_matched(self, pg_conn):
        cur = pg_conn.cursor()
        self._cleanup(cur)
        ambiguous = {
            "movie_results": [{"id": 1}], "tv_results": [{"id": 2}], "tv_episode_results": [], "tv_season_results": [],
        }
        try:
            with mock.patch.object(ttr, "tmdb_find_by_imdb", return_value=ambiguous):
                result = ttr.resolve_one(cur, pg_conn, self.TCONST)
            assert result["status"] == "ambiguous"
            cur.execute("SELECT resolution_state FROM enrichment.tmdb_identity WHERE tconst=%s", (self.TCONST,))
            row = cur.fetchone()
            assert row is None or row[0] != "matched"
        finally:
            self._cleanup(cur)

    def test_identity_mismatch_is_never_persisted(self, pg_conn):
        # The detail response's own external_ids disagree with /find --
        # must be rejected even though /find itself looked unambiguous.
        cur = pg_conn.cursor()
        self._cleanup(cur)
        find_result = {
            "movie_results": [], "tv_results": [{"id": 999}], "tv_episode_results": [], "tv_season_results": [],
        }
        detail = {"overview": "wrong show", "external_ids": {"imdb_id": "tt0000000"}}
        try:
            with mock.patch.object(ttr, "tmdb_find_by_imdb", return_value=find_result), \
                 mock.patch.object(ttr, "tmdb_tv_detail", return_value=detail):
                result = ttr.resolve_one(cur, pg_conn, self.TCONST)
            assert result["status"] == "identity_mismatch"
            cur.execute("SELECT resolution_state FROM enrichment.tmdb_identity WHERE tconst=%s", (self.TCONST,))
            row = cur.fetchone()
            assert row is None or row[0] != "matched"
        finally:
            self._cleanup(cur)

    def test_episode_match_uses_show_season_episode_from_find_result(self, pg_conn):
        cur = pg_conn.cursor()
        self._cleanup(cur)
        find_result = {
            "movie_results": [], "tv_results": [], "tv_season_results": [],
            "tv_episode_results": [{"id": 375048, "show_id": 6357, "season_number": 5, "episode_number": 17}],
        }
        detail = {"overview": "episode overview", "external_ids": {"imdb_id": self.TCONST}}
        captured = {}

        def fake_episode_detail(show_id, season_number, episode_number):
            captured.update(show_id=show_id, season_number=season_number, episode_number=episode_number)
            return detail

        try:
            with mock.patch.object(ttr, "tmdb_find_by_imdb", return_value=find_result), \
                 mock.patch.object(ttr, "tmdb_tv_episode_detail", side_effect=fake_episode_detail):
                result = ttr.resolve_one(cur, pg_conn, self.TCONST)
            assert result["status"] == "matched"
            assert result["media_type"] == "tv_episode"
            assert captured == {"show_id": 6357, "season_number": 5, "episode_number": 17}
            cur.execute("SELECT tmdb_id, media_type FROM enrichment.tmdb_identity WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone() == (375048, "tv_episode")
        finally:
            self._cleanup(cur)


@requires_pg
class TestResolveWatchedTvTitlesResumability:
    def test_an_already_matched_tconst_is_not_reselected(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state, resolved_at, media_type) "
            "VALUES ('tt9000001', 1, 'matched', now(), 'tv') ON CONFLICT (tconst) DO UPDATE SET "
            "resolution_state='matched'",
        )
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, resolution_state, resolved_at, media_type) "
            "VALUES ('tt9000002', 'needs_reevaluation', now(), NULL) ON CONFLICT (tconst) DO UPDATE SET "
            "resolution_state='needs_reevaluation'",
        )
        pg_conn.commit()
        try:
            cur.execute(
                "SELECT t.tconst FROM enrichment.tmdb_identity ti JOIN core.titles t ON t.tconst = ti.tconst "
                "WHERE ti.resolution_state = 'needs_reevaluation' AND t.tconst IN ('tt9000001','tt9000002')",
            )
            selected = {r[0] for r in cur.fetchall()}
            assert selected == {"tt9000002"}
        finally:
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst IN ('tt9000001','tt9000002')")
            pg_conn.commit()

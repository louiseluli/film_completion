"""Tests for the 05_enrich.py force-refresh data-loss fix.

Regression coverage for: a --force re-enrichment used to unconditionally
overwrite an existing title_enrichment/person_enrichment row with an
almost-empty record whenever the TMDB re-fetch failed (rate limit, outage,
delisted title, ...), silently destroying previously-good data. It should
now keep the existing row instead.
"""

from __future__ import annotations

import importlib
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from config import ENRICHMENT_STALE_DAYS

enrich = importlib.import_module("05_enrich")


def _tmdb_find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _tmdb_detail(tmdb_id: int) -> dict:
    return {
        "id": tmdb_id,
        "overview": "A thrilling story about a hero.",
        "tagline": "Nothing is as it seems.",
        "poster_path": "/poster.jpg",
        "backdrop_path": "/backdrop.jpg",
        "belongs_to_collection": None,
        "budget": 1_000_000,
        "revenue": 5_000_000,
        "spoken_languages": [{"iso_639_1": "en", "english_name": "English"}],
        "genres": [{"name": "Action"}],
        "origin_country": ["US"],
        "original_language": "en",
        "vote_average": 7.5,
        "vote_count": 1234,
        "popularity": 42.0,
        "external_ids": {"wikidata_id": "Q12345"},
        "keywords": {"keywords": [{"id": 1, "name": "hero"}]},
        "images": {"backdrops": [], "posters": [], "logos": []},
        "recommendations": {"results": []},
    }


def _tmdb_person_detail(tmdb_id: int) -> dict:
    return {
        "id": tmdb_id,
        "profile_path": "/profile.jpg",
        "biography": "A celebrated filmmaker.",
        "birthday": "1970-01-01",
        "deathday": None,
        "gender": 2,
        "also_known_as": ["Alias"],
        "place_of_birth": "Nowhere",
        "homepage": None,
        "images": {"profiles": []},
    }


@pytest.fixture()
def enrich_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    # Tables owned by 03_build_database.py that enrich.py reads from.
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY,
            primaryTitle TEXT,
            genres TEXT,
            startYear INTEGER
        );
        CREATE TABLE title_akas (
            titleId TEXT,
            language TEXT
        );
        CREATE TABLE persons (
            nconst TEXT PRIMARY KEY,
            primaryName TEXT
        );
    """)
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
        ("tt0000001", "Alpha Movie", "Action,Drama"),
    )
    conn.execute(
        "INSERT INTO persons (nconst, primaryName) VALUES (?, ?)",
        ("nm0000001", "Some Director"),
    )
    conn.commit()

    enrich.ensure_schema(conn)
    yield conn
    conn.close()


class TestEnrichTitleForceOverwriteGuard:
    def test_successful_enrich_stores_tmdb_data(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        assert result is not None
        assert result["tmdb_id"] == 999
        assert result["overview"] == "A thrilling story about a hero."
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["overview"] == "A thrilling story about a hero."
        assert row["poster_path"] == "/poster.jpg"

    def test_force_refetch_failure_keeps_existing_data(self, enrich_db):
        """A --force re-run whose TMDB call fails must not blank out good data."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        # Re-run with --force, but this time TMDB finds nothing (rate limit,
        # outage, delisted title, ...).
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] == 999
        assert result["overview"] == "A thrilling story about a hero."
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999, "Existing tmdb_id was wiped by a failed re-fetch"
        assert row["overview"] == "A thrilling story about a hero.", (
            "Existing overview was wiped by a failed re-fetch"
        )
        assert row["poster_path"] == "/poster.jpg"

    def test_first_ever_enrich_with_no_tmdb_match_stores_blank_record(self, enrich_db):
        """A brand-new title with genuinely no prior data still gets a blank
        row on a failed lookup — there's nothing to preserve."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] is None
        assert result["overview"] == ""


class TestEnrichPersonForceOverwriteGuard:
    def test_force_refetch_failure_keeps_existing_data(self, enrich_db):
        with mock.patch.object(
            enrich, "tmdb_find_by_imdb", return_value={"person_results": [{"id": 555}]},
        ), mock.patch.object(enrich, "tmdb_person_detail", return_value=_tmdb_person_detail(555)):
            enrich.enrich_person(enrich_db, "nm0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = enrich.enrich_person(enrich_db, "nm0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] == 555
        assert result["biography"] == "A celebrated filmmaker."
        row = enrich_db.execute(
            "SELECT * FROM person_enrichment WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 555, "Existing tmdb_id was wiped by a failed re-fetch"
        assert row["biography"] == "A celebrated filmmaker."


class TestDddFindByImdbYearDisambiguation:
    """Regression coverage for: the fallback (no exact imdbId match) used to
    return the *first* "Movie" search result unconditionally, risking a
    trigger-warning mismatch for any title/remake name collision (e.g.
    multiple films named "It"). It should now prefer a result whose
    releaseYear matches ours."""

    SEARCH_RESULTS = {
        "items": [
            {"id": 1, "imdbId": "tt_other_1990", "itemType": {"name": "Movie"}, "releaseYear": "1990"},
            {"id": 2, "imdbId": "tt_other_2017", "itemType": {"name": "Movie"}, "releaseYear": "2017"},
        ]
    }

    def test_picks_matching_release_year_over_first_result(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt9999999", "It", release_year=2017)

        assert result == {"id": 2}

    def test_no_result_matches_year_returns_none(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt9999999", "It", release_year=2005)

        assert result is None

    def test_falls_back_to_first_movie_when_year_unknown(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt9999999", "It", release_year=None)

        assert result == {"id": 1}

    def test_exact_imdb_id_match_wins_regardless_of_year(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt_other_1990", "It", release_year=2017)

        assert result == {"id": 1}


class TestIsStale:
    def test_none_is_stale(self):
        assert enrich._is_stale(None) is True

    def test_empty_string_is_stale(self):
        assert enrich._is_stale("") is True

    def test_unparseable_string_is_stale(self):
        assert enrich._is_stale("not-a-date") is True

    def test_recent_timestamp_is_not_stale(self):
        recent = datetime.now(timezone.utc).isoformat()
        assert enrich._is_stale(recent) is False

    def test_old_timestamp_is_stale(self):
        old = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 1)
        ).isoformat()
        assert enrich._is_stale(old) is True


class TestStalenessTriggersReEnrichment:
    """Regression coverage for: enrich_title/enrich_person used to skip any
    title/person with an existing row, forever — TMDB rating, popularity,
    and vote-count data stayed frozen at whatever it was on first
    enrichment even on routine incremental re-runs. A row older than
    ENRICHMENT_STALE_DAYS should now be re-fetched without needing
    --force."""

    def test_fresh_existing_row_is_skipped_without_force(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb") as mock_find:
            enrich.enrich_title(enrich_db, "tt0000001")
            mock_find.assert_not_called()

    def test_stale_existing_row_triggers_refetch_without_force(self, enrich_db):
        stale_at = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 1)
        ).isoformat()
        enrich_db.execute(
            """INSERT INTO title_enrichment (tconst, tmdb_id, overview, enriched_at)
               VALUES (?, ?, ?, ?)""",
            ("tt0000001", 111, "Old overview.", stale_at),
        )
        enrich_db.commit()

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)) as mock_find,
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        mock_find.assert_called_once()
        assert result["tmdb_id"] == 999
        assert result["overview"] == "A thrilling story about a hero."

    def test_stale_row_refetch_failure_keeps_existing_data(self, enrich_db):
        """Same data-preservation guarantee as --force: a stale row whose
        re-fetch fails must not be blanked out either."""
        stale_at = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 1)
        ).isoformat()
        enrich_db.execute(
            """INSERT INTO title_enrichment (tconst, tmdb_id, overview, enriched_at)
               VALUES (?, ?, ?, ?)""",
            ("tt0000001", 111, "Old overview.", stale_at),
        )
        enrich_db.commit()

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        assert result["tmdb_id"] == 111
        assert result["overview"] == "Old overview."


class TestCollectAllMoviesQualityPoolFilter:
    """Regression coverage for: --all-movies had no quality filter at all —
    it would eventually enrich every movie/tvMovie title in the DB (892K on
    the real dataset, ~15 days of API calls), the overwhelming majority of
    which fall outside the same rating/vote "quality pool" the feature
    builders and recommender candidate queries already restrict themselves
    to, and can therefore never actually surface as a recommendation."""

    @pytest.fixture()
    def movies_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, startYear INTEGER);
            CREATE TABLE ratings (
                tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER
            );
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY);
        """)
        rows = [
            ("tt_high_quality", "movie", 7.5, 10000, 1985),
            ("tt_low_votes", "movie", 8.0, 10, 1990),
            ("tt_low_rating", "movie", 3.0, 5000, 1995),
            ("tt_no_rating", "movie", None, None, 2000),
            ("tt_tv_series", "tvSeries", 8.0, 10000, 1985),  # excluded titleType
            ("tt_no_year", "movie", 6.0, 100, None),  # below the quality-pool vote bar
        ]
        for tconst, title_type, rating, votes, year in rows:
            conn.execute(
                "INSERT INTO titles (tconst, titleType, startYear) VALUES (?, ?, ?)",
                (tconst, title_type, year),
            )
            if rating is not None:
                conn.execute(
                    "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
                    (tconst, rating, votes),
                )
        conn.commit()
        yield conn
        conn.close()

    def test_no_filter_returns_all_movie_type_titles(self, movies_db):
        result = enrich._collect_all_movies(movies_db, batch_size=0)
        assert set(result) == {
            "tt_high_quality", "tt_low_votes", "tt_low_rating", "tt_no_rating", "tt_no_year",
        }

    def test_quality_pool_filter_excludes_low_quality_titles(self, movies_db):
        result = enrich._collect_all_movies(
            movies_db, batch_size=0, min_votes=500, min_rating=5.0,
        )
        assert result == ["tt_high_quality"]

    def test_already_enriched_titles_are_excluded(self, movies_db):
        movies_db.execute("INSERT INTO title_enrichment (tconst) VALUES (?)", ("tt_high_quality",))
        movies_db.commit()
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_votes=500, min_rating=5.0)
        assert result == []


class TestCollectAllMoviesYearRangeBatching:
    """Regression coverage for the year-range batching (--min-year/--max-year)
    used to run full "all movies" enrichment in decade-sized chunks instead
    of one multi-week unscoped run."""

    @pytest.fixture()
    def movies_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, startYear INTEGER);
            CREATE TABLE ratings (
                tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER
            );
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY);
        """)
        for tconst, year in [
            ("tt_1975", 1975), ("tt_1985", 1985), ("tt_1995", 1995),
            ("tt_2005", 2005), ("tt_no_year", None),
        ]:
            conn.execute(
                "INSERT INTO titles (tconst, titleType, startYear) VALUES (?, 'movie', ?)",
                (tconst, year),
            )
        conn.commit()
        yield conn
        conn.close()

    def test_year_range_scopes_to_decade(self, movies_db):
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_year=1980, max_year=1989)
        assert result == ["tt_1985"]

    def test_no_year_bound_includes_null_year_titles(self, movies_db):
        # After all decade batches run, a final unscoped call should still
        # pick up NULL-startYear titles that no year-bounded batch can reach.
        result = enrich._collect_all_movies(movies_db, batch_size=0)
        assert set(result) == {"tt_1975", "tt_1985", "tt_1995", "tt_2005", "tt_no_year"}

    def test_min_year_only_is_open_ended(self, movies_db):
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_year=2000)
        assert result == ["tt_2005"]


class TestDddNetworkResilience:
    """Regression coverage for: ddd_search/ddd_media had no retry on
    network errors or 429s at all (unlike the TMDB equivalent), so a
    transient DDD network blip mid-enrich_title raised uncaught, discarding
    an otherwise-successful TMDB fetch for that title. At the scale of a
    multi-day, 60K+ title bulk enrichment run, transient blips are
    inevitable and shouldn't waste completed TMDB work."""

    def test_network_error_retries_then_succeeds(self):
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"items": []}
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=[enrich.requests.exceptions.ConnectionError("boom"), ok_response],
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle_ddd"),
        ):
            result = enrich.ddd_search("Some Title")

        assert result == {"items": []}

    def test_network_error_exhausts_retries_without_raising(self):
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=enrich.requests.exceptions.ConnectionError("boom"),
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle_ddd"),
        ):
            result = enrich.ddd_search("Some Title")  # must not raise

        assert result is None

    def test_429_backs_off_and_retries(self):
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "1"})
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"id": 1}
        with (
            mock.patch.object(enrich.requests, "get", side_effect=[rate_limited, ok_response]),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle_ddd"),
        ):
            result = enrich.ddd_media(123)

        assert result == {"id": 1}

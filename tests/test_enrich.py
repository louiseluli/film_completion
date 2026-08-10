"""Tests for the pipeline/enrich.py force-refresh data-loss fix.

Regression coverage for: a --force re-enrichment used to unconditionally
overwrite an existing title_enrichment/person_enrichment row with an
almost-empty record whenever the TMDB re-fetch failed (rate limit, outage,
delisted title, ...), silently destroying previously-good data. It should
now keep the existing row instead.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

import pipeline.enrich as enrich
from config import ENRICHMENT_STALE_DAYS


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

    # Tables owned by pipeline/build_database.py that enrich.py reads from.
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
        CREATE TABLE title_genres (
            tconst TEXT NOT NULL,
            genre  TEXT NOT NULL,
            PRIMARY KEY (tconst, genre)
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
            mock.patch.object(enrich, "_throttle"),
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
            mock.patch.object(enrich, "_throttle"),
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
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.ddd_media(123)

        assert result == {"id": 1}


class TestWikidataNetworkResilience:
    """Regression coverage for: wikidata_get_entity/wikidata_get_labels had
    no retry at all (unlike TMDB/DDD) — a single 429 permanently gave up
    on that title for the run. Confirmed live: this happened within the
    first ~7 requests of a real Wikidata enrichment batch, silently
    leaving award/genre/review-score data missing."""

    def test_network_error_retries_then_succeeds(self):
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"entities": {"Q1": {"labels": {}}}}
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=[enrich.requests.exceptions.ConnectionError("boom"), ok_response],
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.wikidata_get_entity("Q1")

        assert result == {"labels": {}}

    def test_network_error_exhausts_retries_without_raising(self):
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=enrich.requests.exceptions.ConnectionError("boom"),
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.wikidata_get_entity("Q1")  # must not raise

        assert result is None

    def test_429_backs_off_and_retries(self):
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "1"})
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"entities": {"Q1": {"labels": {}}}}
        with (
            mock.patch.object(enrich.requests, "get", side_effect=[rate_limited, ok_response]),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.wikidata_get_entity("Q1")

        assert result == {"labels": {}}


class TestMergeLanguages:
    """Regression coverage for: _merge_languages used to also merge in
    title_akas.language codes as if they were "spoken in the film"
    languages. That column actually records what language an *alternate
    title variant* is registered under (e.g. a Hindi-market title listing
    for an English-dialogue film) — a completely different concept.
    Confirmed on real data: this made The Godfather (English/Italian/Latin
    dialogue) show ~29 "spoken languages" including Hindi, Croatian,
    Uzbek, and Kazakh, sourced entirely from its international title-
    variant AKAs. Fixed by dropping the AKA-language merge entirely."""

    def test_only_reflects_tmdb_spoken_languages(self):
        tmdb_languages = [
            {"iso_639_1": "en", "english_name": "English"},
            {"iso_639_1": "it", "english_name": "Italian"},
        ]
        result = json.loads(enrich._merge_languages(tmdb_languages))
        assert result == [
            {"iso": "en", "name": "English"},
            {"iso": "it", "name": "Italian"},
        ]

    def test_deduplicates_by_iso_code(self):
        tmdb_languages = [
            {"iso_639_1": "en", "english_name": "English"},
            {"iso_639_1": "en", "english_name": "English"},
        ]
        result = json.loads(enrich._merge_languages(tmdb_languages))
        assert len(result) == 1

    def test_empty_input_returns_empty_list(self):
        assert json.loads(enrich._merge_languages([])) == []

    def test_signature_no_longer_accepts_akas_language_list(self):
        # A single-argument call (TMDB languages only) must work — the old
        # two-argument (aka_langs, tmdb_languages) signature is gone.
        import inspect
        sig = inspect.signature(enrich._merge_languages)
        assert len(sig.parameters) == 1


class TestRecommendationTconstResolution:
    """Regression coverage for: title_recommendations.recommended_tconst was
    hardcoded to None ("we don't have IMDb IDs for recs without extra API
    calls"), even when the recommended film was already sitting in our own
    title_enrichment table under the same tmdb_id. Resolving it via a local
    join costs nothing and doesn't require any extra network call."""

    def test_resolves_recommendation_already_in_our_catalog(self, enrich_db):
        # tt0000002 is already enriched under tmdb_id 555.
        enrich_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
            ("tt0000002", "Beta Movie", "Drama"),
        )
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(555)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(555)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000002")

        detail = _tmdb_detail(999)
        detail["recommendations"] = {"results": [
            {"id": 555, "title": "Beta Movie", "vote_average": 7.0, "vote_count": 100},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        row = enrich_db.execute(
            "SELECT recommended_tconst FROM title_recommendations "
            "WHERE tconst = ? AND recommended_tmdb_id = 555",
            ("tt0000001",),
        ).fetchone()
        assert row["recommended_tconst"] == "tt0000002"

    def test_recommendation_outside_our_catalog_stays_null(self, enrich_db):
        detail = _tmdb_detail(999)
        detail["recommendations"] = {"results": [
            {"id": 777777, "title": "Unknown Movie", "vote_average": 5.0, "vote_count": 10},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        row = enrich_db.execute(
            "SELECT recommended_tconst FROM title_recommendations "
            "WHERE tconst = ? AND recommended_tmdb_id = 777777",
            ("tt0000001",),
        ).fetchone()
        assert row["recommended_tconst"] is None


def _wd_qid_claim(value_qid: str, qualifiers: dict[str, str] | None = None) -> dict:
    """Build a synthetic Wikidata claim with a QID mainsnak value and
    optional QID-valued qualifiers, matching the real shape returned by
    wikidata_get_entity (verified against the live Q44578/Titanic entity)."""
    claim = {"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": value_qid}}}}
    if qualifiers:
        claim["qualifiers"] = {
            prop: [{"datavalue": {"type": "wikibase-entityid", "value": {"id": qid}}}]
            for prop, qid in qualifiers.items()
        }
    return claim


class TestWikidataAssessmentIngestion:
    """Regression coverage for: P5021 (assessment — Bechdel test, Vito Russo
    test, Mako Mori test, etc.) was fetched from Wikidata alongside P136/
    P166/P1411/P444 but never stored anywhere. Verified against the real
    Q44578 (Titanic) entity: mainsnak is the test's QID, qualifier P9259
    holds the pass/fail result QID, qualifier P1013 optionally holds a
    methodology note QID."""

    def _entity(self):
        return {
            "claims": {
                "P5021": [
                    _wd_qid_claim("Q4165246", {"P9259": "Q105773168", "P1013": "Q93591279"}),
                    _wd_qid_claim("Q65043726", {"P9259": "Q30895441"}),  # no P1013
                ]
            }
        }

    def test_stores_test_result_and_criterion(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        labels = {
            "Q4165246": "Bechdel test", "Q105773168": "passes", "Q93591279": "criterion note",
            "Q65043726": "Vito Russo test", "Q30895441": "fails",
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=labels),
        ):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        rows = {
            r["test_label"]: r
            for r in enrich_db.execute(
                "SELECT * FROM title_wikidata_assessments WHERE tconst = ?", ("tt0000001",)
            )
        }
        assert rows["Bechdel test"]["result_label"] == "passes"
        assert rows["Bechdel test"]["criterion_label"] == "criterion note"
        assert rows["Vito Russo test"]["result_label"] == "fails"
        assert rows["Vito Russo test"]["criterion_qid"] is None

    def test_no_p5021_claims_leaves_table_empty(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        count = enrich_db.execute(
            "SELECT COUNT(*) FROM title_wikidata_assessments WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert count == 0


class TestWikidataThematicTagIngestion:
    """Regression coverage for: P921 (main subject) and P180 (depicts) were
    identified as potential keyword signals but never ingested. Both
    properties are flat QID lists (verified against the live Titanic
    entity) so they're merged into one table tagged by source, since they
    overlap heavily (e.g. Titanic's P921 and P180 both list "sinking of
    the RMS Titanic")."""

    def _entity(self):
        return {
            "claims": {
                "P921": [_wd_qid_claim("Q25173"), _wd_qid_claim("Q1130615")],
                "P180": [_wd_qid_claim("Q1130615")],  # overlaps with P921
            }
        }

    def test_stores_both_properties_with_distinct_source_tags(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        labels = {"Q25173": "distinction", "Q1130615": "shipwrecking"}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=labels),
        ):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        rows = list(enrich_db.execute(
            "SELECT theme_qid, theme_label, source FROM title_wikidata_themes "
            "WHERE tconst = ? ORDER BY theme_qid, source",
            ("tt0000001",),
        ))
        assert len(rows) == 3  # Q25173/main_subject, Q1130615/main_subject, Q1130615/depicts
        sources_for_shared_qid = {r["source"] for r in rows if r["theme_qid"] == "Q1130615"}
        assert sources_for_shared_qid == {"main_subject", "depicts"}


class TestWikidataDuplicateAwardQidNoLongerCrashes:
    """Regression coverage for: title_awards has UNIQUE(tconst, award_qid,
    result), but the P166/P1411 ingestion used a plain INSERT. Confirmed
    live: Titanic's real Wikidata entity (Q44578) has the same award_qid
    (Q1320315) listed twice under P166, which raised
    sqlite3.IntegrityError and killed the entire enrich_title_wikidata
    transaction for that title (rolled back by _batch_enrich, logged as a
    silent per-title failure)."""

    def test_duplicate_won_award_qid_does_not_raise(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        entity = {
            "claims": {
                "P166": [_wd_qid_claim("Q1320315"), _wd_qid_claim("Q1320315")],
            }
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q1320315": "Some Award"}),
        ):
            result = enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)  # must not raise

        assert result is True
        rows = list(enrich_db.execute(
            "SELECT * FROM title_awards WHERE tconst = ? AND award_qid = ?",
            ("tt0000001", "Q1320315"),
        ))
        assert len(rows) == 1


class TestTmdbVideosAndCertifications:
    """Regression coverage for: append_to_response already fetched `videos`
    on every single title enrichment call (zero extra API cost), but
    nothing ever read it — trailer/clip data was silently discarded on
    every run. release_dates (content certifications) wasn't fetched at
    all, despite being addable to the same append_to_response call for
    free and being data IMDb doesn't have at all."""

    def test_stores_official_trailer(self, enrich_db):
        detail = _tmdb_detail(999)
        detail["videos"] = {"results": [
            {"key": "abc123", "site": "YouTube", "type": "Trailer",
             "name": "Official Trailer", "official": True, "size": 1080},
            {"key": "", "site": "YouTube", "type": "Clip", "name": "no key, skip"},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        rows = list(enrich_db.execute(
            "SELECT * FROM title_videos WHERE tconst = ?", ("tt0000001",)
        ))
        assert len(rows) == 1
        assert rows[0]["video_key"] == "abc123"
        assert rows[0]["official"] == 1

    def test_stores_one_certification_per_country(self, enrich_db):
        detail = _tmdb_detail(999)
        detail["release_dates"] = {"results": [
            {"iso_3166_1": "US", "release_dates": [
                {"certification": "", "type": 1},
                {"certification": "PG-13", "type": 3},
            ]},
            {"iso_3166_1": "GB", "release_dates": [{"certification": "12A", "type": 3}]},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        certs = {
            r["country"]: r["certification"]
            for r in enrich_db.execute(
                "SELECT country, certification FROM title_certifications WHERE tconst = ?",
                ("tt0000001",),
            )
        }
        assert certs == {"US": "PG-13", "GB": "12A"}


def _wd_mono_claim(text: str, lang: str) -> dict:
    return {"mainsnak": {"datavalue": {"type": "monolingualtext", "value": {"text": text, "language": lang}}}}


def _wd_string_claim(value: str) -> dict:
    return {"mainsnak": {"datavalue": {"type": "string", "value": value}}}


def _wd_time_claim(iso_time: str) -> dict:
    return {"mainsnak": {"datavalue": {"type": "time", "value": {"time": iso_time}}}}


class TestEnrichPersonWikidata:
    """Regression coverage for: person-level Wikidata enrichment (P21
    gender, P27 citizenship, P1559 native name, P1477 birth name, P1449
    nickname, P106 occupation, P22/P25/P3373/P451/P26/P40/P3342 relations,
    P166/P1411 awards, P570/P1196/P509 death details, P800/P1050/P1303
    niche facts) was entirely absent — only movies got Wikidata enrichment.
    Verified against real entities (Kate Winslet Q202765, Toshiro Mifune
    Q37001, Diane Keaton Q102642) across 12 people spanning 5 continents."""

    def _entity(self):
        return {
            "claims": {
                "P21": [_wd_qid_claim("Q6581072")],
                "P27": [_wd_qid_claim("Q145"), _wd_qid_claim("Q30")],  # dual citizenship
                "P1559": [_wd_mono_claim("三船 敏郎", "ja")],
                "P1477": [_wd_mono_claim("Birth Name Example", "en")],
                "P1449": [_wd_mono_claim("世界のミフネ", "ja"), _wd_mono_claim("The Wolf", "en")],
                "P552": [_wd_qid_claim("Q789447")],
                "P18": [_wd_string_claim("Example.jpg")],
                "P109": [_wd_string_claim("Signature.png")],
                "P742": [_wd_string_claim("Pseudonym Example")],
                "P1814": [_wd_string_claim("みふね としろう")],
                "P1801": [_wd_string_claim("Plaque.jpg")],
                "P1442": [_wd_string_claim("Grave.jpg")],
                "P570": [_wd_time_claim("+2015-07-10T00:00:00Z")],
                "P1196": [_wd_qid_claim("Q3739104")],
                "P509": [_wd_qid_claim("Q12192")],
                "P22": [_wd_qid_claim("Q1000001")],
                "P26": [_wd_qid_claim("Q1000002")],
                "P106": [_wd_qid_claim("Q10800557"), _wd_qid_claim("Q2526255")],
                "P166": [_wd_qid_claim("Q103360")],
                "P1411": [_wd_qid_claim("Q103618")],
                "P800": [_wd_qid_claim("Q179673")],
                "P1050": [_wd_qid_claim("Q12206")],
                "P1303": [_wd_qid_claim("Q6607")],
            }
        }

    def _labels(self):
        return {
            "Q6581072": "male", "Q145": "United Kingdom", "Q30": "United States",
            "Q789447": "left-handedness", "Q3739104": "natural causes", "Q12192": "pneumonia",
            "Q1000001": "Some Father", "Q1000002": "Some Spouse",
            "Q10800557": "film actor", "Q2526255": "film director",
            "Q103360": "Academy Award", "Q103618": "Golden Globe Award",
            "Q179673": "Some Notable Film", "Q12206": "influenza", "Q6607": "guitar",
        }

    def test_stores_identity_and_citizenship(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            result = enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        assert result is True
        row = enrich_db.execute(
            "SELECT * FROM person_enrichment WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["wd_gender"] == "male"
        assert row["native_name"] == "三船 敏郎"
        assert row["native_name_lang"] == "ja"
        assert row["birth_name"] == "Birth Name Example"
        assert row["nickname"] == "The Wolf"  # prefers English over Japanese variant
        assert row["handedness"] == "left-handedness"
        assert row["name_in_kana"] == "みふね としろう"
        assert row["wd_image_filename"] == "Example.jpg"

        citizenships = {
            r["country_label"]
            for r in enrich_db.execute(
                "SELECT country_label FROM person_citizenship WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert citizenships == {"United Kingdom", "United States"}

    def test_stores_death_details(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        row = enrich_db.execute(
            "SELECT * FROM person_death_details WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["death_date"] == "2015-07-10"
        assert row["manner_of_death_label"] == "natural causes"
        assert row["cause_of_death_label"] == "pneumonia"

    def test_relations_resolve_related_nconst_when_match_exists(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO persons (nconst, primaryName) VALUES (?, ?)",
            ("nm0000099", "Some Spouse"),
        )
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        rows = {
            r["relation_type"]: (r["related_label"], r["related_nconst"])
            for r in enrich_db.execute(
                "SELECT relation_type, related_label, related_nconst FROM person_relations WHERE nconst = ?",
                ("nm0000001",),
            )
        }
        assert rows["father"] == ("Some Father", None)  # no matching person in our DB
        assert rows["spouse"] == ("Some Spouse", "nm0000099")  # resolved by name match

    def test_stores_occupations_awards_and_niche_facts(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        occupations = {
            r["occupation_label"]
            for r in enrich_db.execute(
                "SELECT occupation_label FROM person_occupations WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert occupations == {"film actor", "film director"}

        awards = {
            r["result"]: r["award_label"]
            for r in enrich_db.execute(
                "SELECT result, award_label FROM person_awards WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert awards == {"won": "Academy Award", "nominated": "Golden Globe Award"}

        facts = {
            r["fact_type"]: r["value_label"]
            for r in enrich_db.execute(
                "SELECT fact_type, value_label FROM person_wikidata_facts WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert facts == {
            "notable_work": "Some Notable Film",
            "medical_condition": "influenza",
            "instrument": "guitar",
        }


class TestEnrichPersonPreservesWikidataColumnsOnRefresh:
    """Regression coverage for: enrich_person used a blanket INSERT OR
    REPLACE on person_enrichment, which also carries Wikidata-derived
    columns (wd_gender, native_name, death details' sibling columns, ...)
    written separately by enrich_person_wikidata. Because those columns
    weren't in enrich_person's own INSERT column list, a later TMDB-only
    re-enrichment would silently null them all out via SQLite's REPLACE
    semantics (delete-then-insert). Fixed with an explicit upsert that only
    touches enrich_person's own columns."""

    def test_tmdb_reenrichment_does_not_wipe_wikidata_columns(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"person_results": [{"id": 42}]}),
            mock.patch.object(enrich, "tmdb_person_detail", return_value=_tmdb_person_detail(42)),
        ):
            enrich.enrich_person(enrich_db, "nm0000001")

        # Simulate enrich_person_wikidata having already run and set WD columns.
        enrich_db.execute(
            "UPDATE person_enrichment SET wd_gender = ?, native_name = ? WHERE nconst = ?",
            ("male", "三船 敏郎", "nm0000001"),
        )
        enrich_db.commit()

        # A later force TMDB-only re-enrichment must not wipe those columns.
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"person_results": [{"id": 42}]}),
            mock.patch.object(enrich, "tmdb_person_detail", return_value=_tmdb_person_detail(42)),
        ):
            enrich.enrich_person(enrich_db, "nm0000001", force=True)

        row = enrich_db.execute(
            "SELECT wd_gender, native_name FROM person_enrichment WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["wd_gender"] == "male"
        assert row["native_name"] == "三船 敏郎"


class TestEnsureSchemaMigratesExistingPersonEnrichmentTable:
    """Regression coverage for: CREATE TABLE IF NOT EXISTS is a no-op on a
    table that already exists — it does NOT add new columns. Every deployed
    database already had a person_enrichment table before this session's
    Wikidata columns were added to its CREATE TABLE definition, so those
    columns would never actually appear without an explicit ALTER TABLE.
    Confirmed live: ensure_schema() ran clean on the real database, then
    enrich_person() immediately crashed with "table person_enrichment has
    no column named wikidata_id". title_enrichment already had a
    corresponding migration list for exactly this reason; person_enrichment
    only had one hardcoded column (filmography_completed) before this fix."""

    def test_new_wikidata_columns_are_added_to_pre_existing_table(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        # Simulate a deployed DB: person_enrichment exists but predates the
        # Wikidata columns (mirrors the table's shape before this session).
        conn.execute("""
            CREATE TABLE person_enrichment (
                nconst TEXT PRIMARY KEY,
                tmdb_id INTEGER,
                profile_path TEXT,
                biography TEXT,
                birthday TEXT,
                deathday TEXT,
                gender INTEGER,
                also_known_as TEXT,
                place_of_birth TEXT,
                homepage TEXT,
                enriched_at TEXT
            )
        """)
        conn.commit()

        enrich.ensure_schema(conn)

        cols = {row[1] for row in conn.execute("PRAGMA table_info(person_enrichment)").fetchall()}
        for expected in ("wikidata_id", "wd_gender", "native_name", "native_name_lang",
                         "birth_name", "nickname", "handedness", "known_for_department"):
            assert expected in cols, f"{expected} missing after migration"


class TestCollectPersonsCreditCountColumn:
    """Regression coverage for: every bulk person-collection query ordered
    by persons.creditCount, a column that has never existed on this
    dataset's persons table (confirmed live: 'no such column: creditCount'
    on the very first --batch-persons run against the real database).
    This affected _collect_persons (--batch-persons), _collect_expand_persons
    (--expand), and _run_auto's watched-persons step — meaning bulk person
    enrichment was never actually runnable through any CLI path, which is
    the real reason it was still essentially unstarted (10 persons, all
    from manual UI clicks) despite 26K+ people credited on watched titles."""

    @pytest.fixture()
    def persons_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, isWatched INTEGER DEFAULT 0);
            CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
            CREATE TABLE principals (tconst TEXT, nconst TEXT, category TEXT);
            CREATE TABLE person_enrichment (nconst TEXT PRIMARY KEY);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY);
        """)
        # nm_prolific appears on 2 watched titles, nm_single on 1.
        conn.execute("INSERT INTO titles VALUES ('tt1', 'movie', 1)")
        conn.execute("INSERT INTO titles VALUES ('tt2', 'movie', 1)")
        conn.execute("INSERT INTO titles VALUES ('tt3', 'movie', 0)")  # unwatched, excluded
        conn.execute("INSERT INTO persons VALUES ('nm_prolific', 'Prolific Person')")
        conn.execute("INSERT INTO persons VALUES ('nm_single', 'Single-Credit Person')")
        conn.execute("INSERT INTO principals VALUES ('tt1', 'nm_prolific', 'actor')")
        conn.execute("INSERT INTO principals VALUES ('tt2', 'nm_prolific', 'actor')")
        conn.execute("INSERT INTO principals VALUES ('tt1', 'nm_single', 'director')")
        conn.execute("INSERT INTO principals VALUES ('tt3', 'nm_single', 'actor')")  # unwatched-only credit
        conn.commit()
        yield conn
        conn.close()

    def test_collect_persons_does_not_raise_and_orders_by_credit_count(self, persons_db):
        args = argparse.Namespace(persons=[], batch_persons=True, force=False, batch_size=0)
        result = enrich._collect_persons(persons_db, args)
        assert result == ["nm_prolific", "nm_single"]

    def test_collect_persons_excludes_already_enriched(self, persons_db):
        persons_db.execute("INSERT INTO person_enrichment (nconst) VALUES ('nm_prolific')")
        persons_db.commit()
        args = argparse.Namespace(persons=[], batch_persons=True, force=False, batch_size=0)
        result = enrich._collect_persons(persons_db, args)
        assert result == ["nm_single"]

    def test_collect_expand_persons_does_not_raise(self, persons_db):
        persons_db.execute("INSERT INTO title_enrichment (tconst) VALUES ('tt1')")
        persons_db.commit()
        result = enrich._collect_expand_persons(persons_db, batch_size=0)
        assert set(result) == {"nm_prolific", "nm_single"}

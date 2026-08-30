"""Tests for pipeline/cinemorgue.py::enrich_title_cinemorgue — the
durable-state wrapper around enrich_title_deaths (Batch 2). Closes the
gap where cinemorgue_scraped (keyed by page_name) cannot represent
"this title was searched and no page exists," causing every 892k-scale
resume pass to redundantly re-search titles with no Cinemorgue coverage.
enrich_title_deaths itself is left unchanged and not retested here
(already covered by tests/test_cinemorgue.py)."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.cinemorgue as cm
from pipeline.cinemorgue_attempts import (
    CINEMORGUE_MATCHED,
    CINEMORGUE_NO_MATCH,
    CINEMORGUE_NOT_ATTEMPTED,
    apply_cinemorgue_attempts_schema,
    attempt_state,
)
from pipeline.cinemorgue import (
    CINEMORGUE_LOOKUP_FOUND,
    CINEMORGUE_LOOKUP_NO_MATCH,
    CINEMORGUE_LOOKUP_SOURCE_FAILURE,
    CINEMORGUE_TITLE_MATCHED,
    CINEMORGUE_TITLE_NO_MATCH,
    CINEMORGUE_TITLE_SOURCE_FAILURE,
    CinemorguePageLookupResult,
    CinemorgueSourceFailure,
    enrich_title_cinemorgue,
)

FILM_WIKITEXT = (
    "[http://www.imdb.com/title/tt0068646/ The Godfather]\n"
    "==Male Deaths==\n"
    "*[[Marlon Brando]] [''Don Vito Corleone'']\n"
)

FOUND = CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, "The Godfather (1972)")
NO_MATCH = CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)
SOURCE_FAILURE = CinemorguePageLookupResult(CINEMORGUE_LOOKUP_SOURCE_FAILURE, None)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
        "originalTitle TEXT, startYear INTEGER, titleType TEXT)"
    )
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
    conn.execute(
        "INSERT INTO titles VALUES ('tt0068646', 'The Godfather', 'The Godfather', 1972, 'movie')"
    )
    cm.ensure_schema(conn)
    conn.commit()
    yield conn
    conn.close()


class TestEnrichTitleCinemorgue:
    def test_page_found_returns_matched_and_stores_deaths(self, db):
        # find_cinemorgue_film_page_structured drives the wrapper's own
        # MATCHED/NO_MATCH/SOURCE_FAILURE classification; the unchanged
        # _find_cinemorgue_film_page/get_wikitext back enrich_title_deaths's
        # own (separate, unmodified) internal page lookup.
        with (
            mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=FOUND),
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT),
        ):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_MATCHED
        n = db.execute("SELECT COUNT(*) FROM cinemorgue_deaths WHERE tconst='tt0068646'").fetchone()[0]
        assert n == 1

    def test_no_page_found_returns_no_match(self, db):
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=NO_MATCH):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_NO_MATCH
        n = db.execute("SELECT COUNT(*) FROM cinemorgue_deaths WHERE tconst='tt0068646'").fetchone()[0]
        assert n == 0


class TestEnrichTitleCinemorgueSourceFailure:
    """Batch 2 finalization: a SOURCE_FAILURE must not be cached as
    NO_MATCH (that would wrongly declare 'this movie does not exist' on
    what may just be a transient outage), must remain retryable, and
    must preserve any existing deaths/categories from a prior successful
    scrape exactly."""

    def test_source_failure_returns_source_failure_outcome(self, db):
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=SOURCE_FAILURE):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_SOURCE_FAILURE

    def test_source_failure_writes_no_durable_state(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=SOURCE_FAILURE):
            enrich_title_cinemorgue(db, "tt0068646")
        assert attempt_state(db, "tt0068646") == CINEMORGUE_NOT_ATTEMPTED

    def test_source_failure_never_cached_as_no_match(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=SOURCE_FAILURE):
            enrich_title_cinemorgue(db, "tt0068646")
        assert attempt_state(db, "tt0068646") != CINEMORGUE_NO_MATCH

    def test_source_failure_remains_retryable(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=SOURCE_FAILURE):
            enrich_title_cinemorgue(db, "tt0068646")
        # No cache entry was written, so a later pass tries again for real
        # (not silently skipped the way a cached NO_MATCH/MATCHED would be).
        with (
            mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=FOUND),
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT),
        ):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_MATCHED

    def test_source_failure_preserves_existing_deaths(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=FOUND),
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT),
        ):
            enrich_title_cinemorgue(db, "tt0068646")
        before = [
            tuple(r) for r in db.execute(
                "SELECT * FROM cinemorgue_deaths WHERE tconst='tt0068646' ORDER BY 1"
            )
        ]
        assert len(before) == 1

        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=SOURCE_FAILURE):
            result = enrich_title_cinemorgue(db, "tt0068646", force=True)
        assert result == CINEMORGUE_TITLE_SOURCE_FAILURE

        after = [
            tuple(r) for r in db.execute(
                "SELECT * FROM cinemorgue_deaths WHERE tconst='tt0068646' ORDER BY 1"
            )
        ]
        assert after == before

    def test_underlying_exception_type_reachable(self):
        """CinemorgueSourceFailure is the exception _api_get(raise_on_failure=True)
        raises and find_cinemorgue_film_page_structured catches — confirm it's
        importable and a real Exception subclass, not just a string constant."""
        assert issubclass(CinemorgueSourceFailure, Exception)


class TestDurableCache:
    def test_matched_cached_zero_page_search_on_resume(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=FOUND),
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT),
        ):
            enrich_title_cinemorgue(db, "tt0068646")
        assert attempt_state(db, "tt0068646") == CINEMORGUE_MATCHED
        with mock.patch.object(
            cm, "find_cinemorgue_film_page_structured", side_effect=AssertionError("must not be called")
        ):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_MATCHED

    def test_no_match_cached_zero_page_search_on_resume(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=NO_MATCH):
            enrich_title_cinemorgue(db, "tt0068646")
        assert attempt_state(db, "tt0068646") == CINEMORGUE_NO_MATCH
        with mock.patch.object(
            cm, "find_cinemorgue_film_page_structured", side_effect=AssertionError("must not be called")
        ):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_NO_MATCH

    def test_force_bypasses_cache(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=NO_MATCH):
            enrich_title_cinemorgue(db, "tt0068646")
        with (
            mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=FOUND) as m,
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT),
        ):
            result = enrich_title_cinemorgue(db, "tt0068646", force=True)
        assert m.call_count == 1
        assert result == CINEMORGUE_TITLE_MATCHED

    def test_works_without_cache_table_installed(self, db):
        with mock.patch.object(cm, "find_cinemorgue_film_page_structured", return_value=NO_MATCH):
            result = enrich_title_cinemorgue(db, "tt0068646")
        assert result == CINEMORGUE_TITLE_NO_MATCH

    def test_state_not_attempted_before_first_call(self, db):
        apply_cinemorgue_attempts_schema(db)
        db.commit()
        assert attempt_state(db, "tt0068646") == CINEMORGUE_NOT_ATTEMPTED


class TestCinemorgueApiRetry:
    """_api_get now retries transient network failures 3x instead of
    giving up immediately (Batch 2) — mirrors _tmdb_get/_ddd_get/
    _wikidata_get's existing retry convention."""

    def test_retries_on_request_exception_then_succeeds(self):
        import requests

        call_count = {"n": 0}

        def flaky_get(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] < 3:
                raise requests.RequestException("simulated transient failure")
            resp = mock.Mock()
            resp.status_code = 200
            resp.raise_for_status = mock.Mock()
            resp.json = mock.Mock(return_value={"parse": {"wikitext": {"*": "content"}}})
            return resp

        with (
            mock.patch("pipeline.cinemorgue.requests.get", side_effect=flaky_get),
            mock.patch("pipeline.cinemorgue.time.sleep"),
        ):
            result = cm._api_get({"action": "parse", "page": "Test"})
        assert result == {"parse": {"wikitext": {"*": "content"}}}
        assert call_count["n"] == 3

    def test_gives_up_after_3_failures(self):
        import requests

        with (
            mock.patch("pipeline.cinemorgue.requests.get", side_effect=requests.RequestException("down")),
            mock.patch("pipeline.cinemorgue.time.sleep"),
        ):
            result = cm._api_get({"action": "parse", "page": "Test"})
        assert result is None


class TestCinemorgueRateLimitHandling:
    """Batch 9: a 429 is honored explicitly (Retry-After, elevated
    backoff) instead of falling through the generic RequestException
    path with only a fixed 1-2s backoff -- mirrors
    pipeline.enrich._handle_rate_limit's already-proven contract
    (including the Batch 5.1.1 fix: only a genuine 2xx clears backoff,
    never "any non-429")."""

    def teardown_method(self):
        # _backoff is module-level state; reset between tests.
        cm._backoff = 0.0

    def test_429_honors_retry_after_and_elevates_backoff(self):
        resp = mock.Mock()
        resp.status_code = 429
        resp.headers = {"Retry-After": "7"}
        with mock.patch("pipeline.cinemorgue.time.sleep"):
            assert cm._handle_cinemorgue_rate_limit(resp) is True
        assert cm._backoff == 8  # Retry-After + 1

    def test_429_without_retry_after_uses_default(self):
        resp = mock.Mock()
        resp.status_code = 429
        resp.headers = {}
        with mock.patch("pipeline.cinemorgue.time.sleep"):
            cm._handle_cinemorgue_rate_limit(resp)
        assert cm._backoff == 6  # default Retry-After (5) + 1

    def test_2xx_clears_elevated_backoff(self):
        cm._backoff = 50.0
        resp = mock.Mock()
        resp.status_code = 200
        assert cm._handle_cinemorgue_rate_limit(resp) is False
        assert cm._backoff == 0.0

    def test_non_429_error_does_not_clear_elevated_backoff(self):
        """A 5xx (or any non-429, non-2xx) must never be misread as
        recovery -- the exact Batch 5.1.1 regression, now guarded here
        for Cinemorgue too."""
        cm._backoff = 50.0
        resp = mock.Mock()
        resp.status_code = 503
        assert cm._handle_cinemorgue_rate_limit(resp) is False
        assert cm._backoff == 50.0

    def test_api_get_retries_429_and_succeeds_on_recovery(self):
        call_count = {"n": 0}

        def flaky_get(*args, **kwargs):
            call_count["n"] += 1
            resp = mock.Mock()
            if call_count["n"] < 2:
                resp.status_code = 429
                resp.headers = {"Retry-After": "1"}
            else:
                resp.status_code = 200
                resp.raise_for_status = mock.Mock()
                resp.json = mock.Mock(return_value={"parse": {"wikitext": {"*": "content"}}})
            return resp

        with (
            mock.patch("pipeline.cinemorgue.requests.get", side_effect=flaky_get),
            mock.patch("pipeline.cinemorgue.time.sleep"),
        ):
            result = cm._api_get({"action": "parse", "page": "Test"})
        assert result == {"parse": {"wikitext": {"*": "content"}}}
        assert call_count["n"] == 2
        assert cm._backoff == 0.0

    def test_throttle_applies_jitter_not_perfectly_periodic(self):
        """The whole point of Batch 9's fix: request timing must not be
        a perfectly fixed interval."""
        cm._last_request = __import__("time").time()
        with mock.patch("pipeline.cinemorgue.time.sleep") as mock_sleep:
            cm._throttle()
        assert mock_sleep.called
        slept = mock_sleep.call_args[0][0]
        # Base delay is 0.5s; jitter adds 0-35% on top -- essentially
        # never exactly 0.5 (a small epsilon accounts for the real,
        # tiny elapsed time between setting _last_request and the call).
        assert slept != 0.5
        assert 0.49 <= slept <= 0.5 * 1.35 + 0.01

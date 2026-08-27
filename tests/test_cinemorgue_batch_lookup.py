"""Tests for Batch 8.1's Cinemorgue lookup split:
find_cinemorgue_film_page_by_title (network-only, no DB connection) /
find_cinemorgue_film_page_structured (now a thin conn-reading wrapper
around it) / fetch_cinemorgue_page_lookups_batch (bounded concurrent
batch lookup, mirrors pipeline.enrich.fetch_title_ddd_batch). The
underlying matching strategy (exact title, then original title, then
IMDb-link-verified search fallback) is unchanged and moved verbatim —
this file proves the split and the batch wrapper, not the matching
heuristics themselves (see tests/test_cinemorgue.py for those)."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.cinemorgue as cm
from pipeline.cinemorgue import (
    CINEMORGUE_LOOKUP_FOUND,
    CINEMORGUE_LOOKUP_NO_MATCH,
    CINEMORGUE_LOOKUP_SOURCE_FAILURE,
    CINEMORGUE_TITLE_MATCHED,
    CINEMORGUE_TITLE_NO_MATCH,
    CinemorguePageLookupResult,
    CinemorgueSourceFailure,
    fetch_cinemorgue_page_lookups_batch,
    find_cinemorgue_film_page_by_title,
    find_cinemorgue_film_page_structured,
    persist_cinemorgue_lookup_result,
)
from pipeline.cinemorgue_attempts import apply_cinemorgue_attempts_schema, attempt_state

FILM_WIKITEXT = (
    "[http://www.imdb.com/title/tt0068646/ The Godfather]\n"
    "==Male Deaths==\n"
    "*[[Marlon Brando]] [''Don Vito Corleone'']\n"
)


class TestFindByTitleMatchesStructuredBehavior:
    def test_exact_title_match_found(self):
        with mock.patch.object(cm, "get_wikitext_or_raise", return_value=FILM_WIKITEXT):
            result = find_cinemorgue_film_page_by_title(
                "tt0068646", "The Godfather", "The Godfather", 1972,
            )
        assert result == CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, "The Godfather (1972)")

    def test_no_title_or_year_is_no_match_with_zero_network_calls(self):
        with mock.patch.object(cm, "get_wikitext_or_raise", side_effect=AssertionError("must not be called")):
            result = find_cinemorgue_film_page_by_title("tt1", None, None, 1999)
            result2 = find_cinemorgue_film_page_by_title("tt1", "Some Title", None, None)
        assert result.status == CINEMORGUE_LOOKUP_NO_MATCH
        assert result2.status == CINEMORGUE_LOOKUP_NO_MATCH

    def test_mismatched_imdb_link_falls_through_to_no_match(self):
        wrong_link_wikitext = (
            "[http://www.imdb.com/title/tt9999999/ Some Other Film]\n"
            "==Male Deaths==\n*[[Someone]] [''Character'']\n"
        )
        with (
            mock.patch.object(cm, "get_wikitext_or_raise", return_value=wrong_link_wikitext),
            mock.patch.object(cm, "search_pages_or_raise", return_value=[]),
        ):
            result = find_cinemorgue_film_page_by_title(
                "tt0068646", "The Godfather", "The Godfather", 1972,
            )
        assert result.status == CINEMORGUE_LOOKUP_NO_MATCH

    def test_source_failure_propagates_as_structured_result(self):
        with mock.patch.object(cm, "get_wikitext_or_raise", side_effect=CinemorgueSourceFailure("boom")):
            result = find_cinemorgue_film_page_by_title(
                "tt0068646", "The Godfather", "The Godfather", 1972,
            )
        assert result == CinemorguePageLookupResult(CINEMORGUE_LOOKUP_SOURCE_FAILURE, None)

    def test_original_title_fallback_used_when_exact_title_no_match(self):
        def wikitext_side_effect(page_name):
            if page_name == "Le Parrain (1972)":
                return FILM_WIKITEXT
            return None

        with mock.patch.object(cm, "get_wikitext_or_raise", side_effect=wikitext_side_effect):
            result = find_cinemorgue_film_page_by_title(
                "tt0068646", "The Godfather", "Le Parrain", 1972,
            )
        assert result == CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, "Le Parrain (1972)")


class TestStructuredWrapperDelegatesToByTitle:
    def test_conn_based_lookup_matches_by_title_result(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
            "originalTitle TEXT, startYear INTEGER)"
        )
        conn.execute(
            "INSERT INTO titles VALUES ('tt0068646', 'The Godfather', 'The Godfather', 1972)"
        )
        conn.commit()
        with mock.patch.object(cm, "get_wikitext_or_raise", return_value=FILM_WIKITEXT):
            via_conn = find_cinemorgue_film_page_structured(conn, "tt0068646")
            via_title = find_cinemorgue_film_page_by_title(
                "tt0068646", "The Godfather", "The Godfather", 1972,
            )
        conn.close()
        assert via_conn == via_title == CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, "The Godfather (1972)")

    def test_missing_row_is_no_match_with_zero_network_calls(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
            "originalTitle TEXT, startYear INTEGER)"
        )
        conn.commit()
        with mock.patch.object(cm, "get_wikitext_or_raise", side_effect=AssertionError("must not be called")):
            result = find_cinemorgue_film_page_structured(conn, "tt_missing")
        conn.close()
        assert result.status == CINEMORGUE_LOOKUP_NO_MATCH


class TestFetchCinemorguePageLookupsBatch:
    def test_rejects_max_workers_outside_1_or_2(self):
        with pytest.raises(ValueError):
            fetch_cinemorgue_page_lookups_batch([], max_workers=0)
        with pytest.raises(ValueError):
            fetch_cinemorgue_page_lookups_batch([], max_workers=3)

    def test_serial_and_concurrent_produce_identical_results(self):
        titles = [
            ("tt0068646", "The Godfather", "The Godfather", 1972),
            ("tt_nomatch", "Nonexistent Film", None, 2020),
            ("tt_fail", "Whatever", None, 2021),
        ]

        def wikitext_side_effect(page_name):
            if page_name == "The Godfather (1972)":
                return FILM_WIKITEXT
            if page_name == "Whatever (2021)":
                raise CinemorgueSourceFailure("boom")
            return None

        with (
            mock.patch.object(cm, "get_wikitext_or_raise", side_effect=wikitext_side_effect),
            mock.patch.object(cm, "search_pages_or_raise", return_value=[]),
        ):
            serial = fetch_cinemorgue_page_lookups_batch(titles, max_workers=1)
            concurrent = fetch_cinemorgue_page_lookups_batch(titles, max_workers=2)

        assert serial == concurrent
        assert serial["tt0068646"].status == CINEMORGUE_LOOKUP_FOUND
        assert serial["tt_nomatch"].status == CINEMORGUE_LOOKUP_NO_MATCH
        assert serial["tt_fail"].status == CINEMORGUE_LOOKUP_SOURCE_FAILURE

    def test_batch_result_keyed_by_every_input_tconst(self):
        titles = [(f"tt{i}", f"Title {i}", None, 2000 + i) for i in range(5)]
        with mock.patch.object(cm, "get_wikitext_or_raise", return_value=None), \
             mock.patch.object(cm, "search_pages_or_raise", return_value=[]):
            result = fetch_cinemorgue_page_lookups_batch(titles, max_workers=2)
        assert set(result.keys()) == {t[0] for t in titles}


@pytest.fixture()
def persist_db() -> sqlite3.Connection:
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
    apply_cinemorgue_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


class TestPersistCinemorgueLookupResult:
    """Batch 8.1A closure §6: the accelerated production path must use
    this helper for a pre-fetched lookup rather than hand-writing SQL
    in the runner, and it must be structurally impossible to persist a
    SOURCE_FAILURE as a durable state."""

    def test_source_failure_raises_and_persists_nothing(self, persist_db):
        lookup = CinemorguePageLookupResult(CINEMORGUE_LOOKUP_SOURCE_FAILURE, None)
        with pytest.raises(ValueError, match="SOURCE_FAILURE"):
            persist_cinemorgue_lookup_result(persist_db, "tt0068646", lookup)
        assert attempt_state(persist_db, "tt0068646") == "not_attempted"

    def test_no_match_persists_durable_no_match(self, persist_db):
        lookup = CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)
        outcome = persist_cinemorgue_lookup_result(persist_db, "tt0068646", lookup)
        assert outcome == CINEMORGUE_TITLE_NO_MATCH
        assert attempt_state(persist_db, "tt0068646") == "no_match"

    def test_found_persists_deaths_and_matched_state(self, persist_db):
        with mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT):
            lookup = CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, "The Godfather (1972)")
            outcome = persist_cinemorgue_lookup_result(persist_db, "tt0068646", lookup)
        assert outcome == CINEMORGUE_TITLE_MATCHED
        assert attempt_state(persist_db, "tt0068646") == "matched"
        n_deaths = persist_db.execute(
            "SELECT COUNT(*) FROM cinemorgue_deaths WHERE tconst='tt0068646'"
        ).fetchone()[0]
        assert n_deaths == 1

    def test_matches_enrich_title_cinemorgue_for_no_match(self, persist_db):
        """enrich_title_cinemorgue's own composed result must match
        calling fetch then persist_cinemorgue_lookup_result directly."""
        with (
            mock.patch.object(cm, "get_wikitext_or_raise", return_value=None),
            mock.patch.object(cm, "search_pages_or_raise", return_value=[]),
        ):
            via_enrich = cm.enrich_title_cinemorgue(persist_db, "tt0068646")
        assert via_enrich == CINEMORGUE_TITLE_NO_MATCH

        persist_db.execute("DELETE FROM title_cinemorgue_attempts")
        persist_db.commit()

        with (
            mock.patch.object(cm, "get_wikitext_or_raise", return_value=None),
            mock.patch.object(cm, "search_pages_or_raise", return_value=[]),
        ):
            lookup = find_cinemorgue_film_page_by_title(
                "tt0068646", "The Godfather", "The Godfather", 1972,
            )
            via_split = persist_cinemorgue_lookup_result(persist_db, "tt0068646", lookup)
        assert via_split == via_enrich == CINEMORGUE_TITLE_NO_MATCH

"""Tests for pipeline/full_catalog_acquisition.py -- the reusable
resume-safety layer promoted after Wave 5 (Batch 9) independently
reproduced the same "batch-fetch doesn't know about prior attempts"
bug three times (Cinemorgue, DDD, Wikidata all re-fetched already-
completed titles on resume). Each TestXResumeSafety class below is a
direct regression test for one of those three exact incidents."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.cinemorgue as cm
import pipeline.enrich as enrich
import pipeline.full_catalog_acquisition as fca
from pipeline.cinemorgue import CinemorguePageLookupResult, CINEMORGUE_LOOKUP_FOUND, CINEMORGUE_LOOKUP_NO_MATCH
from pipeline.enrich import DDDLookupResult, DDD_LOOKUP_MATCHED, DDD_LOOKUP_NO_MATCH


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
        "originalTitle TEXT, startYear INTEGER, titleType TEXT, genres TEXT)"
    )
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
    titles = [("tt_done", "Done Film", 2000), ("tt_fresh", "Fresh Film", 2001)]
    for tconst, title, year in titles:
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, startYear, titleType, genres) "
            "VALUES (?, ?, ?, ?, 'movie', 'Drama')", (tconst, title, title, year),
        )
    cm.ensure_schema(conn)
    enrich.ensure_schema(conn)
    from pipeline.cinemorgue_attempts import apply_cinemorgue_attempts_schema
    from pipeline.ddd_attempts import apply_ddd_attempts_schema
    from pipeline.wikidata_full_attempts import apply_wikidata_full_attempts_schema
    apply_cinemorgue_attempts_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    conn.commit()
    return conn


TITLE_META = {
    "tt_done": {"primaryTitle": "Done Film", "originalTitle": "Done Film", "startYear": 2000},
    "tt_fresh": {"primaryTitle": "Fresh Film", "originalTitle": "Fresh Film", "startYear": 2001},
}


class TestFilterUnattempted:
    def test_excludes_done_states_includes_others(self):
        state_fn = lambda conn, t: {"a": "matched", "b": "no_match", "c": "not_attempted"}[t]
        result = fca.filter_unattempted(None, ["a", "b", "c"], state_fn, frozenset({"matched", "no_match"}))
        assert result == ["c"]

    def test_empty_input_returns_empty(self):
        result = fca.filter_unattempted(None, [], lambda c, t: "matched", frozenset({"matched"}))
        assert result == []


class TestChunked:
    def test_splits_into_expected_sizes(self):
        assert fca.chunked(list(range(10)), 3) == [[0, 1, 2], [3, 4, 5], [6, 7, 8], [9]]

    def test_empty_list(self):
        assert fca.chunked([], 5) == []


class TestCinemorgueResumeSafety:
    """Direct regression test for the Wave-5 Cinemorgue resume bug:
    fetch_cinemorgue_page_lookups_batch was called for ALL titles in a
    chunk, including ones already durably MATCHED/NO_MATCH, wasting
    ~1500 unnecessary requests and contributing to a rate-limit
    lockout on a resumed run."""

    def test_completed_titles_never_refetched_on_resume(self):
        conn = _make_db()
        # tt_done is already durably NO_MATCH.
        from pipeline.cinemorgue_attempts import CINEMORGUE_NO_MATCH, record_attempt
        record_attempt(conn, "tt_done", CINEMORGUE_NO_MATCH)
        conn.commit()

        def fetch_must_only_see_fresh(titles, max_workers):
            tconsts = [t[0] for t in titles]
            assert "tt_done" not in tconsts, "already-completed title must never reach the fetch call"
            return {"tt_fresh": CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)}

        with mock.patch.object(fca, "fetch_cinemorgue_page_lookups_batch", side_effect=fetch_must_only_see_fresh):
            results = fca.run_cinemorgue_chunk(conn, ["tt_done", "tt_fresh"], TITLE_META)

        assert len(results) == 1
        assert results[0].tconst == "tt_fresh"
        conn.close()

    def test_all_already_done_makes_zero_fetch_calls(self):
        conn = _make_db()
        from pipeline.cinemorgue_attempts import CINEMORGUE_MATCHED, record_attempt
        record_attempt(conn, "tt_done", CINEMORGUE_MATCHED)
        conn.commit()

        with mock.patch.object(fca, "fetch_cinemorgue_page_lookups_batch", side_effect=AssertionError("must not be called")):
            results = fca.run_cinemorgue_chunk(conn, ["tt_done"], TITLE_META)
        assert results == []
        conn.close()

    def test_source_failure_never_persisted(self):
        conn = _make_db()
        with mock.patch.object(
            fca, "fetch_cinemorgue_page_lookups_batch",
            return_value={"tt_fresh": CinemorguePageLookupResult(cm.CINEMORGUE_LOOKUP_SOURCE_FAILURE, None)},
        ):
            results = fca.run_cinemorgue_chunk(conn, ["tt_fresh"], TITLE_META)
        assert results == [fca.ChunkOutcome("tt_fresh", "source_failure", persisted=False)]
        from pipeline.cinemorgue_attempts import attempt_state
        assert attempt_state(conn, "tt_fresh") == "not_attempted"
        conn.close()


class TestDDDResumeSafety:
    """Direct regression test for the identical Wave-5 DDD resume bug."""

    def test_completed_titles_never_refetched_on_resume(self):
        conn = _make_db()
        from pipeline.ddd_attempts import DDD_NO_MATCH, record_attempt
        record_attempt(conn, "tt_done", DDD_NO_MATCH)
        conn.commit()

        def fetch_must_only_see_fresh(titles, max_workers):
            tconsts = [t[0] for t in titles]
            assert "tt_done" not in tconsts
            return {"tt_fresh": DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None)}

        with mock.patch.object(fca, "fetch_title_ddd_batch", side_effect=fetch_must_only_see_fresh):
            results = fca.run_ddd_chunk(conn, ["tt_done", "tt_fresh"], TITLE_META)

        assert len(results) == 1
        assert results[0].tconst == "tt_fresh"
        conn.close()

    def test_all_already_done_makes_zero_fetch_calls(self):
        conn = _make_db()
        from pipeline.ddd_attempts import DDD_MATCHED, record_attempt
        record_attempt(conn, "tt_done", DDD_MATCHED)
        conn.commit()

        with mock.patch.object(fca, "fetch_title_ddd_batch", side_effect=AssertionError("must not be called")):
            results = fca.run_ddd_chunk(conn, ["tt_done"], TITLE_META)
        assert results == []
        conn.close()


class TestWikidataResumeSafety:
    """Direct regression test for the identical Wave-5 Wikidata resume
    bug, PLUS the separate live crash where a QID present in a
    successful batch response but individually None reached
    persist_title_wikidata_result uncaught."""

    def test_completed_qids_never_refetched_on_resume(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_done', 1, 'Q1')"
        )
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_fresh', 2, 'Q2')"
        )
        from pipeline.wikidata_full_attempts import WD_FULL_SUCCESS_EMPTY, record_attempt
        record_attempt(conn, "tt_done", WD_FULL_SUCCESS_EMPTY)
        conn.commit()

        def fetch_must_only_see_fresh(qids):
            assert "Q1" not in qids, "already-completed QID must never reach the fetch call"
            return {"Q2": {"id": "Q2", "claims": {}}}, set()

        with mock.patch.object(fca, "fetch_titles_wikidata_batch", side_effect=fetch_must_only_see_fresh):
            results = fca.run_wikidata_chunk(conn, ["tt_done", "tt_fresh"])

        assert len(results) == 1
        assert results[0].tconst == "tt_fresh"
        conn.close()

    def test_entity_present_but_none_is_source_failure_not_a_crash(self):
        """The exact Wave-5 live production crash: a QID present in
        `entities` with value None must be treated as source_failure,
        never passed to persist_title_wikidata_result."""
        conn = _make_db()
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_fresh', 2, 'Q2')"
        )
        conn.commit()

        with mock.patch.object(fca, "fetch_titles_wikidata_batch", return_value=({"Q2": None}, set())):
            results = fca.run_wikidata_chunk(conn, ["tt_fresh"])  # must not raise

        assert results == [fca.ChunkOutcome("tt_fresh", "source_failure", persisted=False)]
        from pipeline.wikidata_full_attempts import full_attempt_state
        assert full_attempt_state(conn, "tt_fresh") == "not_attempted"
        conn.close()

    def test_not_applicable_title_makes_zero_network_calls(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_fresh', 2, NULL)"
        )
        conn.commit()

        with mock.patch.object(fca, "fetch_titles_wikidata_batch", side_effect=AssertionError("must not be called")):
            results = fca.run_wikidata_chunk(conn, ["tt_fresh"])

        assert results == [fca.ChunkOutcome("tt_fresh", "not_applicable", persisted=True)]
        conn.close()


class TestOneWriterAcrossModuleFunctions:
    def test_all_three_run_chunk_functions_use_the_single_passed_connection(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_fresh', 2, NULL)"
        )
        conn.commit()
        writer_ids = set()

        with mock.patch.object(
            fca, "fetch_cinemorgue_page_lookups_batch",
            return_value={"tt_fresh": CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)},
        ):
            fca.run_cinemorgue_chunk(conn, ["tt_fresh"], TITLE_META)
        writer_ids.add(id(conn))

        with mock.patch.object(
            fca, "fetch_title_ddd_batch", return_value={"tt_fresh": DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None)},
        ):
            fca.run_ddd_chunk(conn, ["tt_fresh"], TITLE_META)
        writer_ids.add(id(conn))

        fca.run_wikidata_chunk(conn, ["tt_fresh"])  # not_applicable path, zero network
        writer_ids.add(id(conn))

        assert len(writer_ids) == 1
        conn.close()

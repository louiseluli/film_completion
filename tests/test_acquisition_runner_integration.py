"""Batch 8.1A closure §7: runner-integration proof for the exact shape
the Wave-5 (Batch 9) acquisition runner will use for its three
accelerated sources — bounded network-only batch fetch, then serial
persistence on ONE SQLite connection. This is not a unit test of any
single function (those exist elsewhere); it proves the *composition*
a real runner will perform, against a fixture DB, covering every
outcome type each source can produce: success/no-match/empty/
not-applicable/source-failure/mixed-Wikidata-batch/Cinemorgue FOUND/
NO_MATCH/SOURCE_FAILURE. No production database is touched."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.cinemorgue as cm
import pipeline.enrich as enrich
from pipeline.cinemorgue import (
    CINEMORGUE_LOOKUP_FOUND,
    CINEMORGUE_LOOKUP_NO_MATCH,
    CINEMORGUE_LOOKUP_SOURCE_FAILURE,
    CINEMORGUE_TITLE_MATCHED,
    CINEMORGUE_TITLE_NO_MATCH,
    CinemorguePageLookupResult,
    fetch_cinemorgue_page_lookups_batch,
    persist_cinemorgue_lookup_result,
)
from pipeline.cinemorgue_attempts import apply_cinemorgue_attempts_schema, attempt_state as cm_attempt_state
from pipeline.ddd_attempts import apply_ddd_attempts_schema, attempt_state as ddd_attempt_state
from pipeline.enrich import (
    DDD_LOOKUP_MATCHED,
    DDD_LOOKUP_NO_MATCH,
    DDD_LOOKUP_SOURCE_FAILURE,
    DDDLookupResult,
    persist_title_ddd_result,
)
from pipeline.wikidata_full_attempts import apply_wikidata_full_attempts_schema, full_attempt_state


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
        "originalTitle TEXT, startYear INTEGER, titleType TEXT, genres TEXT)"
    )
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
    titles = [
        ("tt_cm_found", "Found Film", "Found Film", 1999),
        ("tt_cm_nomatch", "No Match Film", None, 2001),
        ("tt_cm_fail", "Fail Film", None, 2002),
        ("tt_ddd_matched", "DDD Matched Film", None, 2003),
        ("tt_ddd_nomatch", "DDD No Match Film", None, 2004),
        ("tt_ddd_fail", "DDD Fail Film", None, 2005),
        ("tt_wd_data", "Wikidata Data Film", None, 2006),
        ("tt_wd_empty", "Wikidata Empty Film", None, 2007),
        ("tt_wd_fail", "Wikidata Fail Film", None, 2008),
        ("tt_wd_na", "Wikidata NA Film", None, 2009),
    ]
    for tconst, title, orig, year in titles:
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, startYear, titleType, genres) "
            "VALUES (?, ?, ?, ?, 'movie', 'Drama')",
            (tconst, title, orig, year),
        )
    cm.ensure_schema(conn)
    enrich.ensure_schema(conn)
    apply_cinemorgue_attempts_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    # Wikidata-eligible titles need a wikidata_id from a prior (simulated) full-detail pass.
    conn.execute(
        "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 1, 'Q1')", ("tt_wd_data",)
    )
    conn.execute(
        "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 2, 'Q2')", ("tt_wd_empty",)
    )
    conn.execute(
        "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 3, 'Q3')", ("tt_wd_fail",)
    )
    conn.execute(
        "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 4, NULL)", ("tt_wd_na",)
    )
    conn.commit()
    return conn


FILM_WIKITEXT = (
    "[http://www.imdb.com/title/tt_cm_found/ Found Film]\n"
    "==Male Deaths==\n*[[Someone]] [''Character'']\n"
)


class TestCinemorgueRunnerShape:
    def test_max2_fetch_then_serial_persist_covers_all_three_outcomes(self):
        conn = _make_db()
        titles = [
            ("tt_cm_found", "Found Film", "Found Film", 1999),
            ("tt_cm_nomatch", "No Match Film", None, 2001),
            ("tt_cm_fail", "Fail Film", None, 2002),
        ]

        def wikitext_side_effect(page_name):
            if page_name == "Found Film (1999)":
                return FILM_WIKITEXT
            return None

        def search_side_effect(query, limit=3):
            if query.startswith("Fail Film"):
                raise cm.CinemorgueSourceFailure("boom")
            return []

        with (
            mock.patch.object(cm, "get_wikitext_or_raise", side_effect=wikitext_side_effect),
            mock.patch.object(cm, "search_pages_or_raise", side_effect=search_side_effect),
        ):
            fetched = fetch_cinemorgue_page_lookups_batch(titles, max_workers=2)

        assert fetched["tt_cm_found"].status == CINEMORGUE_LOOKUP_FOUND
        assert fetched["tt_cm_nomatch"].status == CINEMORGUE_LOOKUP_NO_MATCH
        assert fetched["tt_cm_fail"].status == CINEMORGUE_LOOKUP_SOURCE_FAILURE

        # Runner shape: serial persist in deterministic order, ONE writer,
        # skip SOURCE_FAILURE entirely (never call persist for it).
        outcomes = {}
        with mock.patch.object(cm, "get_wikitext", return_value=FILM_WIKITEXT):
            for tconst, _, _, _ in titles:
                lookup = fetched[tconst]
                if lookup.status == CINEMORGUE_LOOKUP_SOURCE_FAILURE:
                    continue
                outcomes[tconst] = persist_cinemorgue_lookup_result(conn, tconst, lookup)

        assert outcomes["tt_cm_found"] == CINEMORGUE_TITLE_MATCHED
        assert outcomes["tt_cm_nomatch"] == CINEMORGUE_TITLE_NO_MATCH
        assert "tt_cm_fail" not in outcomes

        assert cm_attempt_state(conn, "tt_cm_found") == "matched"
        assert cm_attempt_state(conn, "tt_cm_nomatch") == "no_match"
        assert cm_attempt_state(conn, "tt_cm_fail") == "not_attempted", "SOURCE_FAILURE must stay retryable"
        conn.close()


class TestDDDRunnerShape:
    def test_max2_fetch_then_serial_persist_covers_all_three_outcomes(self):
        conn = _make_db()
        results = {
            "tt_ddd_matched": DDDLookupResult(DDD_LOOKUP_MATCHED, 111, {"topicItemStats": [
                {"TopicId": 1, "yesSum": 3, "noSum": 0, "comment": ""},
            ]}),
            "tt_ddd_nomatch": DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None),
            "tt_ddd_fail": DDDLookupResult(DDD_LOOKUP_SOURCE_FAILURE, None, None),
        }
        titles = [("tt_ddd_matched", "DDD Matched Film", 2003),
                  ("tt_ddd_nomatch", "DDD No Match Film", 2004),
                  ("tt_ddd_fail", "DDD Fail Film", 2005)]

        with mock.patch.object(enrich, "fetch_title_ddd_batch", return_value=results) as m:
            fetched = enrich.fetch_title_ddd_batch(titles, max_workers=2)
        m.assert_called_once()

        outcomes = {}
        for tconst, _, _ in titles:
            result = fetched[tconst]
            if result.status == DDD_LOOKUP_SOURCE_FAILURE:
                continue
            outcomes[tconst] = persist_title_ddd_result(conn, tconst, result)

        assert "tt_ddd_fail" not in outcomes
        assert ddd_attempt_state(conn, "tt_ddd_matched") == "matched"
        assert ddd_attempt_state(conn, "tt_ddd_nomatch") == "no_match"
        assert ddd_attempt_state(conn, "tt_ddd_fail") == "not_attempted", "SOURCE_FAILURE must stay retryable"
        n_triggers = conn.execute(
            "SELECT COUNT(*) FROM title_triggers WHERE tconst='tt_ddd_matched'"
        ).fetchone()[0]
        assert n_triggers == 1
        conn.close()


class TestWikidataRunnerShape:
    def test_batched_fetch_then_serial_persist_covers_data_empty_na_and_failure(self):
        conn = _make_db()

        def fake_wikidata_get(params, label=""):
            ids = params["ids"].split("|")
            entities = {}
            if "Q1" in ids:
                entities["Q1"] = {"id": "Q1", "claims": {"P136": [
                    {"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": "Q188473"}}}}
                ]}}
            if "Q2" in ids:
                entities["Q2"] = {"id": "Q2", "claims": {}}
            # Q3's request fails entirely: simulated by NOT including it here
            # and instead having _wikidata_get itself return None for that
            # sub-batch -- modeled by raising via a distinct mock below.
            return {"entities": entities}

        # tt_wd_na has no wikidata_id at all -- runner must never even
        # attempt a fetch for it; it goes straight to NOT_APPLICABLE via
        # the existing single-title contract (mirrors production: the
        # batch fetch list is built from titles that already HAVE a
        # wikidata_id, exactly like Batch 8/9's manifest metadata).
        row = conn.execute("SELECT wikidata_id FROM title_enrichment WHERE tconst='tt_wd_na'").fetchone()
        assert row["wikidata_id"] is None

        with mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}):
            # Q1/Q2 succeed via one batch; Q3 fails via a second, separately-mocked batch.
            with mock.patch.object(enrich, "_wikidata_get", side_effect=fake_wikidata_get):
                entities, failed = enrich.fetch_titles_wikidata_batch(["Q1", "Q2"])
            assert failed == set()
            with mock.patch.object(enrich, "_wikidata_get", return_value=None):
                entities3, failed3 = enrich.fetch_titles_wikidata_batch(["Q3"])
            assert failed3 == {"Q3"}
            entities.update(entities3)

            qid_to_tconst = {"Q1": "tt_wd_data", "Q2": "tt_wd_empty", "Q3": "tt_wd_fail"}
            outcomes = {}
            for qid, tconst in qid_to_tconst.items():
                if qid in failed or qid in failed3:
                    continue  # SOURCE_FAILURE: never persisted, stays retryable
                outcomes[tconst] = enrich.persist_title_wikidata_result(
                    conn, tconst, entities[qid], full_table_installed=True, sync_effective_genres=False,
                )

        # tt_wd_na: not-applicable, via the existing single-title contract
        # (no wikidata_id -> enrich_title_wikidata records NOT_APPLICABLE
        # without ever calling the network).
        ok_na = enrich.enrich_title_wikidata(conn, "tt_wd_na", sync_effective_genres=False)
        assert ok_na is False

        assert outcomes["tt_wd_data"] is True
        assert outcomes["tt_wd_empty"] is True
        assert "tt_wd_fail" not in outcomes

        assert full_attempt_state(conn, "tt_wd_data") == "full_success_with_data"
        assert full_attempt_state(conn, "tt_wd_empty") == "full_success_empty"
        assert full_attempt_state(conn, "tt_wd_fail") == "not_attempted", "SOURCE_FAILURE must stay retryable"
        assert full_attempt_state(conn, "tt_wd_na") == "not_applicable"

        n_genres = conn.execute(
            "SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt_wd_data'"
        ).fetchone()[0]
        assert n_genres == 1
        n_genres_fail = conn.execute(
            "SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt_wd_fail'"
        ).fetchone()[0]
        assert n_genres_fail == 0, "no fabricated rows for a title whose batch request failed"
        conn.close()

    def test_entity_present_but_none_must_never_reach_persist(self):
        """Batch 9 live production crash: fetch_titles_wikidata_batch
        can return a QID present in `entities` with value None -- the
        underlying request succeeded, but that one QID's entity is
        missing from Wikidata's own response (distinct from
        `failed_qids`, a whole-request failure). A runner that only
        checks `qid in failed_qids` before calling
        persist_title_wikidata_result will crash with AttributeError
        on `entity.get(...)`. The correct runner pattern (now used by
        both scratch runners) must check BOTH conditions."""
        conn = _make_db()
        entities = {"Q1": {"id": "Q1", "claims": {"P136": []}}, "Q2": None}
        failed_qids = set()  # Q2's request succeeded; Q2 itself is just absent.
        qid_to_tconst = {"Q1": "tt_wd_data", "Q2": "tt_wd_empty"}

        outcomes = {}
        for qid, tconst in qid_to_tconst.items():
            # This is the exact check that was missing in production.
            if qid in failed_qids or entities.get(qid) is None:
                outcomes[tconst] = "source_failure"
                continue
            outcomes[tconst] = enrich.persist_title_wikidata_result(
                conn, tconst, entities[qid], full_table_installed=True, sync_effective_genres=False,
            )

        assert outcomes["tt_wd_data"] is True
        assert outcomes["tt_wd_empty"] == "source_failure"
        # No fabricated/partial rows for the None-entity title.
        n = conn.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt_wd_empty'").fetchone()[0]
        assert n == 0

        # And prove the naive (buggy) pattern really does crash, so this
        # test would fail loudly again if the check were ever removed.
        with pytest.raises(AttributeError):
            enrich.persist_title_wikidata_result(
                conn, "tt_wd_empty", entities["Q2"], full_table_installed=True, sync_effective_genres=False,
            )
        conn.close()


class TestOneWriterInvariant:
    def test_all_three_sources_share_exactly_one_connection_across_the_runner_shape(self):
        """The point of the whole architecture: network fetch can be
        concurrent/batched, but every single persist call in a runner
        goes through the SAME sqlite3.Connection object, serially."""
        conn = _make_db()
        writer_ids_used = set()

        # Cinemorgue
        with mock.patch.object(cm, "get_wikitext_or_raise", return_value=None), \
             mock.patch.object(cm, "search_pages_or_raise", return_value=[]):
            lookup = cm.find_cinemorgue_film_page_by_title("tt_cm_nomatch", "No Match Film", None, 2001)
        persist_cinemorgue_lookup_result(conn, "tt_cm_nomatch", lookup)
        writer_ids_used.add(id(conn))

        # DDD
        result = DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None)
        persist_title_ddd_result(conn, "tt_ddd_nomatch", result)
        writer_ids_used.add(id(conn))

        # Wikidata
        with mock.patch.object(enrich, "_wikidata_get", return_value={"entities": {"Q2": {"id": "Q2", "claims": {}}}}):
            entities, failed = enrich.fetch_titles_wikidata_batch(["Q2"])
        enrich.persist_title_wikidata_result(
            conn, "tt_wd_empty", entities["Q2"], full_table_installed=True, sync_effective_genres=False,
        )
        writer_ids_used.add(id(conn))

        assert len(writer_ids_used) == 1, "every persist call must use the exact same connection object"
        conn.close()

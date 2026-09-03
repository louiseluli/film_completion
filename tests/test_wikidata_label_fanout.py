"""Tests for Batch 10.1's Wikidata label-fanout fix: prefetched_labels
on persist_title_wikidata_result and the collect_wikidata_label_qids
helper that lets a bulk caller resolve every QID in a chunk ONCE
instead of up to 4 per-title HTTP calls each (measured at 604 label
requests for 500 titles -- 98.4% of all Wikidata HTTP traffic, zero
cross-title caching -- see scratchpad/full_catalog_enrichment/
batch_10_1/wikidata_fanout_audit/fanout_findings.json)."""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.enrich import collect_wikidata_label_qids, persist_title_wikidata_result
import pipeline.full_catalog_acquisition as fca
from pipeline.wikidata_full_attempts import apply_wikidata_full_attempts_schema


def _wd_qid_claim(value_qid: str, qualifiers: dict[str, str] | None = None) -> dict:
    claim = {"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": value_qid}}}}
    if qualifiers:
        claim["qualifiers"] = {
            prop: [{"datavalue": {"type": "wikibase-entityid", "value": {"id": qid}}}]
            for prop, qid in qualifiers.items()
        }
    return claim


def _full_entity() -> dict:
    """One entity exercising every label-bearing claim type."""
    return {
        "claims": {
            "P136": [_wd_qid_claim("Q188473")],  # genre
            "P166": [_wd_qid_claim("Q103360", {"P805": "Q616462", "P585": "+2000-01-01T00:00:00Z"})],  # award
            "P1411": [_wd_qid_claim("Q103618")],  # nomination, no ceremony
            "P444": [{"mainsnak": {"datavalue": {"value": "80%"}},
                      "qualifiers": {"P447": [{"datavalue": {"type": "wikibase-entityid", "value": {"id": "Q105584"}}}]}}],
            "P5021": [_wd_qid_claim("Q4165246", {"P9259": "Q105773168", "P1013": "Q93591279"})],  # assessment
            "P921": [_wd_qid_claim("Q25173")],  # theme
            "P180": [_wd_qid_claim("Q1130615")],  # theme
        }
    }


ALL_QIDS = {"Q188473", "Q103360", "Q616462", "Q103618", "Q4165246", "Q105773168", "Q93591279", "Q25173", "Q1130615"}
FAKE_LABELS = {q: f"label-{q}" for q in ALL_QIDS}


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);
        CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
    """)
    conn.execute("INSERT INTO titles (tconst, genres) VALUES ('tt0000001', 'Drama')")
    conn.commit()
    enrich.ensure_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


def _dump_state(conn, tconst):
    return {
        "genres": [dict(r) for r in conn.execute(
            "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst=? ORDER BY genre_qid", (tconst,)
        ).fetchall()],
        "awards": [dict(r) for r in conn.execute(
            "SELECT award_qid, award_label, ceremony_qid, ceremony_label, result FROM title_awards "
            "WHERE tconst=? ORDER BY award_qid", (tconst,)
        ).fetchall()],
        "assessments": [dict(r) for r in conn.execute(
            "SELECT test_qid, test_label, result_qid, result_label, criterion_qid, criterion_label "
            "FROM title_wikidata_assessments WHERE tconst=? ORDER BY test_qid", (tconst,)
        ).fetchall()],
        "themes": [dict(r) for r in conn.execute(
            "SELECT theme_qid, theme_label, source FROM title_wikidata_themes WHERE tconst=? ORDER BY theme_qid", (tconst,)
        ).fetchall()],
        "review_scores": [dict(r) for r in conn.execute(
            "SELECT source_qid, source_name, score FROM title_review_scores WHERE tconst=? ORDER BY source_qid", (tconst,)
        ).fetchall()],
    }


class TestCollectWikidataLabelQids:
    def test_collects_every_claim_type(self):
        qids = collect_wikidata_label_qids(_full_entity())
        assert qids == ALL_QIDS

    def test_empty_entity_yields_empty_set(self):
        assert collect_wikidata_label_qids({"claims": {}}) == set()

    def test_p444_review_score_qids_not_collected(self):
        """Review scores are stored by raw QID (source_qid), never
        label-resolved -- P444/P447 must not appear in the collected set."""
        entity = {"claims": {"P444": [
            {"mainsnak": {"datavalue": {"value": "80%"}},
             "qualifiers": {"P447": [{"datavalue": {"type": "wikibase-entityid", "value": {"id": "Q105584"}}}]}}
        ]}}
        assert collect_wikidata_label_qids(entity) == set()


class TestPrefetchedLabelsEquivalence:
    """The core correctness proof: identical persisted state whether
    labels come from a live per-title fetch or a prefetched dict."""

    def test_identical_persisted_state_live_vs_prefetched(self, db):
        entity = _full_entity()

        with mock.patch.object(enrich, "wikidata_get_labels", return_value=FAKE_LABELS):
            persist_title_wikidata_result(db, "tt0000001", entity, full_table_installed=True, sync_effective_genres=False)
        db.commit()
        live_state = _dump_state(db, "tt0000001")

        with mock.patch.object(enrich, "wikidata_get_labels", side_effect=AssertionError("must not be called")):
            persist_title_wikidata_result(
                db, "tt0000002", entity, full_table_installed=True, sync_effective_genres=False,
                prefetched_labels=FAKE_LABELS,
            )
        db.commit()
        prefetched_state = _dump_state(db, "tt0000002")

        assert live_state == prefetched_state
        assert live_state["genres"]  # sanity: real data was actually written

    def test_zero_network_calls_with_prefetched_labels(self, db):
        entity = _full_entity()
        with mock.patch.object(enrich, "wikidata_get_labels", side_effect=AssertionError("must not fetch")):
            persist_title_wikidata_result(
                db, "tt0000001", entity, full_table_installed=True, sync_effective_genres=False,
                prefetched_labels=FAKE_LABELS,
            )  # must not raise

    def test_manual_caller_default_none_still_fetches_live(self, db):
        """prefetched_labels=None (the default) must preserve the exact
        original behavior for enrich_title_wikidata's existing callers."""
        entity = _full_entity()
        with mock.patch.object(enrich, "wikidata_get_labels", return_value=FAKE_LABELS) as m:
            persist_title_wikidata_result(db, "tt0000001", entity, full_table_installed=True, sync_effective_genres=False)
        assert m.called

    def test_genre_missing_from_prefetched_falls_back_to_qid(self, db):
        """Unresolved QID -> falls back to using the QID itself as the
        label, identical to wikidata_get_labels's own .get(qid, qid)
        fallback pattern used at every genre/assessment/theme call site."""
        entity = {"claims": {"P136": [_wd_qid_claim("Q999999")]}}
        persist_title_wikidata_result(
            db, "tt0000001", entity, full_table_installed=True, sync_effective_genres=False,
            prefetched_labels={},  # QID not present
        )
        db.commit()
        row = db.execute("SELECT genre_label FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()
        assert row["genre_label"] == "Q999999"

    def test_award_missing_from_prefetched_stays_empty_label(self, db):
        """Awards' original semantics: an unresolved QID is simply
        excluded from the labels dict, leaving award_label at its
        initial empty string -- NOT a QID fallback (differs from
        genres/assessments/themes) -- must be preserved exactly."""
        entity = {"claims": {"P166": [_wd_qid_claim("Q999999")]}}
        persist_title_wikidata_result(
            db, "tt0000001", entity, full_table_installed=True, sync_effective_genres=False,
            prefetched_labels={},  # QID not present
        )
        db.commit()
        row = db.execute("SELECT award_label FROM title_awards WHERE tconst='tt0000001'").fetchone()
        assert row["award_label"] == ""

    def test_p444_review_score_unaffected_by_prefetched_labels(self, db):
        """Review scores never call wikidata_get_labels at all --
        identical with or without prefetched_labels."""
        entity = {"claims": {"P444": [
            {"mainsnak": {"datavalue": {"value": "80%"}},
             "qualifiers": {"P447": [{"datavalue": {"type": "wikibase-entityid", "value": {"id": "Q105584"}}}]}}
        ]}}
        persist_title_wikidata_result(
            db, "tt0000001", entity, full_table_installed=True, sync_effective_genres=False,
            prefetched_labels={},
        )
        db.commit()
        row = db.execute("SELECT source_qid, score FROM title_review_scores WHERE tconst='tt0000001'").fetchone()
        assert row["source_qid"] == "Q105584"
        assert row["score"] == "80%"


class TestRunWikidataChunkDeduplication:
    """End-to-end: run_wikidata_chunk resolves each shared label QID
    exactly once for the whole chunk, not once per title."""

    def _seed(self, conn, tconst, qid):
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 1, ?)", (tconst, qid),
        )

    def test_shared_genre_qid_resolved_once_across_chunk(self, db):
        for i, (tconst, qid) in enumerate([("tt0000001", "Q1"), ("tt0000002", "Q2"), ("tt0000003", "Q3")]):
            self._seed(db, tconst, qid)
        db.commit()

        shared_genre_entity = lambda: {"claims": {"P136": [_wd_qid_claim("Q188473")]}}  # same genre QID every title
        entities = {"Q1": shared_genre_entity(), "Q2": shared_genre_entity(), "Q3": shared_genre_entity()}

        label_calls = []
        def fake_labels(qids):
            label_calls.append(list(qids))
            return {q: f"label-{q}" for q in qids}

        with (
            mock.patch.object(fca, "fetch_titles_wikidata_batch", return_value=(entities, set())),
            mock.patch.object(fca, "wikidata_get_labels", side_effect=fake_labels),
        ):
            results = fca.run_wikidata_chunk(db, ["tt0000001", "tt0000002", "tt0000003"])

        assert len(label_calls) == 1  # ONE deduplicated call for the whole chunk
        assert label_calls[0] == ["Q188473"]  # not ["Q188473", "Q188473", "Q188473"]
        assert len(results) == 3
        for r in results:
            assert r.outcome == "full_success_with_data"

    def test_no_applicable_entities_makes_zero_label_calls(self, db):
        self._seed(db, "tt0000001", "Q1")
        db.commit()
        entities = {"Q1": {"claims": {}}}  # entity with no label-bearing claims at all

        with (
            mock.patch.object(fca, "fetch_titles_wikidata_batch", return_value=(entities, set())),
            mock.patch.object(fca, "wikidata_get_labels", side_effect=AssertionError("must not be called")),
        ):
            results = fca.run_wikidata_chunk(db, ["tt0000001"])
        assert len(results) == 1
        assert results[0].outcome == "full_success_empty"


class TestSourceFailureSemanticsUnaffected:
    """The label-fanout fix must not change any existing SOURCE_FAILURE
    or missing-entity contract."""

    def test_whole_batch_failure_stays_retryable(self, db):
        self._seed = lambda conn, tconst, qid: conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 1, ?)", (tconst, qid),
        )
        self._seed(db, "tt0000001", "Q1")
        db.commit()

        with mock.patch.object(fca, "fetch_titles_wikidata_batch", return_value=({}, {"Q1"})):
            results = fca.run_wikidata_chunk(db, ["tt0000001"])
        assert len(results) == 1
        assert results[0].outcome == "source_failure"
        assert results[0].persisted is False

    def test_individually_none_entity_is_source_failure(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt0000001', 1, 'Q1')")
        db.commit()
        with mock.patch.object(fca, "fetch_titles_wikidata_batch", return_value=({"Q1": None}, set())):
            results = fca.run_wikidata_chunk(db, ["tt0000001"])  # must not raise
        assert results == [fca.ChunkOutcome("tt0000001", "source_failure", persisted=False)]

    def test_partial_batch_preserves_successful_siblings(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt0000001', 1, 'Q1')")
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt0000002', 2, 'Q2')")
        db.commit()
        entities = {"Q1": {"claims": {"P136": [_wd_qid_claim("Q188473")]}}}  # Q2 missing entirely -> failed_qids
        with (
            mock.patch.object(fca, "fetch_titles_wikidata_batch", return_value=(entities, {"Q2"})),
            mock.patch.object(fca, "wikidata_get_labels", return_value={"Q188473": "action"}),
        ):
            results = fca.run_wikidata_chunk(db, ["tt0000001", "tt0000002"])
        outcomes = {r.tconst: r.outcome for r in results}
        assert outcomes["tt0000001"] == "full_success_with_data"
        assert outcomes["tt0000002"] == "source_failure"

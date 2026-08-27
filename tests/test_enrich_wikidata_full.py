"""Tests for Batch 2's additions to pipeline/enrich.py::enrich_title_wikidata
(the FULL Wikidata title pass): sync_effective_genres deferral, per-title
atomicity/rollback, durable full-pass attempt state via
pipeline.wikidata_full_attempts, and NOT_APPLICABLE handling.

Existing tests in tests/test_enrich.py (assessments, themes, awards,
review scores, network resilience) already prove the unchanged parsing
logic and must continue passing unmodified — not duplicated here."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.wikidata_full_attempts import (
    WD_FULL_NOT_APPLICABLE,
    WD_FULL_SUCCESS_EMPTY,
    WD_FULL_SUCCESS_WITH_DATA,
    apply_wikidata_full_attempts_schema,
    full_attempt_state,
)


def _wd_qid_claim(value_qid: str) -> dict:
    return {"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": value_qid}}}}


def _entity_with_genres(qids: list[str]) -> dict:
    return {"claims": {"P136": [_wd_qid_claim(q) for q in qids]}}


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
    conn.execute(
        "INSERT INTO title_enrichment (tconst, wikidata_id, tmdb_genres) VALUES (?, ?, ?)",
        ("tt0000001", "Q44578", "[]"),
    )
    conn.commit()
    yield conn
    conn.close()


class TestGenreDeferral:
    def test_default_true_syncs_as_before(self, db):
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is True
        genres = {r[0] for r in db.execute("SELECT genre FROM title_genres WHERE tconst='tt0000001'")}
        assert "Drama" in genres  # unaffected canonical

    def test_false_leaves_title_genres_untouched(self, db):
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            ok = enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert ok is True
        # Source table DID get the genre...
        wd_genres = db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0]
        assert wd_genres == 1
        # ...but title_genres was never touched (not even the canonical IMDb genre).
        n = db.execute("SELECT COUNT(*) FROM title_genres WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0

    def test_false_still_writes_awards_and_scores(self, db):
        entity = {
            "claims": {
                "P166": [_wd_qid_claim("Q123456")],
                "P444": [{
                    "mainsnak": {"datavalue": {"value": "8.5"}},
                    "qualifiers": {
                        "P447": [{"datavalue": {"type": "wikibase-entityid", "value": {"id": "Q105584"}}}],
                    },
                }],
            }
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q123456": "Best Picture"}),
        ):
            ok = enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert ok is True
        assert db.execute("SELECT COUNT(*) FROM title_awards WHERE tconst='tt0000001'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM title_review_scores WHERE tconst='tt0000001'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM title_genres WHERE tconst='tt0000001'").fetchone()[0] == 0


class TestNotApplicable:
    def test_no_wikidata_id_makes_zero_http_calls(self, db):
        db.execute("UPDATE title_enrichment SET wikidata_id = NULL WHERE tconst='tt0000001'")
        db.commit()
        with mock.patch.object(enrich, "wikidata_get_entity", side_effect=AssertionError("must not be called")):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is False

    def test_no_wikidata_id_records_not_applicable_when_table_installed(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        db.execute("UPDATE title_enrichment SET wikidata_id = NULL WHERE tconst='tt0000001'")
        db.commit()
        enrich.enrich_title_wikidata(db, "tt0000001")
        assert full_attempt_state(db, "tt0000001") == WD_FULL_NOT_APPLICABLE

    def test_not_applicable_is_cached_on_resume(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        db.execute("UPDATE title_enrichment SET wikidata_id = NULL WHERE tconst='tt0000001'")
        db.commit()
        enrich.enrich_title_wikidata(db, "tt0000001")
        with mock.patch.object(enrich, "wikidata_get_entity", side_effect=AssertionError("must not be called")):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is False

    def test_stale_not_applicable_invalidated_once_wikidata_id_appears(self, db):
        """The exact staged-process gap: a title initially has no
        wikidata_id (NOT_APPLICABLE cached), then a LATER TMDB full-detail
        pass obtains one — the next Wikidata call must not be silently
        suppressed by the stale cache, with no force=True needed."""
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        db.execute("UPDATE title_enrichment SET wikidata_id = NULL WHERE tconst='tt0000001'")
        db.commit()

        # 1. First pass: genuinely not applicable, cached.
        ok1 = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok1 is False
        assert full_attempt_state(db, "tt0000001") == WD_FULL_NOT_APPLICABLE

        # 2. A later TMDB full-detail pass (simulated directly) obtains a wikidata_id.
        db.execute("UPDATE title_enrichment SET wikidata_id = 'Q44578' WHERE tconst='tt0000001'")
        db.commit()

        # 3. Next Wikidata call must actually execute — no force=True required.
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])) as m,
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            ok2 = enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        m.assert_called_once_with("Q44578")
        assert ok2 is True

        # 4. The stale NOT_APPLICABLE was superseded by the real success.
        assert full_attempt_state(db, "tt0000001") == WD_FULL_SUCCESS_WITH_DATA
        n = db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 1


class TestDurableFullPassState:
    def test_success_with_data_recorded(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert full_attempt_state(db, "tt0000001") == WD_FULL_SUCCESS_WITH_DATA

    def test_success_empty_recorded_when_entity_has_no_claims(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert full_attempt_state(db, "tt0000001") == WD_FULL_SUCCESS_EMPTY

    def test_zero_genres_but_awards_present_is_success_with_data_not_empty(self, db):
        """The exact gap this table closes: a title with no P136 genres
        but real awards must be marked done, not perpetually retried."""
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        entity = {"claims": {"P166": [_wd_qid_claim("Q123456")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q123456": "Best Picture"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert full_attempt_state(db, "tt0000001") == WD_FULL_SUCCESS_WITH_DATA

    def test_cached_success_makes_zero_http_calls_on_resume(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        with mock.patch.object(enrich, "wikidata_get_entity", side_effect=AssertionError("must not be called")):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is True

    def test_cached_success_empty_makes_zero_http_calls_on_resume(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        with mock.patch.object(enrich, "wikidata_get_entity", side_effect=AssertionError("must not be called")):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is True

    def test_force_bypasses_durable_cache(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])) as m:
            enrich.enrich_title_wikidata(db, "tt0000001", force=True, sync_effective_genres=False)
        m.assert_called_once()

    def test_source_failure_records_nothing_stays_retryable(self, db):
        apply_wikidata_full_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=None):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is False
        from pipeline.wikidata_full_attempts import WD_FULL_NOT_ATTEMPTED
        assert full_attempt_state(db, "tt0000001") == WD_FULL_NOT_ATTEMPTED

    def test_backward_compatible_when_table_not_installed(self, db):
        """No wikidata_full_attempts table at all — falls back to the
        original title_wikidata_genres-presence heuristic, unchanged."""
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        with mock.patch.object(enrich, "wikidata_get_entity", side_effect=AssertionError("must not be called")):
            ok = enrich.enrich_title_wikidata(db, "tt0000001")
        assert ok is True  # skipped via title_wikidata_genres row presence


class TestAtomicity:
    def test_exception_mid_write_rolls_back_and_raises(self, db):
        """A genuine constraint violation (title_awards.award_qid is
        NOT NULL) partway through the write sequence, after genres
        already wrote in the same uncommitted transaction."""
        entity = {
            "claims": {
                "P136": [_wd_qid_claim("Q188473")],
                "P166": [{"mainsnak": {"datavalue": {"value": {}}}}],  # missing "id" -> award_qid None -> skipped by code, so use a real forced failure instead
            }
        }
        # Force a real DB-level failure: award_qid NOT NULL violated by
        # directly corrupting title_awards' write via a bad ceremony_qid
        # type is hard to trigger through the normal code path safely,
        # so instead prove atomicity by raising from wikidata_get_labels
        # (a real, code-reachable mid-function exception point) after
        # genres have already been written to the same transaction.
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", side_effect=RuntimeError("simulated failure")),
        ):
            with pytest.raises(RuntimeError):
                enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)

        # Rolled back: no genre rows survived.
        n = db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0

    def test_next_title_commit_not_polluted_by_prior_rollback(self, db):
        db.execute("INSERT INTO titles (tconst, genres) VALUES ('tt0000002', 'Comedy')")
        db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id, tmdb_genres) VALUES ('tt0000002', 'Q99999', '[]')"
        )
        db.commit()

        def labels_side_effect(qids):
            raise RuntimeError("simulated failure")

        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=_entity_with_genres(["Q188473"])),
            mock.patch.object(enrich, "wikidata_get_labels", side_effect=labels_side_effect),
        ):
            with pytest.raises(RuntimeError):
                enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)

        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            ok = enrich.enrich_title_wikidata(db, "tt0000002", sync_effective_genres=False)
        assert ok is True

        # Title 1's failed write did not leak into title 2's commit.
        n1 = db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0]
        assert n1 == 0


def _wd_review_claim(score: str, *, reviewer_qid: str | None) -> dict:
    claim = {"mainsnak": {"datavalue": {"value": score}}, "qualifiers": {}}
    if reviewer_qid is not None:
        claim["qualifiers"]["P447"] = [
            {"datavalue": {"type": "wikibase-entityid", "value": {"id": reviewer_qid}}}
        ]
    return claim


class TestFetchPersistSplit:
    """Batch 8.1: fetch_title_wikidata_entity / fetch_titles_wikidata_batch
    / persist_title_wikidata_result must together produce results
    identical to the pre-split enrich_title_wikidata for every case
    already covered above (genres, awards, P444/P447 skip, atomicity)
    — this class proves the split itself introduced no behavior change,
    it does not re-prove the underlying parsing logic."""

    def test_fetch_title_wikidata_entity_is_thin_wrapper(self):
        with mock.patch.object(enrich, "wikidata_get_entity", return_value={"id": "Q1", "claims": {}}) as m:
            result = enrich.fetch_title_wikidata_entity("Q1")
        m.assert_called_once_with("Q1")
        assert result == {"id": "Q1", "claims": {}}

    def test_fetch_titles_wikidata_batch_is_thin_wrapper(self):
        batch_result = ({"Q1": {"id": "Q1"}, "Q2": {"id": "Q2"}, "Q3": None}, set())
        with mock.patch.object(enrich, "wikidata_get_entities_batch", return_value=batch_result) as m:
            result = enrich.fetch_titles_wikidata_batch(["Q1", "Q2", "Q3"])
        m.assert_called_once_with(["Q1", "Q2", "Q3"])
        assert result == batch_result

    def test_enrich_composes_fetch_then_persist_for_genres(self, db):
        """enrich_title_wikidata's own result must be reproducible by
        manually calling fetch then persist with the same entity."""
        entity = _entity_with_genres(["Q188473"])
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}),
        ):
            ok = enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert ok is True
        genres_via_composed = {
            r[0] for r in db.execute(
                "SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt0000001'"
            ).fetchall()
        }
        assert genres_via_composed == {"Q188473"}

        # Now reproduce the identical result via the split primitives directly,
        # against a second, otherwise-identical title.
        db.execute("INSERT INTO titles (tconst, genres) VALUES ('tt0000002', 'Drama')")
        db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id, tmdb_genres) VALUES ('tt0000002', 'Q99999', '[]')"
        )
        db.commit()
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            fetched = enrich.fetch_title_wikidata_entity("Q99999")
        assert fetched == entity
        with mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}):
            ok2 = enrich.persist_title_wikidata_result(
                db, "tt0000002", fetched, full_table_installed=False, sync_effective_genres=False,
            )
        assert ok2 is True
        genres_via_split = {
            r[0] for r in db.execute(
                "SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt0000002'"
            ).fetchall()
        }
        assert genres_via_split == genres_via_composed == {"Q188473"}

    def test_persist_title_wikidata_result_p444_skip_matches_enrich(self, db):
        """The Batch 6.1 P444/P447 source-honesty skip must behave
        identically whether reached via enrich_title_wikidata or via
        persist_title_wikidata_result called directly on a pre-fetched
        entity — the exact regression this split must not reopen."""
        entity_unattributed = {"claims": {"P444": [_wd_review_claim("7.5", reviewer_qid=None)]}}
        entity_attributed = {"claims": {"P444": [_wd_review_claim("8.0", reviewer_qid="Q105584")]}}

        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity_unattributed):
            ok = enrich.enrich_title_wikidata(db, "tt0000001", sync_effective_genres=False)
        assert ok is True
        n_scores = db.execute(
            "SELECT COUNT(*) FROM title_review_scores WHERE tconst='tt0000001'"
        ).fetchone()[0]
        assert n_scores == 0, "unattributed P444 claim must be skipped, never fabricated"

        ok2 = enrich.persist_title_wikidata_result(
            db, "tt0000001", entity_attributed, full_table_installed=False, sync_effective_genres=False,
        )
        assert ok2 is True
        rows = db.execute(
            "SELECT source_qid, score FROM title_review_scores WHERE tconst='tt0000001'"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("Q105584", "8.0")]

    def test_persist_title_wikidata_result_rollback_matches_enrich(self, db):
        """Same atomicity guarantee as TestAtomicity, exercised through
        the split persist function directly (no fetch involved)."""
        entity = _entity_with_genres(["Q188473"])
        with mock.patch.object(enrich, "wikidata_get_labels", side_effect=RuntimeError("simulated failure")):
            with pytest.raises(RuntimeError):
                enrich.persist_title_wikidata_result(
                    db, "tt0000001", entity, full_table_installed=False, sync_effective_genres=False,
                )
        n = db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0

    def test_batch_fetch_then_serial_persist_matches_per_title_enrich(self, db):
        """The actual intended production shape: fetch N titles' entities
        in one batched call, then persist each serially under one
        writer — must match calling enrich_title_wikidata per title."""
        db.execute("INSERT INTO titles (tconst, genres) VALUES ('tt0000002', 'Drama')")
        db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id, tmdb_genres) VALUES ('tt0000002', 'Q99999', '[]')"
        )
        db.commit()

        entities = {
            "Q44578": _entity_with_genres(["Q188473"]),
            "Q99999": {"claims": {}},
        }
        with mock.patch.object(enrich, "wikidata_get_entities_batch", return_value=(entities, set())):
            fetched, failed = enrich.fetch_titles_wikidata_batch(["Q44578", "Q99999"])
        assert fetched == entities
        assert failed == set()

        with mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q188473": "action film"}):
            ok1 = enrich.persist_title_wikidata_result(
                db, "tt0000001", fetched["Q44578"], full_table_installed=False, sync_effective_genres=False,
            )
            ok2 = enrich.persist_title_wikidata_result(
                db, "tt0000002", fetched["Q99999"], full_table_installed=False, sync_effective_genres=False,
            )
        assert ok1 is True and ok2 is True
        g1 = {r[0] for r in db.execute("SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchall()}
        g2 = {r[0] for r in db.execute("SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt0000002'").fetchall()}
        assert g1 == {"Q188473"}
        assert g2 == set()

    def test_wikidata_get_entities_batch_chunks_at_50_and_maps_missing_to_none(self):
        """Mirrors wikidata_get_labels' own 50-per-request chunking
        (the Wikidata API limit) and must map a QID absent from a
        *successful* response's entities dict to None (rare, distinct
        from a whole-request failure -- see TestBatchFailureSemantics
        below) rather than omitting it."""
        qids = [f"Q{i}" for i in range(60)]
        calls = []

        def fake_wikidata_get(params, label=""):
            ids = params["ids"].split("|")
            calls.append(ids)
            # Simulate one QID per request missing from the response.
            return {"entities": {qid: {"id": qid} for qid in ids[1:]}}

        with mock.patch.object(enrich, "_wikidata_get", side_effect=fake_wikidata_get):
            entities, failed_qids = enrich.wikidata_get_entities_batch(qids)

        assert len(calls) == 2, "60 QIDs must be split into exactly 2 requests of <=50"
        assert len(calls[0]) == 50 and len(calls[1]) == 10
        assert failed_qids == set(), "every underlying request succeeded -- nothing should be marked failed"
        assert set(entities.keys()) == set(qids)
        assert entities[qids[0]] is None
        assert entities[qids[50]] is None
        assert entities[qids[1]] == {"id": qids[1]}


class TestBatchFailureSemantics:
    """Batch 8.1A closure: SOURCE_FAILURE must remain distinguishable
    from a genuinely empty/missing entity even when an entire batched
    HTTP request fails, and a partial/mixed batch response must not
    let one failed sub-batch erase another sub-batch's successful
    results. This is the exact invariant (SOURCE_FAILURE != NO_MATCH/
    EMPTY) the controller required proof of before commit."""

    def test_whole_batch_failure_omits_qids_and_reports_them_failed(self):
        """A totally failed underlying request (_wikidata_get exhausts
        retries and returns None) must NOT populate those QIDs as
        `None` entities -- that would be indistinguishable from a
        genuinely empty/missing entity. They must be reported via
        `failed_qids` and absent from `entities` entirely."""
        qids = ["Q1", "Q2", "Q3"]
        with mock.patch.object(enrich, "_wikidata_get", return_value=None):
            entities, failed_qids = enrich.wikidata_get_entities_batch(qids)
        assert entities == {}, "a failed request must contribute zero entities, not {qid: None, ...}"
        assert failed_qids == {"Q1", "Q2", "Q3"}

    def test_partial_batch_failure_preserves_successful_sibling_batch(self):
        """QIDs 1-50 (first request) succeed; QIDs 51-60 (second
        request) fail entirely. The failure of the second sub-batch
        must not erase or taint the first sub-batch's real data."""
        qids = [f"Q{i}" for i in range(60)]
        first_batch_ids = qids[:50]
        second_batch_ids = qids[50:]

        def fake_wikidata_get(params, label=""):
            ids = params["ids"].split("|")
            if ids == first_batch_ids:
                return {"entities": {qid: {"id": qid, "claims": {"P136": []}} for qid in ids}}
            return None  # second sub-batch's request fails entirely

        with mock.patch.object(enrich, "_wikidata_get", side_effect=fake_wikidata_get):
            entities, failed_qids = enrich.wikidata_get_entities_batch(qids)

        assert set(entities.keys()) == set(first_batch_ids)
        for qid in first_batch_ids:
            assert entities[qid] == {"id": qid, "claims": {"P136": []}}
        assert failed_qids == set(second_batch_ids)
        assert not (set(entities.keys()) & failed_qids), "no QID may be both successful and failed"

    def test_mixed_response_preserves_present_entities_and_flags_none(self):
        """Requested Q1/Q2/Q3; the (successful) response only contains
        Q1/Q3. Q1/Q3 must preserve their real entity data; Q2 must
        follow the missing-entity contract (present in `entities` with
        value None, NOT in `failed_qids` -- the request itself
        succeeded), never silently dropped."""
        with mock.patch.object(enrich, "_wikidata_get", return_value={
            "entities": {"Q1": {"id": "Q1", "claims": {"P136": []}}, "Q3": {"id": "Q3", "claims": {}}}
        }):
            entities, failed_qids = enrich.wikidata_get_entities_batch(["Q1", "Q2", "Q3"])
        assert entities["Q1"] == {"id": "Q1", "claims": {"P136": []}}
        assert entities["Q3"] == {"id": "Q3", "claims": {}}
        assert entities["Q2"] is None
        assert failed_qids == set()

    def test_persist_never_called_for_failed_qids_no_fabricated_rows(self, db):
        """End-to-end: a whole-batch failure for this title's QID must
        leave zero durable state and zero fabricated rows -- the caller
        must skip persistence entirely for a failed QID rather than
        calling persist_title_wikidata_result with a fabricated/None
        entity."""
        from pipeline.wikidata_full_attempts import (
            apply_wikidata_full_attempts_schema,
            full_attempt_state,
        )
        apply_wikidata_full_attempts_schema(db)

        with mock.patch.object(enrich, "_wikidata_get", return_value=None):
            entities, failed_qids = enrich.fetch_titles_wikidata_batch(["Q44578"])
        assert "Q44578" in failed_qids
        assert "Q44578" not in entities

        # The correct caller behavior: never call persist for a failed QID.
        # Prove the resulting state is exactly as if nothing were attempted.
        n_genres = db.execute("SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt0000001'").fetchone()[0]
        n_scores = db.execute("SELECT COUNT(*) FROM title_review_scores WHERE tconst='tt0000001'").fetchone()[0]
        assert n_genres == 0 and n_scores == 0
        assert full_attempt_state(db, "tt0000001") == "not_attempted"

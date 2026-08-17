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

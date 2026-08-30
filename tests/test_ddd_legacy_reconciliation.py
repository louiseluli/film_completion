"""Tests for Batch 10B's legacy-DDD-match migration
(pipeline.ddd_attempts.reconcile_legacy_ddd_matches) and the new
DDD hygiene contradiction check it motivated. Direct regression
coverage for the exact scenario Batch 10A found live: a title with
real title_triggers rows but no title_ddd_attempts row (predates the
attempts table's existence) must never reach a fresh DDD lookup whose
NO_MATCH outcome would otherwise destroy that data with nothing to
replace it (see scratchpad/full_catalog_enrichment/batch_10/
legacy_ddd_safety.json)."""
from __future__ import annotations

import sqlite3

import pytest

import pipeline.enrich as enrich
from pipeline.data_hygiene import find_ddd_contradictions
from pipeline.ddd_attempts import (
    DDD_MATCHED,
    DDD_NO_MATCH,
    apply_ddd_attempts_schema,
    attempt_state,
    reconcile_legacy_ddd_matches,
    record_attempt,
)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, startYear INTEGER, genres TEXT);"
    )
    for tconst in ("tt0000001", "tt0000002", "tt0000003", "tt0000004", "tt0000005"):
        conn.execute("INSERT INTO titles (tconst, primaryTitle, startYear) VALUES (?, 'Film', 2000)", (tconst,))
    conn.commit()
    enrich.ensure_schema(conn)  # creates title_triggers among others
    apply_ddd_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


def _insert_trigger(conn, tconst, topic_id=1):
    conn.execute(
        "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
        "VALUES (?, ?, 'Violence', 'Someone dies', 'yes')",
        (tconst, topic_id),
    )
    conn.commit()


class TestReconcileLegacyDDDMatches:
    def test_legacy_title_migrated_to_matched_triggers_unchanged(self, db):
        _insert_trigger(db, "tt0000001", 1)
        _insert_trigger(db, "tt0000001", 2)
        before = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))

        migrated = reconcile_legacy_ddd_matches(db)

        assert migrated == ["tt0000001"]
        assert attempt_state(db, "tt0000001") == DDD_MATCHED
        after = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert [dict(r) for r in before] == [dict(r) for r in after]

    def test_zero_network_calls(self, db, monkeypatch):
        _insert_trigger(db, "tt0000001")

        def _must_not_fetch(*a, **k):
            raise AssertionError("reconciliation must never make a network call")

        monkeypatch.setattr("pipeline.enrich.fetch_title_ddd", _must_not_fetch)
        monkeypatch.setattr("pipeline.enrich.ddd_search", _must_not_fetch)
        reconcile_legacy_ddd_matches(db)  # must not raise

    def test_idempotent_second_run_is_a_no_op(self, db):
        _insert_trigger(db, "tt0000001")
        first = reconcile_legacy_ddd_matches(db)
        rows_after_first = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        state_after_first = attempt_state(db, "tt0000001")

        second = reconcile_legacy_ddd_matches(db)

        assert first == ["tt0000001"]
        assert second == []
        assert attempt_state(db, "tt0000001") == state_after_first
        rows_after_second = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert [dict(r) for r in rows_after_first] == [dict(r) for r in rows_after_second]

    def test_existing_matched_attempt_never_overwritten(self, db):
        _insert_trigger(db, "tt0000001")
        record_attempt(db, "tt0000001", DDD_MATCHED, reason="original_modern_match")
        db.commit()

        migrated = reconcile_legacy_ddd_matches(db)

        assert migrated == []
        row = db.execute("SELECT reason FROM title_ddd_attempts WHERE tconst='tt0000001'").fetchone()
        assert row["reason"] == "original_modern_match"

    def test_existing_no_match_attempt_never_overwritten(self, db):
        # A NO_MATCH attempt with zero triggers is the normal case --
        # nothing for reconciliation to touch, and it must stay NO_MATCH.
        record_attempt(db, "tt0000002", DDD_NO_MATCH)
        db.commit()

        migrated = reconcile_legacy_ddd_matches(db)

        assert "tt0000002" not in migrated
        assert attempt_state(db, "tt0000002") == DDD_NO_MATCH

    def test_no_triggers_no_attempt_stays_not_attempted(self, db):
        migrated = reconcile_legacy_ddd_matches(db)
        assert migrated == []
        assert attempt_state(db, "tt0000003") == "not_attempted"

    def test_tconsts_param_scopes_the_migration(self, db):
        _insert_trigger(db, "tt0000001")
        _insert_trigger(db, "tt0000004")

        migrated = reconcile_legacy_ddd_matches(db, tconsts=["tt0000001"])

        assert migrated == ["tt0000001"]
        assert attempt_state(db, "tt0000001") == DDD_MATCHED
        assert attempt_state(db, "tt0000004") == "not_attempted"  # out of scope, untouched

    def test_multiple_legacy_titles_all_migrated(self, db):
        for t in ("tt0000001", "tt0000002", "tt0000004", "tt0000005"):
            _insert_trigger(db, t)

        migrated = reconcile_legacy_ddd_matches(db)

        assert migrated == ["tt0000001", "tt0000002", "tt0000004", "tt0000005"]
        for t in migrated:
            assert attempt_state(db, t) == DDD_MATCHED


class TestNormalDDDBehaviorUnaffected:
    """The migration is a separate, explicitly-invoked function -- it
    must not change persist_title_ddd_result/enrich_title_ddd's own
    existing, deliberately-tested behavior at all (order sec 3)."""

    def test_source_failure_behavior_unchanged(self, db):
        from unittest import mock
        from pipeline.enrich import enrich_title_ddd, DDD_LOOKUP_SOURCE_FAILURE

        _insert_trigger(db, "tt0000001")
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_SOURCE_FAILURE
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1  # preserved, exactly the existing contract

    def test_modern_no_match_still_clears_triggers_for_a_genuinely_modern_title(self, db):
        """A title with NO legacy trigger history (fully modern,
        never previously matched) must retain its existing, deliberate
        NO_MATCH-clears-stale-data behavior -- unrelated to this
        migration, which only ever acts on titles with real legacy
        trigger data BEFORE any lookup runs."""
        from unittest import mock
        from pipeline.enrich import enrich_title_ddd, DDD_LOOKUP_NO_MATCH

        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = enrich_title_ddd(db, "tt0000003")
        assert result.outcome == DDD_LOOKUP_NO_MATCH
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000003'").fetchone()[0]
        assert n == 0


class TestDDDHygieneContradictionCheck:
    """Batch 10B sec 10: NO_MATCH + existing title_triggers rows must
    be flagged as a contradiction, not silently permitted."""

    def test_no_match_with_triggers_is_flagged(self, db):
        _insert_trigger(db, "tt0000001")
        record_attempt(db, "tt0000001", DDD_NO_MATCH)
        db.commit()

        contradictions = find_ddd_contradictions(db, ["tt0000001"])

        assert len(contradictions) == 1
        assert contradictions[0].source == "ddd"
        assert contradictions[0].tconst == "tt0000001"
        assert "NO_MATCH" in contradictions[0].description

    def test_no_match_without_triggers_is_clean(self, db):
        record_attempt(db, "tt0000002", DDD_NO_MATCH)
        db.commit()
        assert find_ddd_contradictions(db, ["tt0000002"]) == []

    def test_matched_with_triggers_is_clean(self, db):
        _insert_trigger(db, "tt0000001")
        record_attempt(db, "tt0000001", DDD_MATCHED)
        db.commit()
        assert find_ddd_contradictions(db, ["tt0000001"]) == []

    def test_reconciled_legacy_title_no_longer_flagged_as_no_match_contradiction(self, db):
        """The migration is the intended fix for exactly this
        contradiction class: a legacy title (triggers, no attempt row)
        does not trip the new NO_MATCH+triggers check (it has no
        attempt row at all yet), and after reconciliation it becomes a
        clean MATCHED+triggers state, still not flagged."""
        _insert_trigger(db, "tt0000001")
        assert find_ddd_contradictions(db, ["tt0000001"]) == []  # no attempt row -- not a NO_MATCH contradiction

        reconcile_legacy_ddd_matches(db)

        assert find_ddd_contradictions(db, ["tt0000001"]) == []  # now MATCHED+triggers -- still clean

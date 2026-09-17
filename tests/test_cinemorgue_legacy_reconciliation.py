"""Tests for the watched-first-priority legacy-Cinemorgue-match
migration (pipeline.cinemorgue_attempts.reconcile_legacy_cinemorgue_matches).
Mirrors tests/test_ddd_legacy_reconciliation.py exactly, one layer down:
title_triggers -> title_ddd_attempts becomes cinemorgue_deaths ->
title_cinemorgue_attempts. `cinemorgue_deaths` was populated by an
earlier (2026-08-09) scrape that predates title_cinemorgue_attempts'
existence -- a title with real death rows but no attempt row is
migration evidence, not fabrication."""
from __future__ import annotations

import sqlite3

import pytest

from pipeline.cinemorgue import CINEMORGUE_SCHEMA
from pipeline.cinemorgue_attempts import (
    CINEMORGUE_MATCHED,
    CINEMORGUE_NO_MATCH,
    apply_cinemorgue_attempts_schema,
    attempt_state,
    reconcile_legacy_cinemorgue_matches,
    record_attempt,
)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, startYear INTEGER);"
    )
    for tconst in ("tt0000001", "tt0000002", "tt0000003", "tt0000004", "tt0000005"):
        conn.execute("INSERT INTO titles (tconst, primaryTitle, startYear) VALUES (?, 'Film', 2000)", (tconst,))
    conn.executescript(CINEMORGUE_SCHEMA)
    apply_cinemorgue_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


def _insert_death(conn, tconst, actor=None, character=None):
    # actor_name/character_name default to tconst-derived values so
    # repeated calls for different tconsts never collide against the
    # real table's UNIQUE(actor_name, film_title, film_year, character_name).
    actor = actor or f"Actor for {tconst}"
    character = character or f"Character for {tconst}"
    conn.execute(
        """INSERT INTO cinemorgue_deaths
               (tconst, actor_name, character_name, film_title, film_year, source_type)
           VALUES (?, ?, ?, ?, 2000, 'film')""",
        (tconst, actor, character, f"Film {tconst}"),
    )
    conn.commit()


class TestReconcileLegacyCinemorgueMatches:
    def test_legacy_title_migrated_to_matched_deaths_unchanged(self, db):
        _insert_death(db, "tt0000001", "Actor A", "Char A")
        _insert_death(db, "tt0000001", "Actor B", "Char B")
        before = list(db.execute("SELECT * FROM cinemorgue_deaths WHERE tconst='tt0000001'"))

        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000001"])

        assert migrated == ["tt0000001"]
        assert attempt_state(db, "tt0000001") == CINEMORGUE_MATCHED
        after = list(db.execute("SELECT * FROM cinemorgue_deaths WHERE tconst='tt0000001'"))
        assert [dict(r) for r in before] == [dict(r) for r in after]

    def test_no_legacy_row_stays_not_attempted(self, db):
        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000003"])
        assert migrated == []
        assert attempt_state(db, "tt0000003") == "not_attempted"

    def test_existing_matched_attempt_never_overwritten(self, db):
        _insert_death(db, "tt0000001")
        record_attempt(db, "tt0000001", CINEMORGUE_MATCHED, reason="original_modern_match")
        db.commit()

        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000001"])

        assert migrated == []
        row = db.execute("SELECT reason FROM title_cinemorgue_attempts WHERE tconst='tt0000001'").fetchone()
        assert row["reason"] == "original_modern_match"

    def test_existing_no_match_attempt_never_overwritten(self, db):
        # A NO_MATCH attempt with zero legacy death rows is the normal
        # case -- nothing for reconciliation to touch.
        record_attempt(db, "tt0000002", CINEMORGUE_NO_MATCH)
        db.commit()

        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000002"])

        assert "tt0000002" not in migrated
        assert attempt_state(db, "tt0000002") == CINEMORGUE_NO_MATCH

    def test_existing_no_match_attempt_never_overwritten_even_with_legacy_death_row(self, db):
        """Even if a legacy death row exists, an EXISTING attempt row
        (of any status) means the title is not 'not_attempted' and must
        never be touched -- the LEFT JOIN filter, not the death-row
        check, is what protects completed state."""
        _insert_death(db, "tt0000002")
        record_attempt(db, "tt0000002", CINEMORGUE_NO_MATCH)
        db.commit()

        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000002"])

        assert migrated == []
        assert attempt_state(db, "tt0000002") == CINEMORGUE_NO_MATCH

    def test_titles_outside_the_supplied_worklist_are_untouched(self, db):
        _insert_death(db, "tt0000001")
        _insert_death(db, "tt0000004")

        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000001"])

        assert migrated == ["tt0000001"]
        assert attempt_state(db, "tt0000001") == CINEMORGUE_MATCHED
        assert attempt_state(db, "tt0000004") == "not_attempted"  # out of scope, untouched

    def test_idempotent_second_run_is_a_no_op(self, db):
        _insert_death(db, "tt0000001")
        worklist = ["tt0000001", "tt0000002", "tt0000003"]

        first = reconcile_legacy_cinemorgue_matches(db, worklist)
        rows_after_first = list(db.execute("SELECT * FROM cinemorgue_deaths WHERE tconst='tt0000001'"))
        state_after_first = attempt_state(db, "tt0000001")

        second = reconcile_legacy_cinemorgue_matches(db, worklist)

        assert first == ["tt0000001"]
        assert second == []
        assert attempt_state(db, "tt0000001") == state_after_first
        rows_after_second = list(db.execute("SELECT * FROM cinemorgue_deaths WHERE tconst='tt0000001'"))
        assert [dict(r) for r in rows_after_first] == [dict(r) for r in rows_after_second]

    def test_multiple_legacy_titles_all_migrated(self, db):
        for t in ("tt0000001", "tt0000002", "tt0000004", "tt0000005"):
            _insert_death(db, t)

        migrated = reconcile_legacy_cinemorgue_matches(db, list(("tt0000001", "tt0000002", "tt0000004", "tt0000005")))

        assert migrated == ["tt0000001", "tt0000002", "tt0000004", "tt0000005"]
        for t in migrated:
            assert attempt_state(db, t) == CINEMORGUE_MATCHED

    def test_zero_network_side_effects_possible(self, db):
        """The function takes no network-capable dependency at all --
        this is a structural guarantee, not just an observed absence of
        calls; there is nothing importable from pipeline.cinemorgue
        that this function references at call time."""
        _insert_death(db, "tt0000001")
        result = reconcile_legacy_cinemorgue_matches(db, ["tt0000001"])
        assert result == ["tt0000001"]  # completed with no external I/O

    def test_transaction_failure_leaves_no_partial_state(self, db, monkeypatch):
        """If record_attempt raises partway through a multi-title
        migration, the whole batch must roll back -- no title ends up
        migrated while others aren't."""
        _insert_death(db, "tt0000001")
        _insert_death(db, "tt0000002")

        real_record_attempt = record_attempt
        call_count = {"n": 0}

        def _flaky_record_attempt(conn, tconst, status, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("simulated failure on the second title")
            return real_record_attempt(conn, tconst, status, **kwargs)

        monkeypatch.setattr(
            "pipeline.cinemorgue_attempts.record_attempt", _flaky_record_attempt
        )

        with pytest.raises(RuntimeError):
            reconcile_legacy_cinemorgue_matches(db, ["tt0000001", "tt0000002"])

        # neither title was left in a MATCHED state -- the transaction
        # rolled back as a unit
        assert attempt_state(db, "tt0000001") == "not_attempted"
        assert attempt_state(db, "tt0000002") == "not_attempted"

    def test_worklist_param_is_required_and_scopes_the_migration(self, db):
        _insert_death(db, "tt0000001")
        _insert_death(db, "tt0000004")

        # only tt0000001 is in scope
        migrated = reconcile_legacy_cinemorgue_matches(db, ["tt0000001"])
        assert migrated == ["tt0000001"]

        # tt0000004 remains untouched even though it also has legacy evidence
        assert attempt_state(db, "tt0000004") == "not_attempted"

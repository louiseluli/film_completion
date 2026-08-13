"""Tests for pipeline/wikidata_attempts.py (R4-2C.3A.3B) — a minimal
attempt-state provenance table for Wikidata genre enrichment, so a
future resumable bulk job can distinguish "never looked up" from
"looked up, found nothing" from "lookup failed". Schema/backfill code
only — never applied to production in this batch (see module docstring
for why it's deliberately not registered in db_migrations).
"""
from __future__ import annotations

import sqlite3

import pytest

from pipeline.wikidata_attempts import (
    WD_FAILED,
    WD_NOT_ATTEMPTED,
    WD_SUCCESS_NO_GENRES,
    WD_SUCCESS_WITH_GENRES,
    WikidataAttemptInconsistencyError,
    apply_wikidata_attempts_schema,
    attempt_state,
    backfill_from_existing_genres,
    effective_attempt_state,
    record_attempt,
    table_exists,
)


@pytest.fixture()
def wd_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (tconst TEXT PRIMARY KEY);
        CREATE TABLE title_wikidata_genres (
            tconst TEXT NOT NULL, genre_qid TEXT NOT NULL, genre_label TEXT
        );
    """)
    conn.commit()
    yield conn
    conn.close()


class TestSchemaInstall:
    def test_table_absent_before_apply(self, wd_db):
        assert table_exists(wd_db) is False

    def test_table_present_after_apply(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        assert table_exists(wd_db) is True

    def test_apply_is_idempotent(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        apply_wikidata_attempts_schema(wd_db)  # must not raise
        assert table_exists(wd_db) is True

    def test_not_registered_in_normal_migrations(self, wd_db):
        """This schema must never be reachable via the normal migration
        chain — only explicit application, matching the
        apply_feature_store_schema precedent."""
        import db_migrations
        assert "apply_wikidata_attempts_schema" not in dir(db_migrations)


class TestAttemptStateReadOnly:
    def test_not_attempted_when_table_absent(self, wd_db):
        """Production today has no such table at all — must read as
        NOT_ATTEMPTED, never raise."""
        assert attempt_state(wd_db, "tt0000001") == WD_NOT_ATTEMPTED

    def test_not_attempted_when_table_present_but_no_row(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        assert attempt_state(wd_db, "tt0000001") == WD_NOT_ATTEMPTED

    def test_reads_recorded_status(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_WITH_GENRES)
        assert attempt_state(wd_db, "tt0000001") == WD_SUCCESS_WITH_GENRES


class TestRecordAttempt:
    def test_rejects_invalid_status(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        with pytest.raises(ValueError):
            record_attempt(wd_db, "tt0000001", "bogus_status")

    def test_rejects_not_attempted_as_a_recorded_status(self, wd_db):
        """NOT_ATTEMPTED is a read-only derived meaning (row absence),
        never something explicitly written."""
        apply_wikidata_attempts_schema(wd_db)
        with pytest.raises(ValueError):
            record_attempt(wd_db, "tt0000001", WD_NOT_ATTEMPTED)

    def test_upsert_overwrites_latest_state_not_history(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        record_attempt(wd_db, "tt0000001", WD_FAILED, reason="network error")
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_WITH_GENRES)
        n = wd_db.execute(
            "SELECT COUNT(*) FROM title_wikidata_attempts WHERE tconst='tt0000001'"
        ).fetchone()[0]
        assert n == 1
        assert attempt_state(wd_db, "tt0000001") == WD_SUCCESS_WITH_GENRES

    def test_success_no_genres_is_distinguishable_from_failed(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_NO_GENRES)
        record_attempt(wd_db, "tt0000002", WD_FAILED, reason="timeout")
        assert attempt_state(wd_db, "tt0000001") == WD_SUCCESS_NO_GENRES
        assert attempt_state(wd_db, "tt0000002") == WD_FAILED


class TestBackfillFromExistingGenres:
    def test_backfills_success_with_genres_for_titles_with_real_rows(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        n = backfill_from_existing_genres(wd_db)
        assert n == 1
        assert attempt_state(wd_db, "tt0000001") == WD_SUCCESS_WITH_GENRES

    def test_never_infers_success_no_genres_or_not_attempted(self, wd_db):
        """A title with NO title_wikidata_genres rows must NOT get any
        backfilled row at all — the function has no evidence to
        distinguish "never tried" from "tried, found nothing" for it,
        so it must not fabricate either claim."""
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        backfill_from_existing_genres(wd_db)
        assert attempt_state(wd_db, "tt0000099") == WD_NOT_ATTEMPTED
        row = wd_db.execute(
            "SELECT 1 FROM title_wikidata_attempts WHERE tconst='tt0000099'"
        ).fetchone()
        assert row is None

    def test_does_not_fabricate_timestamps(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        backfill_from_existing_genres(wd_db)
        row = wd_db.execute(
            "SELECT attempted_at, completed_at, reason FROM title_wikidata_attempts WHERE tconst='tt0000001'"
        ).fetchone()
        assert row["attempted_at"] is None
        assert row["completed_at"] is None
        assert "backfilled" in row["reason"]

    def test_idempotent_does_not_duplicate_or_overwrite_real_attempts(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        # A real (non-backfilled) attempt already recorded for a
        # DIFFERENT title that also has genre rows — backfill must not
        # touch it.
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000002', 'Q2', 'musical film')"
        )
        record_attempt(wd_db, "tt0000002", WD_SUCCESS_WITH_GENRES, attempted_at="2026-01-01T00:00:00Z")
        wd_db.commit()

        first = backfill_from_existing_genres(wd_db)
        second = backfill_from_existing_genres(wd_db)
        assert first == 1  # only tt0000001 needed backfilling
        assert second == 0  # nothing left to backfill

        row = wd_db.execute(
            "SELECT attempted_at FROM title_wikidata_attempts WHERE tconst='tt0000002'"
        ).fetchone()
        assert row["attempted_at"] == "2026-01-01T00:00:00Z", "backfill must not overwrite a real attempt"


class TestEffectiveAttemptStatePreMigration:
    """R4-2C.3A.3B correction: title_wikidata_genres rows are real
    historical evidence that predates title_wikidata_attempts —
    planners must never discard that evidence merely because the newer
    table hasn't been installed yet."""

    def test_genre_rows_present_table_absent_infers_success_with_genres(self, wd_db):
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        assert table_exists(wd_db) is False
        assert effective_attempt_state(wd_db, "tt0000001") == WD_SUCCESS_WITH_GENRES

    def test_no_genre_rows_table_absent_is_not_attempted(self, wd_db):
        assert table_exists(wd_db) is False
        assert effective_attempt_state(wd_db, "tt0000099") == WD_NOT_ATTEMPTED

    def test_never_infers_success_no_genres_or_failed(self, wd_db):
        """Absence of genre rows alone can mean not-attempted, failed,
        or success-with-zero-genres — only the unambiguous
        NOT_ATTEMPTED case may ever be inferred."""
        assert effective_attempt_state(wd_db, "tt_no_evidence") == WD_NOT_ATTEMPTED
        assert effective_attempt_state(wd_db, "tt_no_evidence") != WD_SUCCESS_NO_GENRES
        assert effective_attempt_state(wd_db, "tt_no_evidence") != WD_FAILED


class TestEffectiveAttemptStatePostMigration:
    def test_genre_rows_present_no_attempts_row_infers_success_with_genres(self, wd_db):
        """Table installed, but this specific tconst has no attempts
        row yet (e.g. mid-backfill) — genre-row evidence still wins."""
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        assert effective_attempt_state(wd_db, "tt0000001") == WD_SUCCESS_WITH_GENRES

    def test_durable_row_is_authoritative_when_consistent(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        record_attempt(wd_db, "tt0000001", WD_FAILED)
        wd_db.commit()
        assert effective_attempt_state(wd_db, "tt0000001") == WD_FAILED

    def test_success_with_genres_and_real_genre_rows_agree(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_WITH_GENRES)
        wd_db.commit()
        assert effective_attempt_state(wd_db, "tt0000001") == WD_SUCCESS_WITH_GENRES

    def test_backfilled_state_stable_across_migration_install(self, wd_db):
        """The planner-visible state must not change merely because the
        attempts table gets installed and backfilled afterward."""
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        wd_db.commit()
        before = effective_attempt_state(wd_db, "tt0000001")

        apply_wikidata_attempts_schema(wd_db)
        backfill_from_existing_genres(wd_db)
        wd_db.commit()
        after = effective_attempt_state(wd_db, "tt0000001")

        assert before == after == WD_SUCCESS_WITH_GENRES
        row = wd_db.execute(
            "SELECT 1 FROM title_wikidata_attempts WHERE tconst='tt0000001'"
        ).fetchone()
        assert row is not None, "a durable row now exists so no future duplicate work is planned"


class TestEffectiveAttemptStateConsistencyInvariant:
    def test_success_with_genres_but_zero_rows_raises(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_WITH_GENRES)
        wd_db.commit()
        with pytest.raises(WikidataAttemptInconsistencyError):
            effective_attempt_state(wd_db, "tt0000001")

    def test_success_no_genres_but_rows_exist_raises(self, wd_db):
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_NO_GENRES)
        wd_db.commit()
        with pytest.raises(WikidataAttemptInconsistencyError):
            effective_attempt_state(wd_db, "tt0000001")

    def test_failed_with_prior_genre_rows_does_not_raise(self, wd_db):
        """R4-2C.3A.3B final correction: FAILED is a latest-attempt
        outcome, not a claim about previously-persisted source
        evidence. A title can legitimately have real genre rows from
        an earlier successful lookup, then a later explicit retry that
        failed (network error, rate limit, ...) — this must not be
        treated as a contradiction, and the old rows must survive
        untouched."""
        apply_wikidata_attempts_schema(wd_db)
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'zombie film')"
        )
        record_attempt(wd_db, "tt0000001", WD_FAILED, reason="network timeout on refresh")
        wd_db.commit()

        assert effective_attempt_state(wd_db, "tt0000001") == WD_FAILED  # no raise

        rows = wd_db.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt0000001'"
        ).fetchall()
        assert [r[0] for r in rows] == ["Q1"], "prior genre evidence must survive a later failed attempt"

    def test_failed_with_zero_genre_rows_also_valid(self, wd_db):
        """The more common FAILED case — never succeeded at all — must
        still work exactly as before."""
        apply_wikidata_attempts_schema(wd_db)
        record_attempt(wd_db, "tt0000002", WD_FAILED, reason="entity not found")
        wd_db.commit()
        assert effective_attempt_state(wd_db, "tt0000002") == WD_FAILED

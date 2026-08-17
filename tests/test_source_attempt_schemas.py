"""Tests for the four new PROPOSED (not registered in db_migrations)
attempt-state schemas added in Batch 2: title_tmdb identity reuses the
existing title_enrichment table (no new schema); title_wikidata_full_attempts,
title_ddd_attempts, title_cinemorgue_attempts are genuinely new tables,
each following pipeline.wikidata_attempts's already-production-proven
pattern exactly."""

from __future__ import annotations

import sqlite3

import pytest

from db_migrations import apply_migrations
from pipeline.cinemorgue_attempts import (
    CINEMORGUE_MATCHED,
    CINEMORGUE_NO_MATCH,
    apply_cinemorgue_attempts_schema,
)
from pipeline.cinemorgue_attempts import record_attempt as record_cinemorgue_attempt
from pipeline.ddd_attempts import DDD_MATCHED, DDD_NO_MATCH, apply_ddd_attempts_schema
from pipeline.ddd_attempts import record_attempt as record_ddd_attempt
from pipeline.wikidata_full_attempts import (
    WD_FULL_NOT_APPLICABLE,
    WD_FULL_SUCCESS_EMPTY,
    WD_FULL_SUCCESS_WITH_DATA,
    apply_wikidata_full_attempts_schema,
)
from pipeline.wikidata_full_attempts import record_attempt as record_wd_full_attempt


def _base_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
    conn.commit()
    return conn


class TestApplyMigrationsDoesNotAutoApplyBatch2Schemas:
    """Same gate as TestApplyMigrationsDoesNotAutoApplyFeatureStoreSchema
    (tests/test_db_migrations.py) — production schema_version must stay
    at 6 until a controller explicitly authorizes installing any of
    these, and a normal apply_migrations() call must be a no-op for all
    three new tables."""

    def test_fresh_database_stops_at_v6(self):
        conn = _base_conn()
        apply_migrations(conn)
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert version == 6

    @pytest.mark.parametrize("table", [
        "title_wikidata_full_attempts", "title_ddd_attempts", "title_cinemorgue_attempts",
    ])
    def test_table_not_created(self, table):
        conn = _base_conn()
        apply_migrations(conn)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        assert row is None


class TestWikidataFullAttemptsColumnContract:
    def _conn(self):
        conn = _base_conn()
        apply_wikidata_full_attempts_schema(conn)
        conn.commit()
        return conn

    def test_valid_statuses_accepted(self):
        conn = self._conn()
        for status in (WD_FULL_SUCCESS_WITH_DATA, WD_FULL_SUCCESS_EMPTY, WD_FULL_NOT_APPLICABLE):
            record_wd_full_attempt(conn, f"tt_{status}", status)
        conn.commit()
        rows = conn.execute("SELECT DISTINCT status FROM title_wikidata_full_attempts").fetchall()
        assert {r[0] for r in rows} == {WD_FULL_SUCCESS_WITH_DATA, WD_FULL_SUCCESS_EMPTY, WD_FULL_NOT_APPLICABLE}

    def test_unknown_status_rejected(self):
        conn = self._conn()
        with pytest.raises(ValueError, match="invalid Wikidata full-attempt status"):
            record_wd_full_attempt(conn, "tt1", "bogus_status")

    def test_tconst_is_primary_key_upsert_not_duplicate(self):
        conn = self._conn()
        record_wd_full_attempt(conn, "tt1", WD_FULL_SUCCESS_EMPTY)
        record_wd_full_attempt(conn, "tt1", WD_FULL_SUCCESS_WITH_DATA)
        conn.commit()
        rows = conn.execute("SELECT status FROM title_wikidata_full_attempts WHERE tconst='tt1'").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == WD_FULL_SUCCESS_WITH_DATA

    def test_schema_idempotent(self):
        conn = self._conn()
        apply_wikidata_full_attempts_schema(conn)  # must not raise on re-apply
        conn.commit()


class TestDDDAttemptsColumnContract:
    def _conn(self):
        conn = _base_conn()
        apply_ddd_attempts_schema(conn)
        conn.commit()
        return conn

    def test_valid_statuses_accepted(self):
        conn = self._conn()
        record_ddd_attempt(conn, "tt1", DDD_MATCHED)
        record_ddd_attempt(conn, "tt2", DDD_NO_MATCH)
        conn.commit()

    def test_unknown_status_rejected(self):
        conn = self._conn()
        with pytest.raises(ValueError, match="invalid DDD attempt status"):
            record_ddd_attempt(conn, "tt1", "bogus")

    def test_no_source_failure_status_exists(self):
        """By design: a failure writes nothing at all (absence ==
        retryable), so there is deliberately no persisted failure
        status string to accidentally misuse as 'done'."""
        import pipeline.ddd_attempts as mod
        assert "source_failure" not in mod._VALID_STATUSES

    def test_schema_idempotent(self):
        conn = self._conn()
        apply_ddd_attempts_schema(conn)
        conn.commit()


class TestCinemorgueAttemptsColumnContract:
    def _conn(self):
        conn = _base_conn()
        apply_cinemorgue_attempts_schema(conn)
        conn.commit()
        return conn

    def test_valid_statuses_accepted(self):
        conn = self._conn()
        record_cinemorgue_attempt(conn, "tt1", CINEMORGUE_MATCHED)
        record_cinemorgue_attempt(conn, "tt2", CINEMORGUE_NO_MATCH)
        conn.commit()

    def test_unknown_status_rejected(self):
        conn = self._conn()
        with pytest.raises(ValueError, match="invalid Cinemorgue attempt status"):
            record_cinemorgue_attempt(conn, "tt1", "bogus")

    def test_schema_idempotent(self):
        conn = self._conn()
        apply_cinemorgue_attempts_schema(conn)
        conn.commit()


class TestSourceStatusHelpers:
    def test_all_five_helpers_importable_and_callable(self):
        from pipeline.source_status import (
            cinemorgue_title_state,
            ddd_state,
            tmdb_full_detail_state,
            tmdb_identity_state,
            wikidata_full_state,
        )
        conn = _base_conn()
        import pipeline.enrich as enrich
        enrich.ensure_schema(conn)
        conn.execute("INSERT INTO titles (tconst) VALUES ('tt1')")
        conn.commit()

        assert tmdb_identity_state(conn, "tt1") == "unattempted"
        assert tmdb_full_detail_state(conn, "tt1") == "no_tmdb_id"
        assert wikidata_full_state(conn, "tt1") == "not_attempted"
        assert ddd_state(conn, "tt1") == "not_attempted"
        assert cinemorgue_title_state(conn, "tt1") == "not_attempted"

    def test_tmdb_full_detail_state_transitions(self):
        from pipeline.source_status import tmdb_full_detail_state
        conn = _base_conn()
        import pipeline.enrich as enrich
        enrich.ensure_schema(conn)
        conn.execute("INSERT INTO titles (tconst) VALUES ('tt1')")
        conn.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt1', 555)")
        conn.commit()
        assert tmdb_full_detail_state(conn, "tt1") == "semantic_only"

        conn.execute("UPDATE title_enrichment SET enriched_at='2026-01-01T00:00:00+00:00' WHERE tconst='tt1'")
        conn.commit()
        assert tmdb_full_detail_state(conn, "tt1") == "full_enriched"

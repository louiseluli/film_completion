"""Tests for pipeline/enrich.py::resolve_title_tmdb_identity — the
/find-only TMDB identity cache for the full 892,060-title catalog (as
opposed to enrich_title_semantic's find+detail combined, and
enrich_title_full_detail's detail-only requiring an existing tmdb_id)."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.enrich import (
    TMDB_IDENTITY_CACHED_MATCH,
    TMDB_IDENTITY_CACHED_NO_MATCH,
    TMDB_IDENTITY_MATCHED,
    TMDB_IDENTITY_NO_MATCH,
    TMDB_IDENTITY_SOURCE_FAILURE,
    resolve_title_tmdb_identity,
)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);")
    conn.execute("INSERT INTO titles (tconst) VALUES ('tt0000001')")
    conn.commit()
    enrich.ensure_schema(conn)
    yield conn
    conn.close()


def _find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _empty_find_result() -> dict:
    return {"movie_results": []}


class TestFreshResolution:
    def test_successful_match_persisted(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(555)) as m:
            result = resolve_title_tmdb_identity(db, "tt0000001")
        m.assert_called_once_with("tt0000001")
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 555
        row = db.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["tmdb_id"] == 555

    def test_genuine_no_match_persisted(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_empty_find_result()):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_NO_MATCH
        assert result.tmdb_id is None
        row = db.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row is not None
        assert row["tmdb_id"] is None

    def test_source_failure_writes_nothing(self, db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_SOURCE_FAILURE
        assert result.tmdb_id is None
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row is None

    def test_never_calls_tmdb_movie_detail(self, db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(555)),
            mock.patch.object(enrich, "tmdb_movie_detail", side_effect=AssertionError("must not be called")),
        ):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_MATCHED


class TestCacheHitZeroHttp:
    def test_cached_match_makes_zero_http_calls(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', 777)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError("must not be called")):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_CACHED_MATCH
        assert result.tmdb_id == 777

    def test_cached_no_match_makes_zero_http_calls(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', NULL)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError("must not be called")):
            result = resolve_title_tmdb_identity(db, "tt0000001")
        assert result.outcome == TMDB_IDENTITY_CACHED_NO_MATCH
        assert result.tmdb_id is None


class TestForceRefresh:
    def test_force_bypasses_cached_match(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', 777)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(888)) as m:
            result = resolve_title_tmdb_identity(db, "tt0000001", force=True)
        m.assert_called_once()
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 888

    def test_force_bypasses_cached_no_match(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', NULL)")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_find_result(999)) as m:
            result = resolve_title_tmdb_identity(db, "tt0000001", force=True)
        m.assert_called_once()
        assert result.outcome == TMDB_IDENTITY_MATCHED
        assert result.tmdb_id == 999

    def test_force_re_no_match_never_overwrites_existing_real_id(self, db):
        """A later transient re-verification that genuinely comes back
        empty must never regress a previously-good tmdb_id."""
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, overview) VALUES ('tt0000001', 777, 'real data')")
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_empty_find_result()):
            result = resolve_title_tmdb_identity(db, "tt0000001", force=True)
        assert result.outcome == TMDB_IDENTITY_CACHED_MATCH
        row = db.execute("SELECT tmdb_id, overview FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["tmdb_id"] == 777
        assert row["overview"] == "real data"


class TestDoesNotClobberOtherFields:
    def test_matching_only_writes_tmdb_id_column(self, db):
        """A title that already has semantic/full data must not have any
        other column disturbed by a bare identity resolution call."""
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, overview, enriched_at) "
            "VALUES ('tt0000001', 555, 'existing overview', '2026-01-01T00:00:00+00:00')"
        )
        db.commit()
        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=AssertionError):
            resolve_title_tmdb_identity(db, "tt0000001")  # cached match, no call
        row = db.execute("SELECT * FROM title_enrichment WHERE tconst='tt0000001'").fetchone()
        assert row["overview"] == "existing overview"
        assert row["enriched_at"] == "2026-01-01T00:00:00+00:00"

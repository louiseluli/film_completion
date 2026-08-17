"""Tests for pipeline/enrich.py::ddd_lookup_by_imdb / enrich_title_ddd —
the standalone, bulk-safe DDD path (Batch 2). ddd_find_by_imdb and
enrich_title()'s inline DDD block are deliberately left completely
unchanged (still used by the manual "🔄 Fetch metadata" UX) and are not
retested here."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.ddd_attempts import DDD_MATCHED, DDD_NO_MATCH, apply_ddd_attempts_schema, attempt_state
from pipeline.enrich import (
    DDD_LOOKUP_MATCHED,
    DDD_LOOKUP_NO_MATCH,
    DDD_LOOKUP_SOURCE_FAILURE,
    ddd_lookup_by_imdb,
    enrich_title_ddd,
)


def _ddd_media(topics: list[dict]) -> dict:
    return {"topicItemStats": topics}


def _topic(topic_id, yes=1, no=0, category="Violence", name="Someone dies", slug="someone-dies", comment=""):
    return {
        "TopicId": topic_id, "yesSum": yes, "noSum": no,
        "TopicCategory": {"name": category}, "doesName": name, "slug": slug, "comment": comment,
    }


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, startYear INTEGER, genres TEXT);")
    conn.execute("INSERT INTO titles (tconst, primaryTitle, startYear) VALUES ('tt0000001', 'Alpha Movie', 2000)")
    conn.commit()
    enrich.ensure_schema(conn)
    yield conn
    conn.close()


class TestDDDLookupByImdbStructuredResult:
    def test_search_failure_is_source_failure(self):
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_SOURCE_FAILURE

    def test_genuine_no_match_after_full_search(self):
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_NO_MATCH

    def test_exact_imdb_match(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_MATCHED
        assert result.media_id == 42
        assert result.data["topicItemStats"] == [_topic(1)]

    def test_media_fetch_failure_after_match_is_source_failure_not_no_match(self):
        """The exact ambiguity this fixes: the old code's bare None
        return could not tell a genuine media-fetch failure apart from
        no match at all."""
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=None),
        ):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_SOURCE_FAILURE
        assert result.status != DDD_LOOKUP_NO_MATCH


class TestEnrichTitleDDDDataPreservation:
    """The real defect: enrich_title() unconditionally deletes
    title_triggers before knowing DDD's outcome. This must never happen
    here — a delete only ever follows a confirmed non-failure result."""

    def test_source_failure_preserves_existing_triggers_exactly(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 1, 'Violence', 'Someone dies', 'yes')"
        )
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_SOURCE_FAILURE
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["topic_id"] == 1

    def test_confirmed_match_replaces_triggers(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 999, 'Stale', 'stale topic', 'yes')"
        )
        db.commit()
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1, yes=5, no=1)])),
        ):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED
        assert result.topic_count == 1
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["topic_id"] == 1
        assert rows[0]["result"] == "yes"

    def test_confirmed_no_match_legitimately_clears_stale_triggers(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 999, 'Stale', 'stale topic', 'yes')"
        )
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_NO_MATCH
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0

    def test_no_no_yes_result_classification(self, db):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([
                _topic(1, yes=5, no=1), _topic(2, yes=1, no=5), _topic(3, yes=2, no=2),
            ])),
        ):
            enrich_title_ddd(db, "tt0000001")
        rows = {r["topic_id"]: r["result"] for r in db.execute("SELECT topic_id, result FROM title_triggers WHERE tconst='tt0000001'")}
        assert rows[1] == "yes"
        assert rows[2] == "no"
        assert rows[3] == "unknown"


class TestDDDDurableCache:
    def test_matched_cached_zero_http_on_resume(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            enrich_title_ddd(db, "tt0000001")
        assert attempt_state(db, "tt0000001") == DDD_MATCHED
        with mock.patch.object(enrich, "ddd_search", side_effect=AssertionError("must not be called")):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED

    def test_no_match_cached_zero_http_on_resume(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            enrich_title_ddd(db, "tt0000001")
        assert attempt_state(db, "tt0000001") == DDD_NO_MATCH
        with mock.patch.object(enrich, "ddd_search", side_effect=AssertionError("must not be called")):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_NO_MATCH

    def test_source_failure_not_cached_stays_retryable(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            enrich_title_ddd(db, "tt0000001")
        from pipeline.ddd_attempts import DDD_NOT_ATTEMPTED
        assert attempt_state(db, "tt0000001") == DDD_NOT_ATTEMPTED
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}) as m:
            result = enrich_title_ddd(db, "tt0000001")
        m.assert_called_once()
        assert result.outcome == DDD_LOOKUP_NO_MATCH

    def test_force_bypasses_cache(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            enrich_title_ddd(db, "tt0000001")
        with mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}) as m, \
             mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])):
            result = enrich_title_ddd(db, "tt0000001", force=True)
        m.assert_called_once()
        assert result.outcome == DDD_LOOKUP_MATCHED

    def test_works_correctly_without_cache_table_installed(self, db):
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_NO_MATCH


class TestDDDIndependentOfOtherSources:
    def test_runs_without_tmdb_or_wikidata_data(self, db):
        """No title_enrichment row exists at all — DDD must not require it."""
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED

    def test_title_enrichment_untouched(self, db):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            enrich_title_ddd(db, "tt0000001")
        assert db.execute("SELECT COUNT(*) FROM title_enrichment").fetchone()[0] == 0

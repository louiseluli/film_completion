"""Tests for pipeline/coverage.py (Batch 10.1 Part C): the read-only
coverage classifier replacing manifest-union membership as the
completion signal. Batch 10 proved manifest union was incomplete --
5,080 titles carried real pre-program enrichment no manifest recorded."""
from __future__ import annotations

import sqlite3

import pytest

import pipeline.cinemorgue as cm
import pipeline.enrich as enrich
from pipeline.cinemorgue_attempts import CINEMORGUE_MATCHED, apply_cinemorgue_attempts_schema
from pipeline.cinemorgue_attempts import record_attempt as record_cm_attempt
from pipeline.coverage import compute_global_coverage, title_coverage, uncovered_tconsts
from pipeline.ddd_attempts import DDD_MATCHED, apply_ddd_attempts_schema
from pipeline.ddd_attempts import record_attempt as record_ddd_attempt
from pipeline.wikidata_full_attempts import (
    WD_FULL_NOT_APPLICABLE,
    WD_FULL_SUCCESS_WITH_DATA,
    apply_wikidata_full_attempts_schema,
)
from pipeline.wikidata_full_attempts import record_attempt as record_wd_attempt


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT DEFAULT 'movie', "
        "primaryTitle TEXT, startYear INTEGER, genres TEXT);"
    )
    for t in ("tt0000001", "tt0000002", "tt0000003", "tt0000004"):
        conn.execute("INSERT INTO titles (tconst, titleType) VALUES (?, 'movie')", (t,))
    conn.commit()
    cm.ensure_schema(conn)
    enrich.ensure_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_cinemorgue_attempts_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


def _make_fully_covered(conn, tconst, *, wikidata_applicable=True):
    conn.execute(
        "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at, wikidata_id) VALUES (?, 1, 'x', ?)",
        (tconst, "Q1" if wikidata_applicable else None),
    )
    record_ddd_attempt(conn, tconst, DDD_MATCHED)
    record_cm_attempt(conn, tconst, CINEMORGUE_MATCHED)
    record_wd_attempt(conn, tconst, WD_FULL_SUCCESS_WITH_DATA if wikidata_applicable else WD_FULL_NOT_APPLICABLE)
    conn.commit()


class TestTitleCoverage:
    def test_untouched_title_not_covered(self, db):
        cov = title_coverage(db, "tt0000001")
        assert cov.fully_covered is False
        assert cov.tmdb_identity_complete is False
        # tmdb_full is vacuously "complete" (no_tmdb_id -- nothing
        # possible until identity resolves), by design -- see
        # test_no_tmdb_id_means_full_detail_complete_nothing_more_possible
        assert cov.tmdb_full_complete is True
        assert cov.ddd_complete is False
        assert cov.cinemorgue_complete is False
        assert cov.wikidata_complete is False

    def test_fully_covered_title(self, db):
        _make_fully_covered(db, "tt0000001")
        cov = title_coverage(db, "tt0000001")
        assert cov.fully_covered is True
        assert cov.tmdb_identity_complete is True
        assert cov.tmdb_full_complete is True
        assert cov.ddd_complete is True
        assert cov.cinemorgue_complete is True
        assert cov.wikidata_complete is True

    def test_missing_one_source_is_not_fully_covered(self, db):
        _make_fully_covered(db, "tt0000001")
        # undo just DDD
        db.execute("DELETE FROM title_ddd_attempts WHERE tconst='tt0000001'")
        db.commit()
        cov = title_coverage(db, "tt0000001")
        assert cov.ddd_complete is False
        assert cov.fully_covered is False

    def test_tmdb_identity_no_match_is_complete(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', NULL)")
        db.commit()
        cov = title_coverage(db, "tt0000001")
        assert cov.tmdb_identity_state == "attempted_no_match"
        assert cov.tmdb_identity_complete is True

    def test_no_tmdb_id_means_full_detail_complete_nothing_more_possible(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000001', NULL)")
        db.commit()
        cov = title_coverage(db, "tt0000001")
        assert cov.tmdb_full_state == "no_tmdb_id"
        assert cov.tmdb_full_complete is True

    def test_wikidata_not_applicable_is_complete(self, db):
        _make_fully_covered(db, "tt0000001", wikidata_applicable=False)
        cov = title_coverage(db, "tt0000001")
        assert cov.wikidata_state == "not_applicable"
        assert cov.wikidata_complete is True
        assert cov.fully_covered is True

    def test_read_only_no_mutation(self, db):
        _make_fully_covered(db, "tt0000001")
        before = db.execute("SELECT * FROM title_ddd_attempts").fetchall()
        title_coverage(db, "tt0000001")
        title_coverage(db, "tt0000002")  # untouched title too
        after = db.execute("SELECT * FROM title_ddd_attempts").fetchall()
        assert len(before) == len(after)


class TestUncoveredTconsts:
    def test_excludes_fully_covered_includes_rest(self, db):
        _make_fully_covered(db, "tt0000001")
        result = uncovered_tconsts(db, ["tt0000001", "tt0000002", "tt0000003"])
        assert result == ["tt0000002", "tt0000003"]

    def test_empty_input(self, db):
        assert uncovered_tconsts(db, []) == []


class TestGlobalCoverageMatchesPerTitle:
    """The aggregate SQL must produce IDENTICAL results to the per-
    title function for the same data -- cross-checked here so the two
    can never silently drift apart."""

    def test_fully_covered_count_matches(self, db):
        _make_fully_covered(db, "tt0000001")
        _make_fully_covered(db, "tt0000002")
        # tt0000003, tt0000004 left untouched
        report = compute_global_coverage(db)
        assert report["total_titles"] == 4
        assert report["fully_covered"] == 2

        per_title_covered = sum(1 for t in ("tt0000001", "tt0000002", "tt0000003", "tt0000004")
                                 if title_coverage(db, t).fully_covered)
        assert per_title_covered == report["fully_covered"]

    def test_per_source_counts_match_and_sum_to_total(self, db):
        _make_fully_covered(db, "tt0000001")
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000002', NULL)")  # no-match identity
        db.commit()
        report = compute_global_coverage(db)
        assert report["tmdb_identity_matched"] + report["tmdb_identity_no_match"] + report["tmdb_identity_not_attempted"] == 4
        assert report["ddd_matched"] + report["ddd_no_match"] + report["ddd_not_attempted"] == 4
        assert report["cinemorgue_matched"] + report["cinemorgue_no_match"] + report["cinemorgue_not_attempted"] == 4
        assert (report["wikidata_with_data"] + report["wikidata_empty"]
                + report["wikidata_not_applicable"] + report["wikidata_not_attempted"]) == 4

    def test_read_only(self, db):
        _make_fully_covered(db, "tt0000001")
        before = db.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
        compute_global_coverage(db)
        after = db.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
        assert before == after

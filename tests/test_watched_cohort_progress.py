import pytest

from pilot.identity_review import confirm_identity, get_current_correction, undo_correction
from pilot.watched_cohort_progress import (
    _available_data_counts,
    _identity_resolution_counts,
    _source_snapshots,
    build_watched_cohort_progress,
)
from tests.conftest import requires_pg


@requires_pg
class TestIdentityResolutionCounts:
    def test_unresolved_mention_is_counted(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('fixture-cohort-snap', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('fixture-cohort-snap', 't1', "
            "'Fixture Cohort Page', 'title', 0, 'x', 'x') RETURNING id",
        )
        source_page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, 'tt9000001', 'matched', "
            "'Fixture Cohort Page', 2000, 'title_year_exact', 0.9)",
            (source_page_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Fixture Cohort Actor', 'Fixture Role')",
            (source_page_id,),
        )
        pg_conn.commit()
        try:
            result = _identity_resolution_counts(cur, ["tt9000001"])
            assert result["unresolved_mention_pairs"] >= 1
            assert result["titles_with_unresolved_mentions"] >= 1
        finally:
            cur.execute("DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id=%s", (source_page_id,))
            cur.execute("DELETE FROM cinemorgue.title_matches WHERE source_page_id=%s", (source_page_id,))
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (source_page_id,))
            pg_conn.commit()

    def test_bulk_current_correction_matches_per_pair_helper(self, pg_conn):
        """The bulk COUNT query in _identity_resolution_counts must agree,
        pair for pair, with calling get_current_correction once per pair
        -- it's a hand-derived SQL equivalent of that function's
        _reduce_to_current logic, not a reimplementation from scratch,
        so this is the check that it actually agrees."""
        cur = pg_conn.cursor()
        confirm_identity(cur, "Fixture Cohort Person A", "tt9000001", "nm9000001", note="fixture")
        confirm_identity(cur, "Fixture Cohort Person B", "tt9000002", "nm9000002", note="fixture")
        correction_id_b = get_current_correction(cur, "Fixture Cohort Person B", "tt9000002")["correction_id"]
        undo_correction(cur, correction_id_b)
        pg_conn.commit()
        try:
            before = _identity_resolution_counts(cur, ["tt9000001", "tt9000002"])["confirmed_identity_pairs"]
            assert get_current_correction(cur, "Fixture Cohort Person A", "tt9000001") is not None
            assert get_current_correction(cur, "Fixture Cohort Person B", "tt9000002") is None
            # A confirmed (A) + an undone (B) -> bulk count must be exactly 1.
            assert before == 1
        finally:
            cur.execute("DELETE FROM personal.identity_corrections WHERE tconst IN ('tt9000001', 'tt9000002')")
            pg_conn.commit()


@requires_pg
class TestSourceSnapshots:
    def test_reports_the_pinned_cinemorgue_snapshot_and_imdb_snapshot_id(self, pg_conn):
        cur = pg_conn.cursor()
        result = _source_snapshots(cur)
        assert "pinned_imdb_name_basics_snapshot_id" in result
        assert "note" in result and "source_absent" in result["note"]
        # The fixture test DB may or may not have a seeded snapshot row,
        # but the key must always be present either way.
        assert "cinemorgue" in result


@requires_pg
class TestAvailableDataCounts:
    def test_counts_zero_for_titles_with_no_cinemorgue_data(self, pg_conn):
        cur = pg_conn.cursor()
        result = _available_data_counts(cur, ["tt9000099"])
        assert result["titles_with_any_cinemorgue_claim"] == 0
        assert result["titles_with_any_death_event"] == 0
        assert result["disputed_events_pending_review"] == 0


@requires_pg
class TestBuildWatchedCohortProgress:
    def test_shape_and_internal_consistency(self, pg_conn):
        cur = pg_conn.cursor()
        report = build_watched_cohort_progress(cur, unresolved_queue_limit=5)
        for key in ("watched_total", "source_snapshots", "concepts", "sources", "processing_completion",
                    "identity_resolution", "available_data", "enrichment_field_matrix",
                    "unresolved_evidence_queue", "note"):
            assert key in report
        assert isinstance(report["watched_total"], int)
        status_counts = {
            k: v for k, v in report["processing_completion"].items()
            if k != "raw_coverage_state_film_vs_actor_page"
        }
        assert sum(status_counts.values()) == report["watched_total"]
        assert len(report["unresolved_evidence_queue"]) <= 5
        current = report["enrichment_field_matrix"]["current_live_coverage"]
        assert sum(current["plot_text"].values()) == report["watched_total"]
        assert "frozen_feature_build_coverage" in report["enrichment_field_matrix"]
        assert "does NOT mean every character" in report["note"]

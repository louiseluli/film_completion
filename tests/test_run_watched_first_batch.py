import json

import pytest

from pipeline.postgres.run_watched_first_batch import (
    _diff_evidence,
    _evidence_snapshot,
    _previously_processed_tconsts,
    before_state,
    select_manifest,
)
from tests.conftest import requires_pg


class TestPreviouslyProcessedTconsts:
    def test_reads_every_manifest_in_the_directory(self, tmp_path, monkeypatch):
        (tmp_path / "watched_first_batchA_manifest.json").write_text(json.dumps([{"tconst": "tt1"}, {"tconst": "tt2"}]))
        (tmp_path / "watched_first_batchB_manifest.json").write_text(json.dumps([{"tconst": "tt3"}]))
        (tmp_path / "watched_first_batchB_report.json").write_text(json.dumps({"ignored": True}))  # not a manifest
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        assert _previously_processed_tconsts() == {"tt1", "tt2", "tt3"}

    def test_empty_directory_returns_empty_set(self, tmp_path, monkeypatch):
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        assert _previously_processed_tconsts() == set()


@requires_pg
class TestSelectManifest:
    def test_excludes_previously_processed_tconsts(self, pg_conn, tmp_path, monkeypatch):
        cur = pg_conn.cursor()
        (tmp_path / "watched_first_batchfixture_manifest.json").write_text(json.dumps([{"tconst": "tt9000001"}]))
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))

        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES ('tt9000001', 'processing_incomplete') "
            "ON CONFLICT (tconst) DO UPDATE SET coverage_state='processing_incomplete'",
        )
        cur.execute("INSERT INTO personal.users (user_id, email, external_id) OVERRIDING SYSTEM VALUE "
                    "VALUES (1, 'x@example.com', gen_random_uuid()) ON CONFLICT (user_id) DO NOTHING")
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (1, 'tt9000001', now(), 'watched', 'pytest-fixture')",
        )
        pg_conn.commit()
        try:
            result = select_manifest(cur, 50)
            assert "tt9000001" not in {m["tconst"] for m in result}
        finally:
            cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=1")
            cur.execute("DELETE FROM personal.users WHERE user_id=1")
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000001'",
            )
            pg_conn.commit()

    def test_respects_size_limit(self, tmp_path, monkeypatch, pg_conn):
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        cur = pg_conn.cursor()
        result = select_manifest(cur, 1)
        assert len(result) <= 1


@requires_pg
class TestBeforeState:
    def test_counts_unresolved_mentions_and_status_for_an_explicit_tconst_list(self, pg_conn):
        cur = pg_conn.cursor()
        result = before_state(cur, ["tt9000001"])
        assert "unresolved_mentions" in result
        assert "status_distribution" in result
        assert isinstance(result["unresolved_mentions"], int)

    def test_empty_tconst_list_returns_zero(self, pg_conn):
        cur = pg_conn.cursor()
        result = before_state(cur, [])
        assert result["unresolved_mentions"] == 0
        assert result["status_distribution"] == {}


class TestDiffEvidence:
    """Unit tests against hand-built snapshots -- no DB needed. These
    exercise the actual bug point 2 was raised against: claims_inserted/
    death_events_inserted are gross rewrite counts (every row in scope
    gets deleted and reinserted on every reconciliation pass), so a
    real net delta has to be computed from a stable identity key
    (nconst, tconst, character_name), never from row counts or ids."""

    def test_a_brand_new_fact_counts_as_newly_acquired(self):
        before = {}
        after = {("nm1", "tt1", "Guard"): {"death_depiction": "permanent_death", "finality": "permanent",
                                            "certainty": "confirmed", "canonical_outcome": "dies"}}
        diff = _diff_evidence(before, after)
        assert diff["net_evidence_delta"] == 1
        assert diff["newly_acquired_evidence_count"] == 1
        assert diff["changed_classification_count"] == 0

    def test_an_unchanged_fact_rewritten_by_the_rebuild_is_not_newly_acquired(self):
        fact = {"death_depiction": "permanent_death", "finality": "permanent",
                 "certainty": "confirmed", "canonical_outcome": "dies"}
        before = {("nm1", "tt1", "Guard"): dict(fact)}
        after = {("nm1", "tt1", "Guard"): dict(fact)}
        diff = _diff_evidence(before, after)
        assert diff["net_evidence_delta"] == 0
        assert diff["newly_acquired_evidence_count"] == 0
        assert diff["changed_classification_count"] == 0
        assert diff["rewritten_unchanged_count"] == 1

    def test_a_reclassified_fact_is_counted_separately_from_newly_acquired(self):
        before = {("nm1", "tt1", "Guard"): {"death_depiction": "apparent_death", "finality": "permanent",
                                             "certainty": "possible", "canonical_outcome": "dies"}}
        after = {("nm1", "tt1", "Guard"): {"death_depiction": "permanent_death", "finality": "permanent",
                                            "certainty": "confirmed", "canonical_outcome": "dies"}}
        diff = _diff_evidence(before, after)
        assert diff["net_evidence_delta"] == 0
        assert diff["newly_acquired_evidence_count"] == 0
        assert diff["changed_classification_count"] == 1
        assert diff["changed_classifications"][0]["nconst"] == "nm1"

    @requires_pg
    def test_evidence_snapshot_reads_real_death_events_for_the_given_tconsts(self, pg_conn):
        cur = pg_conn.cursor()
        assert _evidence_snapshot(cur, []) == {}
        result = _evidence_snapshot(cur, ["tt9000099"])
        assert isinstance(result, dict)

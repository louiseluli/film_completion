"""Persisted, resumable recovery batches: which titles were audited
against which snapshot + resolver version, and never re-selecting
unchanged cases. Runs against the *_test database only."""
import json

import pytest

from pipeline.postgres import expand_source_absent_recovery as mod
from pipeline.postgres.source_absent_audit import AUDIT_RESOLVER_VERSION, PRIOR_AUDIT_RESOLVER_VERSION
from tests.conftest import requires_pg

SNAP = "pytest-batch-snap"
TCONSTS = [f"tt90000{i:02d}" for i in range(1, 9)]   # 8 fixture titles, all with a real start_year


@pytest.fixture
def seeded(pg_conn):
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-batches@example.com') RETURNING user_id")
    user_id = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now() + interval '1 day')", (SNAP,),
    )
    cur.executemany(
        "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
        "VALUES (%s, %s, now(), 'watched', 'fixture')", [(user_id, t) for t in TCONSTS],
    )
    cur.executemany(
        "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES (%s, 'source_absent') "
        "ON CONFLICT (tconst) DO UPDATE SET coverage_state='source_absent'", [(t,) for t in TCONSTS],
    )
    pg_conn.commit()
    yield cur
    pg_conn.rollback()
    cur.execute("DELETE FROM cinemorgue.source_absent_audit_log WHERE snapshot_id=%s", (SNAP,))
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (SNAP,))
    cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
    cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
    cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst = ANY(%s)",
                (TCONSTS,))
    pg_conn.commit()


def _fake_process(classification="no_evidence_found"):
    def fake(conn, cur, tconst, candidate_pages):
        return {"tconst": tconst, "classification": classification, "title_page_candidates": [],
                "actor_page_hits": [], "conflicting_evidence_excluded": []}
    return fake


@requires_pg
class TestPersistedBatches:
    def test_a_batch_logs_every_title_and_the_next_batch_never_reselects_them(self, pg_conn, seeded, monkeypatch):
        monkeypatch.setattr(mod, "process_title", _fake_process())
        first = mod.run_batch(pg_conn, "t-batch-1", size=3)
        assert first["selected"] == 3 and first["snapshot_id"] == SNAP
        assert first["resolver_version"] == AUDIT_RESOLVER_VERSION
        seeded.execute("SELECT tconst FROM cinemorgue.source_absent_audit_log WHERE snapshot_id=%s", (SNAP,))
        assert {r[0] for r in seeded.fetchall()} == set(first["sample_tconsts"])

        second = mod.run_batch(pg_conn, "t-batch-2", size=3)
        assert not set(second["sample_tconsts"]) & set(first["sample_tconsts"])

        third = mod.run_batch(pg_conn, "t-batch-3", size=10)   # only the 2 left
        assert len(third["sample_tconsts"]) == 2
        assert not set(third["sample_tconsts"]) & (set(first["sample_tconsts"]) | set(second["sample_tconsts"]))

        fourth = mod.run_batch(pg_conn, "t-batch-4", size=10)
        assert fourth["selected"] == 0   # nothing unchanged is ever picked again

    def test_a_title_audited_under_an_older_resolver_is_not_previously_unaudited_unless_asked(self, pg_conn, seeded):
        mod.log_audit(seeded, TCONSTS[0], SNAP, PRIOR_AUDIT_RESOLVER_VERSION, "no_evidence_found", "old", {})
        pg_conn.commit()
        assert TCONSTS[0] in mod.audited_tconsts(seeded, SNAP)
        assert TCONSTS[0] not in mod.audited_tconsts(seeded, SNAP, current_version_only=True)

    def test_a_new_snapshot_makes_titles_eligible_again(self, pg_conn, seeded):
        mod.log_audit(seeded, TCONSTS[0], SNAP, AUDIT_RESOLVER_VERSION, "no_evidence_found", "x", {})
        pg_conn.commit()
        assert TCONSTS[0] in mod.audited_tconsts(seeded, SNAP)
        assert TCONSTS[0] not in mod.audited_tconsts(seeded, "some-other-snapshot")

    def test_classifications_are_reported_separately(self, pg_conn, seeded, monkeypatch):
        outcomes = {}

        def fake(conn, cur, tconst, candidate_pages):
            cls = ["recoverable_matching_gap", "unresolved_possible_match", "no_evidence_found"][len(outcomes) % 3]
            outcomes[tconst] = cls
            res = {"tconst": tconst, "classification": cls, "title_page_candidates": [], "actor_page_hits": [],
                   "conflicting_evidence_excluded": []}
            if cls == "recoverable_matching_gap":
                res["before_after"] = {"before": {"claims": {}, "events": {}, "status": {tconst: "source_absent"}},
                                       "after": {"claims": {tconst: 2}, "events": {tconst: 1},
                                                 "status": {tconst: "person_claims_only"}}}
                res["imported"] = True
            return res
        monkeypatch.setattr(mod, "process_title", fake)
        report = mod.run_batch(pg_conn, "t-sep", size=6)
        assert len(report["recoverable"]) == 2 and len(report["ambiguous_leads"]) == 2
        assert report["no_evidence_count"] == 2
        assert report["assertions_added"] == 4 and report["events_added"] == 2

    def test_backfill_records_prior_rounds_under_the_prior_version_and_is_idempotent(self, pg_conn, seeded, tmp_path):
        path = tmp_path / "prior.json"
        path.write_text(json.dumps({
            "sample_tconsts": [TCONSTS[0], TCONSTS[1], TCONSTS[2], "tt0000000"],
            "recovered": [{"tconst": TCONSTS[0]}], "unresolved_leads": [{"tconst": TCONSTS[1]}],
        }))
        n1 = mod.backfill_prior_audits(pg_conn, str(path))
        n2 = mod.backfill_prior_audits(pg_conn, str(path))
        assert n1 == n2 == 3     # tt0000000 is not a catalog title, so it is skipped, not invented
        seeded.execute("SELECT tconst, classification, resolver_version FROM cinemorgue.source_absent_audit_log "
                       "WHERE snapshot_id=%s ORDER BY tconst", (SNAP,))
        rows = seeded.fetchall()
        assert rows == [(TCONSTS[0], "recoverable_matching_gap", PRIOR_AUDIT_RESOLVER_VERSION),
                        (TCONSTS[1], "unresolved_possible_match", PRIOR_AUDIT_RESOLVER_VERSION),
                        (TCONSTS[2], "no_evidence_found", PRIOR_AUDIT_RESOLVER_VERSION)]

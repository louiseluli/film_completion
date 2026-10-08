import json

import pytest

from pipeline.postgres.run_watched_first_batch import _previously_processed_tconsts, before_state, select_manifest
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

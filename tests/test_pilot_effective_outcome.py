import pytest

from pilot.effective_outcome import effective_outcome_for_pair
from pilot.manual_enrichment import save_observation
from tests.conftest import requires_pg

TCONST = "tt9000001"
NCONST = "nm9000001"


@requires_pg
class TestEffectiveOutcome:
    @pytest.fixture
    def fixture_user(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-eo@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        pg_conn.commit()
        yield user_id
        cur.execute("DELETE FROM personal.manual_death_observations WHERE user_id=%s", (user_id,))
        cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
        pg_conn.commit()

    def _clear_manual(self, cur):
        cur.execute("DELETE FROM personal.manual_death_observations WHERE tconst=%s AND nconst=%s", (TCONST, NCONST))
        cur.connection.commit()

    def test_no_evidence_either_side(self, pg_conn):
        cur = pg_conn.cursor()
        self._clear_manual(cur)
        result = effective_outcome_for_pair(cur, TCONST, "nm9000002")
        assert result["state"] == "no_evidence"
        assert result["effective_outcome"] is None

    def test_manual_only_dies(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        self._clear_manual(cur)
        try:
            save_observation(cur, fixture_user, TCONST, nconst=NCONST, outcome="dies")
            result = effective_outcome_for_pair(cur, TCONST, NCONST)
            assert result["state"] == "manual_only"
            assert result["effective_outcome"] == "dies"
        finally:
            self._clear_manual(cur)

    def test_manual_marked_unclear_never_becomes_a_settled_fact(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        self._clear_manual(cur)
        try:
            save_observation(cur, fixture_user, TCONST, nconst=NCONST, outcome="unclear")
            result = effective_outcome_for_pair(cur, TCONST, NCONST)
            assert result["state"] == "manual_marked_unclear"
            assert result["effective_outcome"] is None
        finally:
            self._clear_manual(cur)

    def test_conflict_between_cinemorgue_and_manual_is_never_silently_resolved(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        self._clear_manual(cur)
        # Insert a real settled_death-shaped Cinemorgue event for this pair.
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-eo-conflict', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-eo-conflict', 't1', 'Fixture', 'title', 0, "
            "'x', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, 'Role', 'dies', 'x') RETURNING claim_id",
            (page_id, TCONST, NCONST),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
            "canonical_outcome, event_scope, finality) VALUES (%s, %s, %s, 'Role', 'confirmed', 'dies', "
            "'main_story', 'permanent')",
            (claim_id, NCONST, TCONST),
        )
        pg_conn.commit()
        try:
            save_observation(cur, fixture_user, TCONST, nconst=NCONST, outcome="survives")
            result = effective_outcome_for_pair(cur, TCONST, NCONST)
            assert result["state"] == "conflict"
            assert result["effective_outcome"] is None
            assert result["cinemorgue_outcome"] == "dies"
            assert result["manual_outcome"] == "survives"
        finally:
            self._clear_manual(cur)
            cur.execute("DELETE FROM cinemorgue.death_events WHERE claim_id=%s", (claim_id,))
            cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE claim_id=%s", (claim_id,))
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-eo-conflict'")
            pg_conn.commit()

    def test_agreement_between_both_sources(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        self._clear_manual(cur)
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-eo-agree', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-eo-agree', 't1', 'Fixture', 'title', 0, "
            "'x', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, 'Role', 'dies', 'x') RETURNING claim_id",
            (page_id, TCONST, NCONST),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
            "canonical_outcome, event_scope, finality) VALUES (%s, %s, %s, 'Role', 'confirmed', 'dies', "
            "'main_story', 'permanent')",
            (claim_id, NCONST, TCONST),
        )
        pg_conn.commit()
        try:
            save_observation(cur, fixture_user, TCONST, nconst=NCONST, outcome="dies")
            result = effective_outcome_for_pair(cur, TCONST, NCONST)
            assert result["state"] == "agreement"
            assert result["effective_outcome"] == "dies"
        finally:
            self._clear_manual(cur)
            cur.execute("DELETE FROM cinemorgue.death_events WHERE claim_id=%s", (claim_id,))
            cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE claim_id=%s", (claim_id,))
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-eo-agree'")
            pg_conn.commit()

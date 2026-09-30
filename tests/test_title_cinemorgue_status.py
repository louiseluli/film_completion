"""reporting.title_cinemorgue_status collapses the two legacy
Cinemorgue coverage vocabularies (title_coverage's checked/not_checked/
no_information and title_snapshot_attempts' seven-state machine) into
one canonical six-state model for reporting. Each test below exercises
one real transition using a fixture title, entirely inside a
transaction the pg_conn fixture rolls back -- nothing here is ever
committed, so the isolated test database returns to its seeded state
after every test regardless of ordering.
"""
import pytest

from tests.conftest import requires_pg


@requires_pg
class TestCanonicalCinemorgueStatus:
    def _status(self, cur, tconst):
        cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (tconst,))
        return cur.fetchone()[0]

    def test_not_attempted_is_not_checked(self, pg_conn):
        # Owns its own title rather than scanning the shared seed for
        # one still at 'not_attempted' -- other tests in this run may
        # already have moved every seed title on to a different state,
        # and this behavior is important enough to not skip over.
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO core.titles (tconst, title_type, primary_title, original_title, start_year, snapshot_id) "
            "VALUES ('tt9000099', 'movie', 'Fixture Feature Ninety-Nine', 'Fixture Feature Ninety-Nine', 2010, "
            "'fixture-snapshot')",
        )
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES ('tt9000099', 'not_attempted')",
        )
        assert self._status(cur, "tt9000099") == "not_checked"

    def test_source_absent_passes_through(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='source_absent' WHERE tconst='tt9000001'")
        assert self._status(cur, "tt9000001") == "source_absent"

    def test_matched_with_claims_and_no_dispute_is_complete(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='matched_checked' WHERE tconst='tt9000002'")
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, downloaded_at) "
            "VALUES ('status-fixture', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('status-fixture', 't1', 'Fixture Feature Two (1994)', "
            "'title', 0, 'x', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, character_name, outcome_claimed, "
            "original_text_excerpt) VALUES (%s, 'tt9000002', 'Someone', 'dies', 'Dies.')",
            (page_id,),
        )
        assert self._status(cur, "tt9000002") == "complete"

    def test_matched_with_zero_claims_is_page_matched_no_death_information(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='matched_checked' WHERE tconst='tt9000003'")
        assert self._status(cur, "tt9000003") == "page_matched_no_death_information"

    def test_processing_incomplete_is_incomplete_unresolved_people(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='processing_incomplete' WHERE tconst='tt9000004'")
        assert self._status(cur, "tt9000004") == "incomplete_unresolved_people"

    def test_person_claims_only_is_incomplete_unresolved_people(self, pg_conn):
        # The title's own page was never matched, but a cast member's
        # person page still produced a real outcome_claims row for
        # them -- title coverage stays incomplete even though actor-
        # level coverage for that specific person is real.
        cur = pg_conn.cursor()
        cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='person_claims_only' WHERE tconst='tt9000005'")
        assert self._status(cur, "tt9000005") == "incomplete_unresolved_people"

    def test_disputed_event_forces_manual_review_even_when_otherwise_complete(self, pg_conn):
        # manual_review must win regardless of how "done" everything
        # else about the title looks -- this is the whole point of
        # having it override rather than compete with 'complete'.
        cur = pg_conn.cursor()
        cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='matched_checked' WHERE tconst='tt9000006'")
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, downloaded_at) "
            "VALUES ('status-fixture-2', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('status-fixture-2', 't1', 'Fixture Feature Six (1968)', "
            "'title', 0, 'x', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, outcome_claimed, "
            "original_text_excerpt, manual_verification_status) "
            "VALUES (%s, 'tt9000006', 'nm9000001', 'Someone', 'dies', 'Dies.', 'disputed') RETURNING claim_id",
            (page_id,),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, "
            "certainty, finality, medium, event_scope, method_raw, death_depiction, canonical_outcome) "
            "VALUES (%s, 'nm9000001', 'tt9000006', 'Someone', 'Dies.', 'disputed', 'permanent', 'film', "
            "'main_story', 'Dies.', 'permanent_death', 'dies')",
            (claim_id,),
        )
        assert self._status(cur, "tt9000006") == "manual_review"

"""Whole-database invariants for the Cinemorgue pipeline -- cross-
checks that must hold true of a FULLY-RECONCILED dataset, not just of
individual functions in isolation. Each of these corresponds to a
specific correctness guarantee the W1 validation pass exists to
verify: coverage-state completeness, grain-consistent unresolved
counts, outcome/attempt-state alignment, conflict-guard enforcement,
and manual-override durability.

These run against whatever FILM_COMPLETION_TEST_DATABASE_URL points
to, like every other Postgres test -- never against the real
film_completion_v2. Against the small deterministic seed
(tests/fixtures/seed_test_db.sql), most assertions here hold trivially
(0 == 0, or the test skips because a real-data fixture like the
Hellraiser page isn't present) since there's no real Cinemorgue
reconciliation output to check yet. They become meaningfully
non-trivial when FILM_COMPLETION_TEST_DATABASE_URL is pointed at a
*_test-suffixed database seeded from a real, fully-reconciled snapshot
for exactly this purpose.
"""
import pytest

from pipeline.postgres.cinemorgue_reconcile import resolve_all_pages
from tests.conftest import requires_pg


@requires_pg
class TestCoverageStateCompleteness:
    def test_title_snapshot_attempts_covers_every_watched_title_exactly_once(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) FROM core.titles")
        cohort_size = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM cinemorgue.title_snapshot_attempts")
        attempts_count = cur.fetchone()[0]
        assert attempts_count == cohort_size

        cur.execute(
            "SELECT count(*) FROM core.titles t WHERE NOT EXISTS "
            "(SELECT 1 FROM cinemorgue.title_snapshot_attempts tsa WHERE tsa.tconst = t.tconst)",
        )
        assert cur.fetchone()[0] == 0

        cur.execute("SELECT count(DISTINCT tconst) FROM cinemorgue.title_snapshot_attempts")
        assert cur.fetchone()[0] == cohort_size   # exactly once each, never duplicated


@requires_pg
class TestUnresolvedGrainConsistency:
    def test_unresolved_counts_reconcile_across_grains(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) FROM cinemorgue.unresolved_mentions")
        mention_rows = cur.fetchone()[0]
        cur.execute("""
            SELECT count(DISTINCT (um.mentioned_name, tm.tconst)) FROM cinemorgue.unresolved_mentions um
            JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
            JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id WHERE tm.tconst IS NOT NULL
        """)
        distinct_pairs = cur.fetchone()[0]
        cur.execute("SELECT count(DISTINCT mentioned_name) FROM cinemorgue.unresolved_mentions")
        distinct_names = cur.fetchone()[0]

        # distinct pairs can never exceed raw mention rows (each pair
        # comes from at least one row), and distinct names can never
        # exceed distinct pairs (each name maps to >=1 pair)
        assert distinct_pairs <= mention_rows
        assert distinct_names <= distinct_pairs

    def test_active_person_identity_candidates_do_not_exceed_current_unresolved_pairs(self, pg_conn):
        # person_identity_candidates accumulates historical rows across
        # reruns -- only rows for pairs STILL in unresolved_mentions
        # right now count as "active". This must never be reported as
        # if the full historical table were current (the bug this
        # invariant guards against).
        cur = pg_conn.cursor()
        cur.execute("""
            SELECT count(*) FROM cinemorgue.person_identity_candidates pic
            WHERE EXISTS (
                SELECT 1 FROM cinemorgue.unresolved_mentions um
                JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
                JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
                WHERE um.mentioned_name = pic.mentioned_name AND tm.tconst = pic.tconst
            )
        """)
        active_candidates = cur.fetchone()[0]
        cur.execute("""
            SELECT count(DISTINCT (um.mentioned_name, tm.tconst)) FROM cinemorgue.unresolved_mentions um
            JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
            JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id WHERE tm.tconst IS NOT NULL
        """)
        current_unresolved_pairs = cur.fetchone()[0]
        assert active_candidates <= current_unresolved_pairs

    def test_every_currently_unresolved_pair_has_a_candidate_record(self, pg_conn):
        # No unresolved mention should be silently un-investigated --
        # every pair that's still unresolved must have been checked
        # against name.basics at least once.
        cur = pg_conn.cursor()
        cur.execute("""
            SELECT count(*) FROM cinemorgue.unresolved_mentions um
            JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
            JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
            WHERE tm.tconst IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM cinemorgue.person_identity_candidates pic
                WHERE pic.mentioned_name = um.mentioned_name AND pic.tconst = tm.tconst
            )
        """)
        assert cur.fetchone()[0] == 0


@requires_pg
class TestOutcomeAttemptAlignment:
    def test_zero_not_attempted_titles_means_zero_generic_not_checked_outcomes(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT count(*) FROM cinemorgue.title_snapshot_attempts WHERE coverage_state = 'not_attempted'",
        )
        not_attempted = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM cinemorgue.outcomes WHERE outcome = 'not_checked'")
        not_checked_outcomes = cur.fetchone()[0]
        if not_attempted == 0:
            assert not_checked_outcomes == 0

    def test_outcomes_never_uses_the_retired_generic_states(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT DISTINCT outcome FROM cinemorgue.outcomes")
        outcomes_seen = {r[0] for r in cur.fetchall()}
        assert "no_information" not in outcomes_seen   # old person_title_outcomes vocabulary


@requires_pg
class TestDirectLinkConflictGuard:
    def test_every_conflicted_title_match_has_no_tconst(self, pg_conn):
        # A source_identity_conflict row must never carry a tconst --
        # that would silently attribute claims to a title IMDb's own
        # metadata contradicts.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT count(*) FROM cinemorgue.title_matches "
            "WHERE match_status = 'source_identity_conflict' AND tconst IS NOT NULL",
        )
        assert cur.fetchone()[0] == 0

    def test_no_claims_exist_from_a_conflicted_page(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("""
            SELECT count(*) FROM cinemorgue.outcome_claims oc
            JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id
            JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
            WHERE tm.match_status = 'source_identity_conflict'
        """)
        assert cur.fetchone()[0] == 0


@requires_pg
class TestManualOverrideDurability:
    def test_hellraiser_override_survives_a_full_resolve_all_pages_rerun(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT tconst, review_status, match_method FROM cinemorgue.title_matches "
            "WHERE source_page_id = 43104",
        )
        row = cur.fetchone()
        if row is None:
            pytest.skip("Hellraiser fixture page not present in this database")
        before = row
        resolve_all_pages(pg_conn, "2026-05-04")
        cur.execute(
            "SELECT tconst, review_status, match_method FROM cinemorgue.title_matches "
            "WHERE source_page_id = 43104",
        )
        after = cur.fetchone()
        assert before == after == ("tt0116514", "confirmed", "manual")

    def test_no_death_events_remain_on_the_wrong_hellraiser_title(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) FROM cinemorgue.death_events WHERE tconst = 'tt0104409'")
        count = cur.fetchone()[0]
        if count == 0:
            pytest.skip("no events at all currently exist for tt0104409 in this database state")
        # Any remaining events for tt0104409 (the real Hellraiser III)
        # must be sourced from ITS OWN pages, never from the corrected
        # Hellraiser: Bloodline page.
        cur.execute("""
            SELECT count(*) FROM cinemorgue.death_events de
            JOIN cinemorgue.outcome_claims oc ON oc.claim_id = de.claim_id
            WHERE de.tconst = 'tt0104409' AND oc.source_page_id = 43104
        """)
        assert cur.fetchone()[0] == 0

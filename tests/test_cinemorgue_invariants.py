"""Whole-database invariants for the Cinemorgue pipeline -- cross-
checks that must hold true of a FULLY-RECONCILED dataset, not just of
individual functions in isolation. Each of these corresponds to a
specific correctness guarantee the W1 validation pass exists to
verify: coverage-state completeness, grain-consistent unresolved
counts, outcome/attempt-state alignment, conflict-guard enforcement,
and manual-override durability.

These run against whatever FILM_COMPLETION_TEST_DATABASE_URL points
to, like every other Postgres test -- never against the real
film_completion_v2. The coverage-completeness/grain-consistency/
outcome-alignment/conflict-guard checks below hold trivially (0 == 0)
against the small deterministic seed (tests/fixtures/seed_test_db.sql)
since there's no real Cinemorgue reconciliation output to check yet --
they become meaningfully non-trivial when FILM_COMPLETION_TEST_
DATABASE_URL is pointed at a *_test-suffixed database seeded from a
real, fully-reconciled snapshot. TestManualOverrideDurability is
different: it reproduces the real incident that motivated it (a
Cinemorgue page's embedded link pointing at the wrong film) with its
own self-contained fixture data, so that real behavior is always
covered rather than skipped when a specific real-data page isn't
present.
"""
import pytest

from pipeline.postgres.cinemorgue_reconcile import populate_claims, resolve_all_pages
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
    # Reproduces the real Hellraiser incident self-contained: Cinemorgue's
    # "Hellraiser: Bloodline (1996)" page embeds a link to tt0104409,
    # which is actually the DIFFERENT film Hellraiser III -- a human
    # corrected and confirmed the real mapping (tt0116514), and that
    # correction must survive every future resolve_all_pages rerun
    # without the page's own (wrong) embedded link ever reasserting
    # itself, and without leaving any death_events on the wrong title.
    WRONG_TCONST = "tt9000003"    # stands in for the real Hellraiser III
    RIGHT_TCONST = "tt9000004"    # stands in for the real Bloodline

    def _cleanup(self, cur, snapshot_id):
        # resolve_all_pages/populate_claims commit internally, so the
        # pg_conn fixture's own rollback() cannot undo this test's
        # writes -- explicit cleanup is required, the same lesson
        # learned earlier this session from the primary_title and
        # full-catalog-audit corruption incidents.
        cur.execute(
            "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
            "cinemorgue.outcome_claims WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s))", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.death_events WHERE claim_id IN (SELECT claim_id FROM "
            "cinemorgue.outcome_claims WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s))", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
        cur.connection.commit()

    def test_confirmed_override_survives_a_full_resolve_all_pages_rerun(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "hellraiser-fixture"
        try:
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            wikitext = f"[http://www.imdb.com/title/{self.WRONG_TCONST}/ Fixture Bloodline] (1996)"
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', 'Fixture Bloodline', "
                "'title', 0, %s, 'x') RETURNING id", (snapshot_id, wikitext),
            )
            page_id = cur.fetchone()[0]
            # A human already corrected and confirmed the real mapping
            # -- the page's own embedded link (WRONG_TCONST) must never
            # override this again.
            cur.execute(
                "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
                "normalized_year, match_method, confidence, review_status) VALUES (%s, %s, 'matched', "
                "'Fixture Bloodline', 1996, 'manual', 1.0, 'confirmed')", (page_id, self.RIGHT_TCONST),
            )
            pg_conn.commit()
            before = (self.RIGHT_TCONST, "confirmed", "manual")
            resolve_all_pages(pg_conn, snapshot_id)
            cur.execute(
                "SELECT tconst, review_status, match_method FROM cinemorgue.title_matches WHERE source_page_id = %s",
                (page_id,),
            )
            after = cur.fetchone()
            assert before == after
        finally:
            self._cleanup(cur, snapshot_id)

    def test_no_death_events_land_on_the_wrong_title_via_the_confirmed_page(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "hellraiser-fixture-2"
        try:
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            wikitext = (
                f"[http://www.imdb.com/title/{self.WRONG_TCONST}/ Fixture Bloodline] (1996)\n\n"
                "==Male Deaths==\n*[[Some Actor]] [''Some Character'']: Dies.\n"
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', 'Fixture Bloodline', "
                "'title', 0, %s, 'x') RETURNING id", (snapshot_id, wikitext),
            )
            page_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
                "normalized_year, match_method, confidence, review_status) VALUES (%s, %s, 'matched', "
                "'Fixture Bloodline', 1996, 'manual', 1.0, 'confirmed')", (page_id, self.RIGHT_TCONST),
            )
            pg_conn.commit()
            resolve_all_pages(pg_conn, snapshot_id)
            populate_claims(pg_conn, snapshot_id, {})

            cur.execute("""
                SELECT count(*) FROM cinemorgue.death_events de
                JOIN cinemorgue.outcome_claims oc ON oc.claim_id = de.claim_id
                WHERE de.tconst = %s AND oc.source_page_id = %s
            """, (self.WRONG_TCONST, page_id))
            assert cur.fetchone()[0] == 0
        finally:
            self._cleanup(cur, snapshot_id)

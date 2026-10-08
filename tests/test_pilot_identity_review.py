import gzip

import pytest

from pilot.identity_review import (
    IdentityReviewError,
    apply_reconciliation,
    confirm_identity,
    get_current_correction,
    get_mention_review_context,
    import_and_confirm_identity,
    inspect_pinned_nconst,
    leave_unresolved,
    list_mentions_for_review,
    reconciliation_status,
    search_pinned_name_basics,
    undo_correction,
)
from tests.conftest import requires_pg

TCONST = "tt9000001"
MENTIONED_NAME = "Fixture Mentioned Person"


def _write_name_basics(tmp_path, rows):
    path = tmp_path / "name.basics.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("nconst\tprimaryName\tbirthYear\tdeathYear\tprimaryProfession\tknownForTitles\n")
        for row in rows:
            f.write("\t".join(row) + "\n")
    return str(path)


@requires_pg
class TestIdentityReview:
    def _seed(self, cur):
        snapshot_id = "pytest-identity-review"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, "
            "%s, 'x') RETURNING id",
            (snapshot_id, f"Some intro text. [[{MENTIONED_NAME}]] played a role and died. More text after."),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title', 2000, "
            "'title_year_exact', 0.9)", (page_id, TCONST),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, %s, 'Some Role') RETURNING id", (page_id, MENTIONED_NAME),
        )
        mention_id = cur.fetchone()[0]
        return snapshot_id, page_id, mention_id

    def _cleanup(self, cur, snapshot_id):
        cur.execute(
            "DELETE FROM personal.identity_corrections WHERE mentioned_name=%s AND tconst=%s",
            (MENTIONED_NAME, TCONST),
        )
        cur.execute(
            "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
            (MENTIONED_NAME, TCONST),
        )
        cur.execute(
            "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
        cur.connection.commit()

    def test_review_context_includes_film_excerpt_and_candidate(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        cur.execute(
            "INSERT INTO cinemorgue.person_identity_candidates (mentioned_name, tconst, candidate_nconst, "
            "candidate_count, evidence_type, resolved) VALUES (%s, %s, 'nm9000001', 1, "
            "'no_match_among_title_principals', false)", (MENTIONED_NAME, TCONST),
        )
        pg_conn.commit()
        try:
            ctx = get_mention_review_context(cur, mention_id)
            assert ctx["mentioned_name"] == MENTIONED_NAME
            assert ctx["primary_title"] is not None
            assert MENTIONED_NAME in ctx["film_page_excerpt"]
            assert ctx["candidate"]["nconst"] == "nm9000001"
            assert ctx["current_correction"] is None
        finally:
            self._cleanup(cur, snapshot_id)

    def test_review_context_unknown_mention_raises(self, pg_conn):
        cur = pg_conn.cursor()
        with pytest.raises(IdentityReviewError):
            get_mention_review_context(cur, 99999999)

    def test_confirm_identity_writes_correction_and_syncs_candidate_cache(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            correction_id = confirm_identity(cur, MENTIONED_NAME, TCONST, "nm9000001", note="Confirmed via IMDb bio cross-check")
            pg_conn.commit()
            current = get_current_correction(cur, MENTIONED_NAME, TCONST)
            assert current["resolution"] == "confirmed"
            assert current["nconst"] == "nm9000001"
            assert current["correction_id"] == correction_id

            # The existing claims pipeline's own cache is synced too.
            cur.execute(
                "SELECT candidate_nconst, resolved, evidence_type FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name=%s AND tconst=%s", (MENTIONED_NAME, TCONST),
            )
            assert cur.fetchone() == ("nm9000001", True, "manual_review")
        finally:
            self._cleanup(cur, snapshot_id)

    def test_confirm_identity_rejects_unknown_nconst(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            with pytest.raises(IdentityReviewError, match="Unknown nconst"):
                confirm_identity(cur, MENTIONED_NAME, TCONST, "nm9999999999")
        finally:
            self._cleanup(cur, snapshot_id)

    def test_leave_unresolved_records_explicit_decision_without_an_identity(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            leave_unresolved(cur, MENTIONED_NAME, TCONST, note="Checked both pages, no identifiable match")
            pg_conn.commit()
            current = get_current_correction(cur, MENTIONED_NAME, TCONST)
            assert current["resolution"] == "left_unresolved"
            assert current["nconst"] is None
            # Explicitly reviewed-and-left-unresolved must not get
            # silently marked resolved in the operational cache.
            cur.execute(
                "SELECT resolved FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
                (MENTIONED_NAME, TCONST),
            )
            row = cur.fetchone()
            assert row is None or row[0] is False
        finally:
            self._cleanup(cur, snapshot_id)

    def test_edit_supersedes_and_action_reflects_it(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            first_id = leave_unresolved(cur, MENTIONED_NAME, TCONST, note="initial pass")
            pg_conn.commit()
            second_id = confirm_identity(
                cur, MENTIONED_NAME, TCONST, "nm9000001", note="found a match on review",
                supersedes_correction_id=first_id,
            )
            pg_conn.commit()
            current = get_current_correction(cur, MENTIONED_NAME, TCONST)
            assert current["correction_id"] == second_id
            assert current["action"] == "edit"
            assert current["resolution"] == "confirmed"
        finally:
            self._cleanup(cur, snapshot_id)

    def test_undo_reverts_to_no_current_correction_but_preserves_history(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            correction_id = confirm_identity(cur, MENTIONED_NAME, TCONST, "nm9000001")
            pg_conn.commit()
            undo_correction(cur, correction_id)
            pg_conn.commit()
            assert get_current_correction(cur, MENTIONED_NAME, TCONST) is None
            cur.execute(
                "SELECT COUNT(*) FROM personal.identity_corrections WHERE mentioned_name=%s AND tconst=%s",
                (MENTIONED_NAME, TCONST),
            )
            assert cur.fetchone()[0] == 2  # create + undo, nothing deleted
        finally:
            self._cleanup(cur, snapshot_id)

    def test_list_mentions_for_review_bounded_to_explicit_tconsts(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            queue = list_mentions_for_review(cur, [TCONST])
            assert any(m["mentioned_name"] == MENTIONED_NAME for m in queue)
            queue_other = list_mentions_for_review(cur, ["tt9000002"])
            assert all(m["tconst"] != TCONST for m in queue_other)
        finally:
            self._cleanup(cur, snapshot_id)

    def test_identity_corrections_kept_separate_from_death_observations(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            confirm_identity(cur, MENTIONED_NAME, TCONST, "nm9000001")
            pg_conn.commit()
            cur.execute("SELECT COUNT(*) FROM personal.manual_death_observations WHERE tconst=%s", (TCONST,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM personal.character_assessments")
            # unaffected by identity corrections entirely
        finally:
            self._cleanup(cur, snapshot_id)

    def test_undo_reverts_the_candidate_cache_not_just_the_correction_row(self, pg_conn):
        # The bug the controller found: undoing a confirmation left
        # cinemorgue.person_identity_candidates still resolved=true, so
        # a LATER reconciliation pass would silently re-create the
        # exact claim the human just retracted. Undo must revert both.
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = self._seed(cur)
        pg_conn.commit()
        try:
            correction_id = confirm_identity(cur, MENTIONED_NAME, TCONST, "nm9000001")
            pg_conn.commit()
            cur.execute(
                "SELECT resolved FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
                (MENTIONED_NAME, TCONST),
            )
            assert cur.fetchone() == (True,)

            undo_correction(cur, correction_id)
            pg_conn.commit()
            cur.execute(
                "SELECT resolved, candidate_nconst FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name=%s AND tconst=%s", (MENTIONED_NAME, TCONST),
            )
            assert cur.fetchone() == (False, None)
        finally:
            self._cleanup(cur, snapshot_id)


@requires_pg
class TestActorPageRedirectAndDisambiguation:
    """Two gaps the controller found in the earlier 20-mention review
    round: a Cinemorgue actor-page lookup that missed redirect stubs
    entirely (confirmed real: ~2,653 in the pinned snapshot), and a
    disambiguation suffix like "(II)" that made an IMDb catalog search
    find nothing even when the base name has real candidates."""

    def _seed_mention(self, cur, snapshot_id, mentioned_name, tconst=TCONST):
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, "
            "%s, 'x') RETURNING id",
            (snapshot_id, f"Some intro text. [[{mentioned_name}]] played a role and died. More text after."),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, %s, 'Some Role') RETURNING id", (page_id, mentioned_name),
        )
        return page_id, cur.fetchone()[0]

    def _cleanup(self, cur, snapshot_id, mentioned_names, tconst=TCONST):
        for name in mentioned_names:
            cur.execute(
                "DELETE FROM personal.identity_corrections WHERE mentioned_name=%s AND tconst=%s", (name, tconst),
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
                (name, tconst),
            )
        cur.execute(
            "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
        cur.connection.commit()

    def test_actor_page_lookup_follows_a_real_redirect_stub(self, pg_conn):
        # Mirrors the real, confirmed Cinemorgue case: "Francois Guetary"
        # is a bare "#REDIRECT [[François Guétary]]" stub classified
        # page_type='unknown', not 'person' -- a plain page_type='person'
        # exact-title lookup finds nothing even though the real bio
        # page exists right behind the redirect.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-redirect"
        mentioned_name = "Francois Guetary"
        _, mention_id = self._seed_mention(cur, snapshot_id, mentioned_name)
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', %s, 'unknown', 0, "
            "'#REDIRECT [[François Guétary]]', 'x')", (snapshot_id, mentioned_name),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p2', 'François Guétary', 'person', 0, "
            "'French singer and actor, born 1915. Film Deaths: nothing documented.', 'x')", (snapshot_id,),
        )
        pg_conn.commit()
        try:
            ctx = get_mention_review_context(cur, mention_id)
            assert ctx["actor_page_found"] is True
            assert ctx["actor_page_title"] == "François Guétary"
            assert ctx["actor_page_redirected_from"] == mentioned_name
            assert "French singer" in ctx["actor_page_excerpt"]
        finally:
            self._cleanup(cur, snapshot_id, [mentioned_name])

    def test_actor_page_lookup_without_a_redirect_is_unaffected(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id, page_id, mention_id = TestIdentityReview()._seed(cur)
        pg_conn.commit()
        try:
            ctx = get_mention_review_context(cur, mention_id)
            assert ctx["actor_page_found"] is False
            assert ctx["actor_page_redirected_from"] is None
        finally:
            TestIdentityReview()._cleanup(cur, snapshot_id)

    def test_search_falls_back_to_base_name_when_suffixed_name_finds_nothing(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0001001", "Don Lynch", "\\N", "\\N", "actor", "tt0001001"),
            ("nm0001002", "Don Lynch", "\\N", "\\N", "producer", "tt0001002"),
        ])
        index_path = str(tmp_path / "index.db")
        results = search_pinned_name_basics(name_basics_path, index_path, "Don Lynch (II)")
        assert len(results) == 2
        assert all(r["matched_via"] == "base_name_disambiguation_suffix_stripped" for r in results)
        assert {r["nconst"] for r in results} == {"nm0001001", "nm0001002"}

    def test_search_prefers_exact_match_and_never_falls_back_when_one_exists(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0002001", "Jane Doe (II)", "\\N", "\\N", "actress", "tt0002001"),
        ])
        index_path = str(tmp_path / "index.db")
        results = search_pinned_name_basics(name_basics_path, index_path, "Jane Doe (II)")
        assert len(results) == 1
        assert results[0]["matched_via"] == "exact"

    def test_search_with_no_suffix_and_no_match_returns_empty(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [])
        index_path = str(tmp_path / "index.db")
        assert search_pinned_name_basics(name_basics_path, index_path, "Totally Fixture Nobody") == []


@requires_pg
class TestFullReconciliationPipeline:
    """The end-to-end demonstration the controller asked for: an
    unresolved mention actually becoming an attributable claim/event
    and updated title coverage -- not just a saved correction row --
    with idempotent reruns and a real Undo reversal."""

    TCONST = "tt9000001"

    def _seed_title_page(self, cur, snapshot_id, mentioned_name, wikitext=None):
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        text = wikitext or (
            f"==Male Deaths==\n*[[{mentioned_name}]] [''Some Victim'']: Shot in the chest by a rival.\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Feature One', 'title', 0, "
            "%s, 'x') RETURNING id", (snapshot_id, text),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Feature One', 1985, "
            "'title_year_exact', 0.9)", (page_id, self.TCONST),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, %s, 'Some Victim')", (page_id, mentioned_name),
        )
        return page_id

    def _cleanup(self, cur, snapshot_id, extra_nconsts=()):
        cur.execute("DELETE FROM personal.identity_corrections WHERE tconst=%s", (self.TCONST,))
        cur.execute("DELETE FROM cinemorgue.person_identity_candidates WHERE tconst=%s", (self.TCONST,))
        cur.execute(
            "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN "
            "(SELECT claim_id FROM cinemorgue.outcome_claims WHERE tconst=%s)", (self.TCONST,),
        )
        cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst=%s", (self.TCONST,))
        cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst=%s", (self.TCONST,))
        cur.execute(
            "DELETE FROM cinemorgue.page_categories WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
        )
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
        # Restore, never delete -- every core.titles row has a
        # permanent seeded baseline row here (tests/fixtures/
        # seed_test_db.sql), which other test files (e.g.
        # test_title_cinemorgue_status.py, test_cinemorgue_invariants.py)
        # depend on existing. apply_reconciliation's
        # populate_title_snapshot_attempts legitimately overwrites it
        # during the test; a bare DELETE here previously destroyed that
        # shared baseline instead of putting it back, breaking unrelated
        # tests run later in the same suite.
        cur.execute(
            "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted', "
            "candidate_page_ids='{}' WHERE tconst=%s", (self.TCONST,),
        )
        for nconst in extra_nconsts:
            cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst=%s", (nconst,))
            cur.execute("DELETE FROM core.person_professions WHERE nconst=%s", (nconst,))
            cur.execute("DELETE FROM core.persons WHERE nconst=%s", (nconst,))
        cur.connection.commit()

    def test_confirm_reconcile_undo_reconcile_full_cycle(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-full-pipeline"
        mentioned_name = "Fixture Missing Background Actor"
        self._seed_title_page(cur, snapshot_id, mentioned_name)
        pg_conn.commit()
        try:
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.unresolved_mentions um JOIN cinemorgue.source_pages sp "
                "ON sp.id = um.source_page_id WHERE um.mentioned_name=%s AND sp.snapshot_id=%s",
                (mentioned_name, snapshot_id),
            )
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT COUNT(*) FROM cinemorgue.outcome_claims WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone()[0] == 0

            # Leaving unresolved must never create an identity link, and
            # reconciliation must still report it genuinely unresolved.
            unresolved_id = leave_unresolved(cur, mentioned_name, self.TCONST, note="checked, no match found")
            pg_conn.commit()
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
                (mentioned_name, self.TCONST),
            )
            assert cur.fetchone()[0] == 0
            apply_reconciliation(pg_conn, [self.TCONST])
            pg_conn.commit()
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.unresolved_mentions um JOIN cinemorgue.source_pages sp "
                "ON sp.id = um.source_page_id WHERE um.mentioned_name=%s AND sp.snapshot_id=%s",
                (mentioned_name, snapshot_id),
            )
            assert cur.fetchone()[0] == 1  # still there -- a non-decision changes nothing

            # Now confirm an identity -- this writes the cache layer
            # only; nothing enriched yet.
            correction_id = confirm_identity(
                cur, mentioned_name, self.TCONST, "nm9000001", note="confirmed via cast cross-check",
                supersedes_correction_id=unresolved_id,
            )
            pg_conn.commit()
            status = reconciliation_status(cur, mentioned_name, self.TCONST)
            assert status["state"] == "pending"
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.outcome_claims WHERE nconst='nm9000001' AND tconst=%s",
                (self.TCONST,),
            )
            assert cur.fetchone()[0] == 0

            # Applying reconciliation is what actually enriches the film.
            diff = apply_reconciliation(pg_conn, [self.TCONST])
            pg_conn.commit()
            assert diff["before"]["claims"].get(self.TCONST, 0) == 0
            assert diff["after"]["claims"][self.TCONST] == 1
            cur.execute(
                "SELECT nconst, character_name FROM cinemorgue.outcome_claims WHERE tconst=%s", (self.TCONST,),
            )
            assert cur.fetchall() == [("nm9000001", "Some Victim")]
            cur.execute(
                "SELECT nconst, character_name, certainty FROM cinemorgue.death_events WHERE tconst=%s",
                (self.TCONST,),
            )
            assert cur.fetchall() == [("nm9000001", "Some Victim", "confirmed")]
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.unresolved_mentions um JOIN cinemorgue.source_pages sp "
                "ON sp.id = um.source_page_id WHERE um.mentioned_name=%s AND sp.snapshot_id=%s",
                (mentioned_name, snapshot_id),
            )
            assert cur.fetchone()[0] == 0  # resolved -- no longer in the queue

            status_after = reconciliation_status(cur, mentioned_name, self.TCONST)
            assert status_after["state"] == "applied"
            assert len(status_after["attributed_events"]) == 1
            cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone()[0] == "complete"

            # Idempotent rerun: reapplying with nothing changed must not duplicate.
            apply_reconciliation(pg_conn, [self.TCONST])
            pg_conn.commit()
            cur.execute("SELECT COUNT(*) FROM cinemorgue.outcome_claims WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT COUNT(*) FROM cinemorgue.death_events WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone()[0] == 1

            # Undo reverts the cache; a subsequent reconciliation run is
            # what actually removes the derived claim/event and coverage.
            undo_correction(cur, correction_id)
            pg_conn.commit()
            cur.execute(
                "SELECT resolved FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
                (mentioned_name, self.TCONST),
            )
            assert cur.fetchone() == (False,)

            apply_reconciliation(pg_conn, [self.TCONST])
            pg_conn.commit()
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.outcome_claims WHERE tconst=%s AND nconst='nm9000001'",
                (self.TCONST,),
            )
            assert cur.fetchone()[0] == 0
            cur.execute(
                "SELECT COUNT(*) FROM cinemorgue.unresolved_mentions um JOIN cinemorgue.source_pages sp "
                "ON sp.id = um.source_page_id WHERE um.mentioned_name=%s AND sp.snapshot_id=%s",
                (mentioned_name, snapshot_id),
            )
            assert cur.fetchone()[0] == 1  # back to genuinely unresolved
            cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (self.TCONST,))
            assert cur.fetchone()[0] != "complete"
        finally:
            self._cleanup(cur, snapshot_id)

    def test_missing_person_import_then_reconcile_produces_attributable_claim(self, pg_conn, tmp_path):
        # A mentioned name with NO existing core.persons/title_principals
        # candidate -- exactly the 184-of-210 gap the automated resolver
        # reports. search_pinned_name_basics/inspect_pinned_nconst find
        # it in the FULL pinned catalog, and import_and_confirm_identity
        # imports it through the existing provenance-aware path before
        # the normal confirm flow.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-missing-person"
        mentioned_name = "Fixture Totally New Background Player"
        new_nconst = "nm9999930"
        self._seed_title_page(cur, snapshot_id, mentioned_name)
        pg_conn.commit()
        name_basics_path = _write_name_basics(tmp_path, [
            (new_nconst, mentioned_name, "1945", "\\N", "actor", "tt0000001,tt0000002"),
        ])
        index_path = str(tmp_path / "index.db")
        try:
            cur.execute("SELECT 1 FROM core.persons WHERE nconst=%s", (new_nconst,))
            assert cur.fetchone() is None  # genuinely missing beforehand

            candidates = search_pinned_name_basics(name_basics_path, index_path, mentioned_name)
            assert len(candidates) == 1
            assert candidates[0]["nconst"] == new_nconst
            assert candidates[0]["birth_year"] == 1945

            identity = inspect_pinned_nconst(cur, name_basics_path, index_path, new_nconst)
            assert identity["already_in_core_persons"] is False
            assert identity["primary_name"] == mentioned_name

            result = import_and_confirm_identity(
                pg_conn, name_basics_path, index_path, mentioned_name, self.TCONST, new_nconst, "pytest-snapshot",
                note="verified against pinned name.basics",
            )
            pg_conn.commit()
            assert result["imported_new_person"] is True

            cur.execute("SELECT primary_name, birth_year FROM core.persons WHERE nconst=%s", (new_nconst,))
            assert cur.fetchone() == (mentioned_name, 1945)
            cur.execute(
                "SELECT import_source, evidence_type, evidence_tconst, evidence_mentioned_name "
                "FROM cinemorgue.person_import_provenance WHERE nconst=%s", (new_nconst,),
            )
            assert cur.fetchone() == ("manual_identity_review", "manual_identity_review", self.TCONST, mentioned_name)

            diff = apply_reconciliation(pg_conn, [self.TCONST])
            pg_conn.commit()
            cur.execute(
                "SELECT nconst, character_name FROM cinemorgue.outcome_claims WHERE tconst=%s", (self.TCONST,),
            )
            assert cur.fetchall() == [(new_nconst, "Some Victim")]

            # Re-importing the same already-imported person a second
            # time must not re-create them or lose first_imported_at.
            result2 = import_and_confirm_identity(
                pg_conn, name_basics_path, index_path, mentioned_name, self.TCONST, new_nconst, "pytest-snapshot",
            )
            pg_conn.commit()
            assert result2["imported_new_person"] is False
        finally:
            self._cleanup(cur, snapshot_id, extra_nconsts=[new_nconst])

    def test_import_rejects_nconst_not_in_pinned_catalog(self, pg_conn, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [])
        index_path = str(tmp_path / "index.db")
        cur = pg_conn.cursor()
        with pytest.raises(IdentityReviewError, match="not in the pinned"):
            import_and_confirm_identity(
                pg_conn, name_basics_path, index_path, "Nobody", self.TCONST, "nm0000000", "pytest-snapshot",
            )

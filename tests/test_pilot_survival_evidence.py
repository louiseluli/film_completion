from pilot.character_evidence import create_character, get_current_assessment, get_protagonist_set_review, save_assessment, set_protagonist_set_review, undo_assessment
from pilot.survival_evidence import (
    CONFIRMED_NOT_SURVIVE,
    CONFIRMED_SURVIVE,
    UNRESOLVED,
    evaluate_protagonist_survival,
    filter_protagonists_survive,
)
from tests.conftest import requires_pg

TCONST = "tt9000001"
OTHER_TCONST = "tt9000002"

# NOTE on ordering throughout this file: set_protagonist_set_review()
# snapshots the CURRENT character/assessment set as "what was reviewed"
# -- it must always be called LAST, after every character is created
# and assessed, exactly as a real reviewer would mark the cast reviewed
# only once they've actually looked at all of it. Calling it first (as
# an earlier version of this suite did) means every character added
# afterward immediately makes the review stale, which is correct
# behavior but the wrong test setup for cases that aren't specifically
# testing staleness.


@requires_pg
class TestSurvivalEvidence:
    def _cleanup(self, cur, tconsts=(TCONST, OTHER_TCONST)):
        cur.execute(
            "DELETE FROM personal.character_assessments WHERE character_id IN "
            "(SELECT character_id FROM personal.characters WHERE tconst = ANY(%s))", (list(tconsts),),
        )
        cur.execute("DELETE FROM personal.characters WHERE tconst = ANY(%s)", (list(tconsts),))
        cur.execute("DELETE FROM personal.title_protagonist_set_review WHERE tconst = ANY(%s)", (list(tconsts),))
        cur.connection.commit()

    def test_no_review_at_all_is_unresolved(self, pg_conn):
        # No characters exist at all for this title -- correctly
        # reported as "no protagonist identified" (checked before set
        # completeness, since there's nothing to be complete about).
        cur = pg_conn.cursor()
        try:
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
            assert "No protagonist" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_review_missing_with_a_real_protagonist_is_unresolved_for_completeness_not_lack_of_role(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="survives", review_status="reviewed")
            pg_conn.commit()
            # No set_protagonist_set_review call at all.
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
            assert "not been reviewed as complete" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_reviewed_incomplete_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="walks away", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, False, note="still missing a supporting lead's fate")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_no_protagonist_identified_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Background Character")
            save_assessment(cur, cid, "supporting", "alive", evidence="minor role", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
            assert "No protagonist" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_single_protagonist_confirmed_alive(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="walks into the sunset", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == CONFIRMED_SURVIVE
            assert len(result["protagonists"]) == 1
        finally:
            self._cleanup(cur)

    def test_unreviewed_alive_assessment_does_not_confirm_even_with_complete_set(self, pg_conn):
        # The exact confirmed live bug: an 'unreviewed', evidence-less
        # assessment (default review_status, no evidence) must NOT pass
        # the strict filter just because the protagonist-set-complete
        # checkbox was set afterward. review_status=='reviewed' is
        # required, not merely "not disputed".
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Dorothy Gale")
            save_assessment(cur, cid, "protagonist", "alive")  # default review_status='unreviewed', no evidence
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
            assert "lacks reviewed, evidenced" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_missing_evidence_cannot_confirm(self, pg_conn):
        # character_evidence.save_assessment already refuses to persist
        # review_status='reviewed' without evidence -- this constructs
        # such a row directly (bypassing that save-time guard) to prove
        # evaluate_protagonist_survival ALSO refuses to trust it, as
        # defense in depth, rather than relying solely on the write-time
        # check.
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            cur.execute(
                "INSERT INTO personal.character_assessments (character_id, narrative_role, ending_state, "
                "review_status, action) VALUES (%s, 'protagonist', 'alive', 'reviewed', 'create')", (cid,),
            )
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_known_dead_protagonist_is_a_documented_non_match(self, pg_conn):
        # A reviewed, evidenced, undisputed DEAD protagonist is a real,
        # confirmed verdict in its own right -- not "unresolved", and
        # never silently grouped with titles nobody has reviewed yet.
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(
                cur, cid, "protagonist", "dead", evidence="shot in the final confrontation",
                review_status="reviewed",
            )
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == CONFIRMED_NOT_SURVIVE
            assert "confirmed dead" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_confirmed_dead_protagonist_is_non_match_EVEN_with_incomplete_protagonist_set(self, pg_conn):
        # The exact distinction the controller required: completeness
        # is necessary to confirm "all survive" (a positive, universal
        # claim), but a single reviewed, evidenced, undisputed dead
        # protagonist is sufficient on its own to rule that out --
        # regardless of whether the rest of the cast has been reviewed.
        # Real bug this is fixed from: an earlier version required
        # is_complete=True before looking at ANY protagonist at all,
        # so this exact scenario incorrectly reported "unresolved".
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(
                cur, cid, "protagonist", "dead", evidence="shot in the final confrontation",
                review_status="reviewed",
            )
            pg_conn.commit()
            # Deliberately NO set_protagonist_set_review call at all --
            # the protagonist set is not reviewed as complete.
            assert get_protagonist_set_review(cur, TCONST) is None
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == CONFIRMED_NOT_SURVIVE
            assert "regardless of whether the full protagonist set" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_conflicting_evidence_remains_unresolved_regardless_of_set_completeness(self, pg_conn):
        # Disputed evidence must never be promoted to a confirmed
        # non-match just because it happens to say "dead" -- a
        # genuine conflict stays unresolved, same as it would for an
        # "alive" claim.
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(
                cur, cid, "protagonist", "dead", review_status="disputed",
                evidence="one account says they die, another says they survive",
            )
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_multiple_protagonists_one_confirmed_dead_is_documented_non_match(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            c1 = create_character(cur, TCONST, "Hero")
            c2 = create_character(cur, TCONST, "Co-Hero")
            save_assessment(cur, c1, "protagonist", "alive", evidence="survives", review_status="reviewed")
            save_assessment(cur, c2, "protagonist", "dead", evidence="dies defending the hero", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == CONFIRMED_NOT_SURVIVE
        finally:
            self._cleanup(cur)

    def test_multiple_protagonists_all_alive_confirms(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            c1 = create_character(cur, TCONST, "Hero")
            c2 = create_character(cur, TCONST, "Co-Hero")
            save_assessment(cur, c1, "protagonist", "alive", evidence="survives", review_status="reviewed")
            save_assessment(cur, c2, "protagonist", "alive", evidence="survives too", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == CONFIRMED_SURVIVE
            assert len(result["protagonists"]) == 2
        finally:
            self._cleanup(cur)

    def test_unclear_ending_reviewed_is_unresolved_not_a_match_either_way(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "unclear", evidence="ambiguous final shot", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_not_reviewed_ending_state_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "not_reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_disputed_evidence_is_unresolved_even_if_marked_alive(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", review_status="disputed",
                             evidence="one cut shows them alive, another implies death")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_reversal_handled_correctly_via_canonical_ending_state(self, pg_conn):
        # An earlier apparent/dream death and a later confirmed-alive
        # ending can both be true -- the assessment's ending_state is
        # the CANONICAL final answer, not re-derived from any death
        # event timeline. This module trusts it directly.
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            # An editor first logs the apparent mid-film death...
            first = save_assessment(cur, cid, "protagonist", "dead", evidence="appears to die in Act 2")
            # ...then corrects it once the reversal is confirmed on review.
            save_assessment(
                cur, cid, "protagonist", "alive", review_status="reviewed",
                evidence="revealed alive in the final act -- the Act 2 death was staged",
                supersedes_assessment_id=first,
            )
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == CONFIRMED_SURVIVE
        finally:
            self._cleanup(cur)

    def test_stale_review_is_unresolved_even_though_stored_is_complete_true(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="survives", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            assert evaluate_protagonist_survival(cur, TCONST)["verdict"] == CONFIRMED_SURVIVE

            # A new character appears after the review -- the review no
            # longer reflects the full, current cast.
            create_character(cur, TCONST, "A Newly Added Character")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
            assert "stale" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_undo_preserves_history_and_recomputes_eligibility(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Hero")
            aid = save_assessment(cur, cid, "protagonist", "alive", evidence="survives", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)
            pg_conn.commit()
            assert evaluate_protagonist_survival(cur, TCONST)["verdict"] == CONFIRMED_SURVIVE

            undo_assessment(cur, aid)
            pg_conn.commit()
            # The undone row itself is never deleted -- only no longer current.
            cur.execute("SELECT COUNT(*) FROM personal.character_assessments WHERE character_id=%s", (cid,))
            assert cur.fetchone()[0] == 2  # original create + the undo row
            assert get_current_assessment(cur, cid) is None
            # The undo also changes which assessment is "current" for
            # this character, which invalidates the earlier review's
            # own snapshot -- eligibility is correctly recomputed as
            # unresolved (reported as a stale review, since that check
            # runs before "no protagonist identified" -- both are real,
            # correct reasons the title stops being a confirmed match).
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == UNRESOLVED
        finally:
            self._cleanup(cur)

    def test_filter_splits_into_three_categories(self, pg_conn):
        cur = pg_conn.cursor()
        third = "tt9000003"
        try:
            c1 = create_character(cur, TCONST, "Hero")
            save_assessment(cur, c1, "protagonist", "alive", evidence="survives", review_status="reviewed")
            set_protagonist_set_review(cur, TCONST, True)

            c2 = create_character(cur, third, "Doomed Hero")
            save_assessment(cur, c2, "protagonist", "dead", evidence="dies at the end", review_status="reviewed")
            set_protagonist_set_review(cur, third, True)
            pg_conn.commit()

            # OTHER_TCONST has no review at all -- genuinely unresolved.
            result = filter_protagonists_survive(cur, [TCONST, OTHER_TCONST, third])
            assert result["confirmed"] == [TCONST]
            assert result["documented_non_matches"] == [third]
            assert result["unresolved"] == [OTHER_TCONST]
        finally:
            self._cleanup(cur, (TCONST, OTHER_TCONST, third))

    def test_empty_result_when_nothing_confirms(self, pg_conn):
        # Seeding only evidence-supported facts can legitimately produce
        # zero confirmed matches -- that must be a valid, honest outcome,
        # never forced into a fabricated match. The unresolved queue
        # must still be visible even when confirmed is empty.
        cur = pg_conn.cursor()
        try:
            result = filter_protagonists_survive(cur, [TCONST, OTHER_TCONST])
            assert result["confirmed"] == []
            assert result["documented_non_matches"] == []
            assert set(result["unresolved"]) == {TCONST, OTHER_TCONST}
        finally:
            self._cleanup(cur)

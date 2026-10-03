from pilot.character_evidence import create_character, save_assessment, set_protagonist_set_review
from pilot.survival_evidence import evaluate_protagonist_survival, filter_protagonists_survive
from tests.conftest import requires_pg

TCONST = "tt9000001"
OTHER_TCONST = "tt9000002"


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
        cur = pg_conn.cursor()
        try:
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
            assert "not been reviewed as complete" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_reviewed_incomplete_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, False, note="still missing a supporting lead's fate")
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
        finally:
            self._cleanup(cur)

    def test_no_protagonist_identified_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Background Character")
            save_assessment(cur, cid, "supporting", "alive")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
            assert "No protagonist" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_single_protagonist_confirmed_alive(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="walks into the sunset", review_status="reviewed")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "confirmed_survive"
            assert len(result["protagonists"]) == 1
        finally:
            self._cleanup(cur)

    def test_multiple_protagonists_all_must_be_alive(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            c1 = create_character(cur, TCONST, "Hero")
            c2 = create_character(cur, TCONST, "Co-Hero")
            save_assessment(cur, c1, "protagonist", "alive")
            save_assessment(cur, c2, "protagonist", "dead")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
            assert "Co-Hero" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_multiple_protagonists_all_alive_confirms(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            c1 = create_character(cur, TCONST, "Hero")
            c2 = create_character(cur, TCONST, "Co-Hero")
            save_assessment(cur, c1, "protagonist", "alive")
            save_assessment(cur, c2, "protagonist", "alive")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "confirmed_survive"
            assert len(result["protagonists"]) == 2
        finally:
            self._cleanup(cur)

    def test_unclear_ending_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "unclear", evidence="ambiguous final shot")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
        finally:
            self._cleanup(cur)

    def test_not_reviewed_ending_state_is_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "not_reviewed")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
        finally:
            self._cleanup(cur)

    def test_disputed_evidence_is_unresolved_even_if_marked_alive(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", review_status="disputed",
                             evidence="one cut shows them alive, another implies death")
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "unresolved"
            assert "disputed" in result["reasons"][0]
        finally:
            self._cleanup(cur)

    def test_reversal_handled_correctly_via_canonical_ending_state(self, pg_conn):
        # An earlier apparent/dream death and a later confirmed-alive
        # ending can both be true -- the assessment's ending_state is
        # the CANONICAL final answer, not re-derived from any death
        # event timeline. This module trusts it directly.
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Hero")
            # An editor first logs the apparent mid-film death...
            first = save_assessment(cur, cid, "protagonist", "dead", evidence="appears to die in Act 2")
            # ...then corrects it once the reversal is confirmed on review.
            save_assessment(
                cur, cid, "protagonist", "alive", review_status="reviewed",
                evidence="revealed alive in the final act -- the Act 2 death was staged",
                supersedes_assessment_id=first,
            )
            pg_conn.commit()
            result = evaluate_protagonist_survival(cur, TCONST)
            assert result["verdict"] == "confirmed_survive"
        finally:
            self._cleanup(cur)

    def test_filter_splits_confirmed_from_unresolved_never_a_single_list(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            set_protagonist_set_review(cur, TCONST, True)
            cid = create_character(cur, TCONST, "Hero")
            save_assessment(cur, cid, "protagonist", "alive", review_status="reviewed")
            # OTHER_TCONST has no review at all -- genuinely unresolved.
            result = filter_protagonists_survive(cur, [TCONST, OTHER_TCONST])
            assert result["confirmed"] == [TCONST]
            assert result["unresolved"] == [OTHER_TCONST]
        finally:
            self._cleanup(cur)

    def test_empty_result_when_nothing_confirms(self, pg_conn):
        # Seeding only evidence-supported facts can legitimately produce
        # zero confirmed matches -- that must be a valid, honest outcome,
        # never forced into a fabricated match.
        cur = pg_conn.cursor()
        try:
            result = filter_protagonists_survive(cur, [TCONST, OTHER_TCONST])
            assert result["confirmed"] == []
            assert set(result["unresolved"]) == {TCONST, OTHER_TCONST}
        finally:
            self._cleanup(cur)

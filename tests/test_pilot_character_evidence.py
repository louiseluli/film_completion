import pytest

from pilot.character_evidence import (
    CharacterEvidenceError,
    add_portrayal,
    create_character,
    get_characters_for_title,
    get_current_assessment,
    get_current_assessments_for_actor,
    get_protagonist_set_review,
    save_assessment,
    set_protagonist_set_review,
    undo_assessment,
)
from tests.conftest import requires_pg

TCONST = "tt9000001"
OTHER_TCONST = "tt9000002"
NCONST = "nm9000001"
OTHER_NCONST = "nm9000002"


@requires_pg
class TestCharacterEvidence:
    def _cleanup(self, cur):
        cur.execute(
            "DELETE FROM personal.character_assessments WHERE character_id IN "
            "(SELECT character_id FROM personal.characters WHERE tconst = ANY(%s))", ([TCONST, OTHER_TCONST],),
        )
        cur.execute(
            "DELETE FROM personal.character_portrayals WHERE character_id IN "
            "(SELECT character_id FROM personal.characters WHERE tconst = ANY(%s))", ([TCONST, OTHER_TCONST],),
        )
        cur.execute("DELETE FROM personal.characters WHERE tconst = ANY(%s)", ([TCONST, OTHER_TCONST],))
        cur.execute("DELETE FROM personal.title_protagonist_set_review WHERE tconst = ANY(%s)", ([TCONST, OTHER_TCONST],))
        cur.connection.commit()

    def test_create_character_and_add_portrayal(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            pid = add_portrayal(cur, cid, nconst=NCONST)
            pg_conn.commit()
            characters = get_characters_for_title(cur, TCONST)
            assert len(characters) == 1
            assert characters[0]["name"] == "The Hero"
            assert characters[0]["portrayals"][0]["portrayal_id"] == pid
            assert characters[0]["portrayals"][0]["is_resolved"] is True
        finally:
            self._cleanup(cur)

    def test_portrayal_requires_nconst_or_unresolved_name(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Unnamed Role")
            with pytest.raises(CharacterEvidenceError, match="Either nconst"):
                add_portrayal(cur, cid)
        finally:
            self._cleanup(cur)

    def test_portrayal_rejects_unknown_nconst(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            with pytest.raises(CharacterEvidenceError, match="Unknown nconst"):
                add_portrayal(cur, cid, nconst="nm9999999")
        finally:
            self._cleanup(cur)

    def test_multiple_actors_can_portray_one_character(self, pg_conn):
        # Recast / young-and-old actor case.
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            add_portrayal(cur, cid, nconst=NCONST, note="young")
            add_portrayal(cur, cid, nconst=OTHER_NCONST, note="old")
            pg_conn.commit()
            characters = get_characters_for_title(cur, TCONST)
            assert len(characters[0]["portrayals"]) == 2
        finally:
            self._cleanup(cur)

    def test_one_actor_can_portray_multiple_characters(self, pg_conn):
        # Dual-role case.
        cur = pg_conn.cursor()
        try:
            cid1 = create_character(cur, TCONST, "Twin One")
            cid2 = create_character(cur, TCONST, "Twin Two")
            add_portrayal(cur, cid1, nconst=NCONST)
            add_portrayal(cur, cid2, nconst=NCONST)
            pg_conn.commit()
            actor_roles = get_current_assessments_for_actor(cur, NCONST)
            assert {r["character_name"] for r in actor_roles} == {"Twin One", "Twin Two"}
        finally:
            self._cleanup(cur)

    def test_save_assessment_action_reflects_create_vs_edit(self, pg_conn):
        # Same bug class as manual_enrichment.py's save_observation:
        # action must never be hardcoded to 'create'.
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            first_id = save_assessment(cur, cid, "protagonist", "alive", evidence="walks away at the end")
            current = get_current_assessment(cur, cid)
            assert current["action"] == "create"
            assert current["assessment_id"] == first_id

            second_id = save_assessment(
                cur, cid, "protagonist", "dead", evidence="corrected: dies in the final scene",
                supersedes_assessment_id=first_id,
            )
            current = get_current_assessment(cur, cid)
            assert current["action"] == "edit"
            assert current["assessment_id"] == second_id
            assert current["ending_state"] == "dead"
        finally:
            self._cleanup(cur)

    def test_undo_reverts_to_no_current_assessment(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            aid = save_assessment(cur, cid, "protagonist", "alive")
            undo_assessment(cur, aid)
            assert get_current_assessment(cur, cid) is None
        finally:
            self._cleanup(cur)

    def test_invalid_narrative_role_rejected(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            with pytest.raises(CharacterEvidenceError, match="narrative_role"):
                save_assessment(cur, cid, "main_character", "alive")
        finally:
            self._cleanup(cur)

    def test_invalid_ending_state_rejected(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "The Hero")
            with pytest.raises(CharacterEvidenceError, match="ending_state"):
                save_assessment(cur, cid, "protagonist", "deceased")
        finally:
            self._cleanup(cur)

    def test_character_with_no_assessment_yet_reports_none(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, TCONST, "Unassessed Role")
            pg_conn.commit()
            characters = get_characters_for_title(cur, TCONST)
            assert characters[0]["current_assessment"] is None
        finally:
            self._cleanup(cur)

    def test_protagonist_set_review_flag(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            assert get_protagonist_set_review(cur, TCONST) is None
            set_protagonist_set_review(cur, TCONST, True, note="all leads reviewed against the credits")
            pg_conn.commit()
            review = get_protagonist_set_review(cur, TCONST)
            assert review["is_complete"] is True

            # Identifying ONE protagonist must not itself flip this --
            # it's a separate, explicit act.
            cid = create_character(cur, TCONST, "A Protagonist")
            save_assessment(cur, cid, "protagonist", "alive")
            pg_conn.commit()
            review = get_protagonist_set_review(cur, TCONST)
            assert review["is_complete"] is True  # unchanged by the assessment alone
        finally:
            self._cleanup(cur)

    def test_characters_are_scoped_per_title_never_shared(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            create_character(cur, TCONST, "The Hero")
            create_character(cur, OTHER_TCONST, "The Hero")  # same name, different film
            pg_conn.commit()
            assert len(get_characters_for_title(cur, TCONST)) == 1
            assert len(get_characters_for_title(cur, OTHER_TCONST)) == 1
        finally:
            self._cleanup(cur)

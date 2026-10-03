import pytest

import pilot.reactions as reactions_mod
from pilot.reactions import get_reaction, save_reaction
from tests.conftest import requires_pg


@requires_pg
class TestPilotReactions:
    def _make_fixture_session(self, cur, monkeypatch, tconst="tt9000001"):
        cur.execute(
            "INSERT INTO personal.users (email) VALUES ('fixture@example.com') RETURNING user_id",
        )
        user_id = cur.fetchone()[0]
        monkeypatch.setattr(reactions_mod, "PILOT_USER_ID", user_id)
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (%s, %s, now(), 'watched', 'fixture')", (user_id, tconst),
        )
        cur.connection.commit()
        return tconst, user_id

    def _cleanup(self, cur, tconst, user_id):
        cur.execute(
            "DELETE FROM personal.watch_reaction_tags WHERE reaction_id IN "
            "(SELECT reaction_id FROM personal.watch_reactions WHERE tconst = %s)", (tconst,),
        )
        cur.execute("DELETE FROM personal.watch_reactions WHERE tconst = %s", (tconst,))
        cur.execute("DELETE FROM personal.watch_sessions WHERE user_id = %s AND tconst = %s", (user_id, tconst))
        cur.execute("DELETE FROM personal.users WHERE user_id = %s", (user_id,))
        cur.connection.commit()

    def test_no_reaction_initially(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        tconst, user_id = self._make_fixture_session(cur, monkeypatch)
        try:
            assert get_reaction(cur, tconst) is None
        finally:
            self._cleanup(cur, tconst, user_id)

    def test_save_then_get_round_trips(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        tconst, user_id = self._make_fixture_session(cur, monkeypatch)
        try:
            save_reaction(cur, tconst, "liked_it", "Great pacing")
            result = get_reaction(cur, tconst)
            assert result["label"] == "liked_it"
            assert result["note"] == "Great pacing"
        finally:
            self._cleanup(cur, tconst, user_id)

    def test_editing_supersedes_rather_than_overwrites(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        tconst, user_id = self._make_fixture_session(cur, monkeypatch)
        try:
            first_id = save_reaction(cur, tconst, "mixed", "Unsure")
            second_id = save_reaction(cur, tconst, "loved_it", "Changed my mind")
            assert second_id != first_id
            result = get_reaction(cur, tconst)
            assert result["label"] == "loved_it"
            cur.execute(
                "SELECT supersedes_reaction_id FROM personal.watch_reactions WHERE reaction_id = %s", (second_id,),
            )
            assert cur.fetchone() == (first_id,)
        finally:
            self._cleanup(cur, tconst, user_id)

    def test_clearing_a_reaction_reads_back_as_no_reaction(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        tconst, user_id = self._make_fixture_session(cur, monkeypatch)
        try:
            save_reaction(cur, tconst, "didnt_like_it", None)
            save_reaction(cur, tconst, None, None)
            assert get_reaction(cur, tconst) is None
        finally:
            self._cleanup(cur, tconst, user_id)

    def test_unknown_label_rejected(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        tconst, user_id = self._make_fixture_session(cur, monkeypatch)
        try:
            with pytest.raises(ValueError, match="Unknown reaction label"):
                save_reaction(cur, tconst, "sort_of_liked_it", None)
        finally:
            self._cleanup(cur, tconst, user_id)

    def test_get_reaction_for_unwatched_title_returns_none_not_an_exception(self, pg_conn):
        # Regression: a real production 500 was found live after checkpoint
        # A2 imported genuine unwatched candidates -- the pilot UI renders
        # a reaction widget for every result card regardless of watched
        # status, and GET /api/reaction/{tconst} crashed with an unhandled
        # LookupError for any of them (tt9000001 here has no watch_sessions
        # row at all in the seed fixture, exactly like a real candidate).
        cur = pg_conn.cursor()
        assert get_reaction(cur, "tt9000001") is None

    def test_save_reaction_for_unwatched_title_still_raises(self, pg_conn):
        # The write path must stay strict: you cannot record a reaction to
        # a film you have not watched. Only the read path was relaxed.
        cur = pg_conn.cursor()
        with pytest.raises(LookupError, match="not a watched title"):
            save_reaction(cur, "tt9000001", "liked_it", None)

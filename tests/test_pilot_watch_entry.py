import pytest

import pilot.watch_entry as watch_entry_mod
from pilot.watch_entry import (
    InvalidImdbReferenceError,
    TitleNotYetAcquiredError,
    add_watched_title,
    resolve_watch_entry_input,
)
from tests.conftest import requires_pg

EXISTING_TCONST = "tt9000004"  # fixture title, no watch_sessions row by default


@requires_pg
class TestWatchEntry:
    def _fixture_user(self, cur):
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-watchentry@example.com') RETURNING user_id")
        return cur.fetchone()[0]

    def _cleanup(self, cur, user_id, tconst=EXISTING_TCONST):
        cur.execute("DELETE FROM personal.watch_events WHERE user_id=%s", (user_id,))
        cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
        cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
        cur.connection.commit()

    def test_resolve_bare_tconst(self, pg_conn):
        tconst = resolve_watch_entry_input(pg_conn, EXISTING_TCONST)
        assert tconst == EXISTING_TCONST

    def test_resolve_imdb_url(self, pg_conn):
        tconst = resolve_watch_entry_input(pg_conn, f"https://www.imdb.com/title/{EXISTING_TCONST}/")
        assert tconst == EXISTING_TCONST

    def test_resolve_garbage_input_raises(self, pg_conn):
        with pytest.raises(InvalidImdbReferenceError):
            resolve_watch_entry_input(pg_conn, "The Wizard of Oz")

    def test_resolve_unknown_tconst_queues_and_raises(self, pg_conn):
        # A real-shaped but entirely fictional tconst, not in core.titles
        # and (being fictional) never in the pinned snapshot either --
        # must queue for later rather than fabricate a title row.
        # NOTE: tt0000001 is a REAL IMDb id ("Carmencita", 1894) and was
        # the first choice here -- confirmed live that it actually
        # exists in the pinned snapshot and gets correctly imported
        # rather than queued, which is correct behavior, just not what
        # this test needs. tt99999999 is an 8-digit id far beyond any
        # tconst allocated as of this snapshot.
        cur = pg_conn.cursor()
        fake_tconst = "tt99999999"
        cur.execute("SELECT 1 FROM core.titles WHERE tconst=%s", (fake_tconst,))
        assert cur.fetchone() is None, "test assumes this tconst is not already in the fixture"
        try:
            with pytest.raises(TitleNotYetAcquiredError):
                resolve_watch_entry_input(pg_conn, fake_tconst)
            cur.execute("SELECT 1 FROM provenance.pending_title_acquisitions WHERE tconst=%s", (fake_tconst,))
            assert cur.fetchone() is not None
        finally:
            cur.execute("DELETE FROM provenance.pending_title_acquisitions WHERE tconst=%s", (fake_tconst,))
            pg_conn.commit()

    def test_add_watched_title_creates_a_completed_session(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        user_id = self._fixture_user(cur)
        pg_conn.commit()
        monkeypatch.setattr(watch_entry_mod, "PILOT_USER_ID", user_id)
        try:
            result = add_watched_title(pg_conn, EXISTING_TCONST)
            assert result["tconst"] == EXISTING_TCONST
            assert result["current_status"] == "watched"

            cur.execute(
                "SELECT current_status FROM personal.watch_sessions WHERE session_id=%s", (result["session_id"],),
            )
            assert cur.fetchone() == ("watched",)
        finally:
            self._cleanup(cur, user_id)

    def test_add_watched_title_immediately_changes_eligibility(self, pg_conn, monkeypatch):
        # The exact invariant the controller required: after an
        # explicit watch entry, watched eligibility reflects it
        # immediately -- no caching, no separate "refresh" step needed.
        cur = pg_conn.cursor()
        user_id = self._fixture_user(cur)
        pg_conn.commit()
        monkeypatch.setattr(watch_entry_mod, "PILOT_USER_ID", user_id)
        import pilot.watched_membership as wm
        monkeypatch.setattr(wm, "PILOT_USER_ID", user_id)
        try:
            assert EXISTING_TCONST not in wm.get_watched_tconsts(cur)
            add_watched_title(pg_conn, EXISTING_TCONST)
            assert EXISTING_TCONST in wm.get_watched_tconsts(pg_conn.cursor())
        finally:
            self._cleanup(cur, user_id)

    def test_add_watched_title_never_touches_reactions(self, pg_conn, monkeypatch):
        # A watch entry must never implicitly create or touch a
        # reaction -- the inverse of the already-enforced rule that a
        # reaction never creates a watch entry.
        cur = pg_conn.cursor()
        user_id = self._fixture_user(cur)
        pg_conn.commit()
        monkeypatch.setattr(watch_entry_mod, "PILOT_USER_ID", user_id)
        try:
            add_watched_title(pg_conn, EXISTING_TCONST)
            cur.execute("SELECT COUNT(*) FROM personal.watch_reactions WHERE tconst=%s", (EXISTING_TCONST,))
            assert cur.fetchone()[0] == 0
        finally:
            self._cleanup(cur, user_id)

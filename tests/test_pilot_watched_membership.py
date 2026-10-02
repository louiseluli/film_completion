import pytest

from pilot.watched_membership import filter_tconsts_by_status, get_watched_tconsts
from tests.conftest import requires_pg

ALL_FIXTURE = ["tt9000001", "tt9000002", "tt9000003", "tt9000004", "tt9000005"]
WATCHED_SUBSET = ["tt9000001", "tt9000003"]  # tt9000002/4/5 stay unwatched -- a real mix, not all-or-nothing


@requires_pg
class TestWatchedMembership:
    @pytest.fixture
    def mixed_ledger(self, pg_conn):
        """A real mixed watched/unwatched pool -- this is the shape A2
        introduces (core.titles no longer == the watched cohort), built
        here against dedicated test-database fixtures, never the live
        database."""
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-ledger@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        import pilot.watched_membership as wm
        for t in WATCHED_SUBSET:
            cur.execute(
                "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
                "VALUES (%s, %s, now(), 'watched', 'fixture')", (user_id, t),
            )
        pg_conn.commit()
        old_user_id = wm.PILOT_USER_ID
        wm.PILOT_USER_ID = user_id
        yield user_id
        wm.PILOT_USER_ID = old_user_id
        cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
        cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
        pg_conn.commit()

    def test_get_watched_tconsts_matches_the_ledger_exactly(self, pg_conn, mixed_ledger):
        cur = pg_conn.cursor()
        watched = get_watched_tconsts(cur)
        assert watched == set(WATCHED_SUBSET)

    def test_filter_watched_keeps_only_ledger_members(self, pg_conn, mixed_ledger):
        cur = pg_conn.cursor()
        result = filter_tconsts_by_status(cur, ALL_FIXTURE, "watched")
        assert set(result) == set(WATCHED_SUBSET)

    def test_filter_unwatched_excludes_ledger_members(self, pg_conn, mixed_ledger):
        cur = pg_conn.cursor()
        result = filter_tconsts_by_status(cur, ALL_FIXTURE, "unwatched")
        assert set(result) == set(ALL_FIXTURE) - set(WATCHED_SUBSET)

    def test_filter_all_returns_everything_untouched(self, pg_conn, mixed_ledger):
        cur = pg_conn.cursor()
        result = filter_tconsts_by_status(cur, ALL_FIXTURE, "all")
        assert set(result) == set(ALL_FIXTURE)

    def test_invalid_status_raises(self, pg_conn, mixed_ledger):
        cur = pg_conn.cursor()
        with pytest.raises(ValueError, match="status must be one of"):
            filter_tconsts_by_status(cur, ALL_FIXTURE, "sort-of-watched")

    def test_changing_a_ledger_entry_immediately_changes_eligibility(self, pg_conn, mixed_ledger):
        # "Changing a watched entry must immediately affect eligibility"
        # -- no caching across calls.
        cur = pg_conn.cursor()
        user_id = mixed_ledger
        assert "tt9000002" in filter_tconsts_by_status(cur, ALL_FIXTURE, "unwatched")
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (%s, 'tt9000002', now(), 'watched', 'fixture')", (user_id,),
        )
        pg_conn.commit()
        assert "tt9000002" not in filter_tconsts_by_status(cur, ALL_FIXTURE, "unwatched")
        assert "tt9000002" in filter_tconsts_by_status(cur, ALL_FIXTURE, "watched")

import os

import pytest

from pipeline.postgres.watch_ledger import (
    InvalidImdbReferenceError,
    NoActiveSessionError,
    abandon_watch,
    complete_watch,
    correct_watch_event,
    describe_rewatch_frequency,
    pause_watch,
    parse_imdb_reference,
    resume_watch,
    start_watch,
    update_progress,
)


class TestParseImdbReference:
    def test_full_url_with_trailing_slash(self):
        assert parse_imdb_reference("https://www.imdb.com/title/tt27534307/") == "tt27534307"

    def test_full_url_without_trailing_slash(self):
        assert parse_imdb_reference("https://www.imdb.com/title/tt27534307") == "tt27534307"

    def test_url_without_www(self):
        assert parse_imdb_reference("https://imdb.com/title/tt0111161/") == "tt0111161"

    def test_url_with_query_params(self):
        assert parse_imdb_reference("https://www.imdb.com/title/tt27534307/?ref_=nv_sr_srsg") == "tt27534307"

    def test_bare_tconst(self):
        assert parse_imdb_reference("tt27534307") == "tt27534307"

    def test_bare_tconst_with_whitespace(self):
        assert parse_imdb_reference("  tt27534307  ") == "tt27534307"

    def test_invalid_input_raises(self):
        with pytest.raises(InvalidImdbReferenceError):
            parse_imdb_reference("Speak No Evil 2024")

    def test_empty_string_raises(self):
        with pytest.raises(InvalidImdbReferenceError):
            parse_imdb_reference("")

    def test_malformed_tconst_raises(self):
        with pytest.raises(InvalidImdbReferenceError):
            parse_imdb_reference("tt")


class TestDescribeRewatchFrequency:
    def test_zero_is_not_yet_watched(self):
        assert describe_rewatch_frequency(0) == "not yet watched"

    def test_one(self):
        assert describe_rewatch_frequency(1) == "watched once"

    def test_two(self):
        assert describe_rewatch_frequency(2) == "watched twice"

    def test_three_to_four(self):
        assert describe_rewatch_frequency(3) == "watched a few times"
        assert describe_rewatch_frequency(4) == "watched a few times"

    def test_five_to_nine(self):
        assert describe_rewatch_frequency(5) == "watched several times"
        assert describe_rewatch_frequency(9) == "watched several times"

    def test_ten_plus(self):
        assert describe_rewatch_frequency(10) == "on repeat"
        assert describe_rewatch_frequency(50) == "on repeat"


# ── Integration tests against the real film_completion_v2 shadow
# database (never production, never SQLite) -- skipped entirely if the
# Postgres credentials aren't in the environment, so the main suite
# stays runnable anywhere. ──

pg_available = bool(os.environ.get("FILM_COMPLETION_PG_ADMIN_PASSWORD"))
requires_pg = pytest.mark.skipif(not pg_available, reason="requires a live film_completion_v2 connection")


@pytest.fixture
def pg_conn():
    import psycopg2

    conn = psycopg2.connect(
        f"dbname=film_completion_v2 user=film_completion_admin host=localhost "
        f"password={os.environ['FILM_COMPLETION_PG_ADMIN_PASSWORD']}"
    )
    yield conn
    conn.rollback()
    conn.close()


@pytest.fixture
def test_user(pg_conn):
    cur = pg_conn.cursor()
    cur.execute(
        "INSERT INTO personal.users (display_name) VALUES ('pytest-watch-ledger') RETURNING user_id"
    )
    user_id = cur.fetchone()[0]
    pg_conn.commit()
    yield user_id
    cur.execute("DELETE FROM personal.watch_events WHERE user_id = %s", (user_id,))
    cur.execute("DELETE FROM personal.watch_sessions WHERE user_id = %s", (user_id,))
    cur.execute("DELETE FROM personal.users WHERE user_id = %s", (user_id,))
    pg_conn.commit()


@pytest.fixture
def known_tconst(pg_conn):
    """A tconst guaranteed to already exist in core.titles (no
    acquisition needed) -- The Shawshank Redemption, part of the
    watched cohort import."""
    cur = pg_conn.cursor()
    cur.execute("SELECT tconst FROM core.titles LIMIT 1")
    return cur.fetchone()[0]


@requires_pg
class TestStartWatch:
    def test_creates_a_watching_session(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        assert session.tconst == known_tconst
        assert session.current_status == "watching"

    def test_repeated_start_is_idempotent(self, pg_conn, test_user, known_tconst):
        first = start_watch(pg_conn, test_user, known_tconst)
        second = start_watch(pg_conn, test_user, known_tconst)
        assert first.session_id == second.session_id

    def test_accepts_full_imdb_url(self, pg_conn, test_user, known_tconst):
        url = f"https://www.imdb.com/title/{known_tconst}/"
        session = start_watch(pg_conn, test_user, url)
        assert session.tconst == known_tconst


@requires_pg
class TestProgressPauseResume:
    def test_update_progress_by_minutes(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        updated = update_progress(pg_conn, session.session_id, minutes=45)
        cur = pg_conn.cursor()
        cur.execute("SELECT progress_seconds FROM personal.watch_sessions WHERE session_id=%s", (updated.session_id,))
        assert cur.fetchone()[0] == 2700

    def test_pause_then_resume(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        paused = pause_watch(pg_conn, session.session_id)
        assert paused.current_status == "paused"
        resumed = resume_watch(pg_conn, session.session_id)
        assert resumed.current_status == "watching"


@requires_pg
class TestCompleteAndAbandon:
    def test_complete_sets_watched_and_completed_at(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        completed = complete_watch(pg_conn, session.session_id)
        assert completed.current_status == "watched"
        assert completed.completed_at is not None

    def test_complete_with_rating_stores_rating_separately_from_completed_at(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        complete_watch(pg_conn, session.session_id, rating=9)
        cur = pg_conn.cursor()
        cur.execute("SELECT rating, rated_at, completed_at FROM personal.watch_sessions WHERE session_id=%s",
                    (session.session_id,))
        rating, rated_at, completed_at = cur.fetchone()
        assert rating == 9
        assert rated_at is not None
        assert completed_at is not None

    def test_abandon_sets_abandoned_status(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        abandoned = abandon_watch(pg_conn, session.session_id, notes="stopped after 20 minutes")
        assert abandoned.current_status == "abandoned"

    def test_rewatch_after_completion_creates_a_new_session(self, pg_conn, test_user, known_tconst):
        first = start_watch(pg_conn, test_user, known_tconst)
        complete_watch(pg_conn, first.session_id)
        second = start_watch(pg_conn, test_user, known_tconst)
        assert second.session_id != first.session_id
        assert second.current_status == "watching"


@requires_pg
class TestCurrentWatchState:
    def test_watching_is_not_counted_as_completed(self, pg_conn, test_user, known_tconst):
        start_watch(pg_conn, test_user, known_tconst)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT current_status, completion_count FROM personal.current_watch_state "
            "WHERE user_id=%s AND tconst=%s", (test_user, known_tconst),
        )
        status, completion_count = cur.fetchone()
        assert status == "watching"
        assert completion_count == 0

    def test_completion_count_increments_on_rewatch(self, pg_conn, test_user, known_tconst):
        s1 = start_watch(pg_conn, test_user, known_tconst)
        complete_watch(pg_conn, s1.session_id)
        s2 = start_watch(pg_conn, test_user, known_tconst)
        complete_watch(pg_conn, s2.session_id)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT completion_count FROM personal.current_watch_state WHERE user_id=%s AND tconst=%s",
            (test_user, known_tconst),
        )
        assert cur.fetchone()[0] == 2


@requires_pg
class TestCorrectWatchEvent:
    def test_correction_appends_new_event_without_deleting_original(self, pg_conn, test_user, known_tconst):
        session = start_watch(pg_conn, test_user, known_tconst)
        complete_watch(pg_conn, session.session_id)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT event_id FROM personal.watch_events WHERE session_id=%s AND event_type='completed'",
            (session.session_id,),
        )
        original_event_id = cur.fetchone()[0]
        before_count = _event_count(cur, session.session_id)

        correct_watch_event(pg_conn, original_event_id, "I hadn't actually finished it")

        after_count = _event_count(cur, session.session_id)
        assert after_count == before_count + 1
        cur.execute("SELECT event_type FROM personal.watch_events WHERE event_id=%s", (original_event_id,))
        assert cur.fetchone()[0] == "completed"  # untouched


def _event_count(cur, session_id):
    cur.execute("SELECT count(*) FROM personal.watch_events WHERE session_id=%s", (session_id,))
    return cur.fetchone()[0]


@requires_pg
class TestNoActiveSession:
    def test_progress_on_nonexistent_session_raises(self, pg_conn):
        with pytest.raises(NoActiveSessionError):
            update_progress(pg_conn, 999999999, minutes=10)

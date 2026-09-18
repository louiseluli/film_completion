import os

import pytest

from pipeline.postgres.migrate_legacy_watch_ledger import migrate_legacy_watched_titles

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
def synthetic_legacy_fixture(pg_conn):
    """A test user with a couple of legacy user_watch_events rows (one
    rated, one not) and a throwaway source snapshot to migrate from --
    isolated from the real 2,357-title production data."""
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO personal.users (display_name) VALUES ('pytest-legacy-migration') RETURNING user_id")
    user_id = cur.fetchone()[0]
    cur.execute("SELECT tconst FROM core.titles LIMIT 2")
    tconsts = [r[0] for r in cur.fetchall()]

    snapshot_id = "pytest_legacy_snapshot"
    cur.execute(
        "INSERT INTO provenance.source_snapshots (snapshot_id, source, file_path, sha256, row_count) "
        "VALUES (%s, 'watched_csv', 'test.csv', 'deadbeef', 2) ON CONFLICT (snapshot_id) DO NOTHING",
        (snapshot_id,),
    )
    cur.execute(
        "INSERT INTO personal.user_watch_events (user_id, tconst, rating, rated_at, source) VALUES "
        "(%s, %s, 9, '2020-01-01', 'imdb_export'), (%s, %s, NULL, NULL, 'imdb_export')",
        (user_id, tconsts[0], user_id, tconsts[1]),
    )
    pg_conn.commit()
    yield user_id, snapshot_id, tconsts

    cur.execute("DELETE FROM personal.watch_events WHERE user_id = %s", (user_id,))
    cur.execute("DELETE FROM personal.watch_sessions WHERE user_id = %s", (user_id,))
    cur.execute("DELETE FROM personal.user_watch_events WHERE user_id = %s", (user_id,))
    cur.execute("DELETE FROM provenance.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
    cur.execute("DELETE FROM personal.users WHERE user_id = %s", (user_id,))
    pg_conn.commit()


@requires_pg
class TestMigrateLegacyWatchedTitles:
    def test_migrates_all_legacy_titles(self, pg_conn, synthetic_legacy_fixture):
        user_id, snapshot_id, tconsts = synthetic_legacy_fixture
        result = migrate_legacy_watched_titles(pg_conn, user_id, snapshot_id)
        assert result["total_legacy_titles"] == 2
        assert result["newly_migrated"] == 2
        assert result["already_migrated_skipped"] == 0
        assert result["ratings_carried_over"] == 1

    def test_creates_watched_sessions_with_unknown_dates(self, pg_conn, synthetic_legacy_fixture):
        user_id, snapshot_id, tconsts = synthetic_legacy_fixture
        migrate_legacy_watched_titles(pg_conn, user_id, snapshot_id)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT current_status, started_at_precision, completed_at FROM personal.watch_sessions "
            "WHERE user_id=%s AND tconst=%s", (user_id, tconsts[0]),
        )
        status, precision, completed_at = cur.fetchone()
        assert status == "watched"
        assert precision == "unknown_estimated"
        assert completed_at is None  # never invented

    def test_rating_preserved_separately_from_completion(self, pg_conn, synthetic_legacy_fixture):
        user_id, snapshot_id, tconsts = synthetic_legacy_fixture
        migrate_legacy_watched_titles(pg_conn, user_id, snapshot_id)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT rating, rated_at FROM personal.watch_sessions WHERE user_id=%s AND tconst=%s",
            (user_id, tconsts[0]),
        )
        rating, rated_at = cur.fetchone()
        assert rating == 9
        assert rated_at.date().isoformat() == "2020-01-01"

    def test_rerun_is_idempotent_no_duplicates(self, pg_conn, synthetic_legacy_fixture):
        user_id, snapshot_id, tconsts = synthetic_legacy_fixture
        migrate_legacy_watched_titles(pg_conn, user_id, snapshot_id)
        second = migrate_legacy_watched_titles(pg_conn, user_id, snapshot_id)
        assert second["newly_migrated"] == 0
        assert second["already_migrated_skipped"] == 2

        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
        assert cur.fetchone()[0] == 2  # not 4
        cur.execute("SELECT count(*) FROM personal.watch_events WHERE user_id=%s", (user_id,))
        assert cur.fetchone()[0] == 2  # not 4

    def test_current_watch_state_shows_watched_not_watching(self, pg_conn, synthetic_legacy_fixture):
        user_id, snapshot_id, tconsts = synthetic_legacy_fixture
        migrate_legacy_watched_titles(pg_conn, user_id, snapshot_id)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT current_status FROM personal.current_watch_state WHERE user_id=%s AND tconst=%s",
            (user_id, tconsts[0]),
        )
        assert cur.fetchone()[0] == "watched"

    def test_unknown_snapshot_raises(self, pg_conn, synthetic_legacy_fixture):
        user_id, _snapshot_id, _tconsts = synthetic_legacy_fixture
        with pytest.raises(ValueError):
            migrate_legacy_watched_titles(pg_conn, user_id, "does_not_exist")

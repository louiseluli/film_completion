import csv
import os

import pytest

from pipeline.postgres.watch_csv_sync import (
    apply_csv_import,
    export_full_history_csv,
    export_watched_csv,
    preview_csv_import,
)

pg_available = bool(os.environ.get("FILM_COMPLETION_PG_ADMIN_PASSWORD"))
requires_pg = pytest.mark.skipif(not pg_available, reason="requires a live film_completion_v2 connection")

CSV_HEADER = [
    "Position", "Const", "Created", "Modified", "Description", "Title", "Original Title",
    "URL", "Title Type", "IMDb Rating", "Runtime (mins)", "Year", "Genres", "Num Votes",
    "Release Date", "Directors", "Your Rating", "Date Rated",
]


def _write_csv(path, tconsts):
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)
        for i, t in enumerate(tconsts, start=1):
            writer.writerow([i, t, "2026-01-01", "2026-01-01", "", "Some Title", "Some Title",
                              f"https://www.imdb.com/title/{t}/", "Movie", "7.0", "100", "2020",
                              "Drama", "1000", "2020-01-01", "Someone", "", ""])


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
def test_user_with_one_watched(pg_conn):
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO personal.users (display_name) VALUES ('pytest-csv-sync') RETURNING user_id")
    user_id = cur.fetchone()[0]
    cur.execute("SELECT tconst FROM core.titles LIMIT 2")
    tconsts = [r[0] for r in cur.fetchall()]
    cur.execute(
        "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, started_at_precision, current_status) "
        "VALUES (%s, %s, now(), 'unknown_estimated', 'watched') RETURNING session_id",
        (user_id, tconsts[0]),
    )
    session_id = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO personal.watch_events (session_id, user_id, tconst, event_type, occurred_at, source) "
        "VALUES (%s, %s, %s, 'completed', now(), 'test_setup')", (session_id, user_id, tconsts[0]),
    )
    pg_conn.commit()
    yield user_id, tconsts

    cur.execute("DELETE FROM personal.watch_events WHERE user_id=%s", (user_id,))
    cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
    cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
    cur.execute("DELETE FROM provenance.source_snapshots WHERE source='watched_csv' AND snapshot_id LIKE 'csv_import_%'")
    pg_conn.commit()


@requires_pg
class TestPreviewCsvImport:
    def test_identifies_additions_and_already_watched(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        csv_path = tmp_path / "watched.csv"
        _write_csv(csv_path, tconsts)  # both titles: one already watched, one new

        preview = preview_csv_import(pg_conn, str(csv_path), user_id)
        assert preview.additions == [tconsts[1]]
        assert preview.already_watched == [tconsts[0]]

    def test_identifies_db_only_titles_without_touching_them(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        csv_path = tmp_path / "empty.csv"
        _write_csv(csv_path, [])

        preview = preview_csv_import(pg_conn, str(csv_path), user_id)
        assert preview.db_only == [tconsts[0]]
        assert preview.additions == []

    def test_flags_unknown_tconst(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        csv_path = tmp_path / "unknown.csv"
        _write_csv(csv_path, ["tt99999999"])

        preview = preview_csv_import(pg_conn, str(csv_path), user_id)
        assert preview.unknown_tconsts == ["tt99999999"]
        assert preview.additions == []


@requires_pg
class TestApplyCsvImport:
    def test_adds_only_new_titles(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        csv_path = tmp_path / "watched.csv"
        _write_csv(csv_path, tconsts)

        result = apply_csv_import(pg_conn, str(csv_path), user_id)
        assert result["added"] == [tconsts[1]]
        assert result["already_watched_skipped"] == 1

    def test_older_csv_does_not_erase_db_only_titles(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        csv_path = tmp_path / "older.csv"
        _write_csv(csv_path, [])  # an "older" CSV that doesn't know about tconsts[0]

        apply_csv_import(pg_conn, str(csv_path), user_id)
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT current_status FROM personal.current_watch_state WHERE user_id=%s AND tconst=%s",
            (user_id, tconsts[0]),
        )
        assert cur.fetchone()[0] == "watched"  # untouched, not erased

    def test_reimporting_same_csv_is_idempotent(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        csv_path = tmp_path / "watched.csv"
        _write_csv(csv_path, tconsts)

        first = apply_csv_import(pg_conn, str(csv_path), user_id)
        second = apply_csv_import(pg_conn, str(csv_path), user_id)
        assert first["added"] == [tconsts[1]]
        assert second["added"] == []

        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
        assert cur.fetchone()[0] == 2  # one from setup, one from the single real addition


@requires_pg
class TestExports:
    def test_export_watched_csv_contains_watched_title(self, pg_conn, test_user_with_one_watched, tmp_path):
        user_id, tconsts = test_user_with_one_watched
        out_path = tmp_path / "export.csv"
        count = export_watched_csv(pg_conn, str(out_path), user_id)
        assert count == 1
        with open(out_path) as f:
            content = f.read()
        assert tconsts[0] in content
        assert tconsts[1] not in content

    def test_export_full_history_includes_every_session(self, pg_conn, test_user_with_one_watched, tmp_path):
        from pipeline.postgres.watch_ledger import start_watch

        user_id, tconsts = test_user_with_one_watched
        start_watch(pg_conn, user_id, tconsts[1])  # a second, in-progress session
        out_path = tmp_path / "history.csv"
        count = export_full_history_csv(pg_conn, str(out_path), user_id)
        assert count == 2

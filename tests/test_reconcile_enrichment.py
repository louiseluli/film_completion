import json
import sqlite3

import pytest

from pipeline.postgres.reconcile_enrichment import reconcile_cinemorgue, reconcile_ddd, reconcile_tmdb, sync_watched_titles


class FakeCursor:
    """Records every execute_values-style insert without needing a
    real Postgres connection -- captures (sql, rows) pairs so tests can
    assert on exactly what would have been written."""
    def __init__(self):
        self.inserts = []

    def record(self, sql, rows):
        self.inserts.append((sql, rows))

    def rows_for(self, table_fragment):
        for sql, rows in self.inserts:
            if table_fragment in sql:
                return rows
        return None

    def close(self):
        pass


def fake_execute_values(cur, sql, rows):
    cur.record(sql, rows)


def _sqlite_with_title_enrichment():
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY, tmdb_id INTEGER, overview TEXT, tagline TEXT,
            poster_path TEXT, backdrop_path TEXT, spoken_languages TEXT, origin_country TEXT,
            original_language TEXT, budget INTEGER, revenue INTEGER, tmdb_vote_average REAL,
            tmdb_vote_count INTEGER, tmdb_popularity REAL, tmdb_genres TEXT, enriched_at TEXT,
            wikidata_id TEXT
        )
    """)
    conn.execute("CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT)")
    return conn


class TestReconcileTmdb:
    def test_matched_title_gets_identity_detail_and_genres(self, monkeypatch):
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = _sqlite_with_title_enrichment()
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', 578, 'A shark movie', 'tagline', 'p.jpg', 'b.jpg', "
            "'[{\"iso\":\"en\",\"name\":\"English\"}]', '[\"US\"]', 'en', 1000, 5000, 8.1, 500, 20.0, "
            "'[\"Adventure\",\"Horror\"]', '2026-01-01', 'Q1000')"
        )
        cur = FakeCursor()
        result = reconcile_tmdb(conn, cur, ["tt1"])

        identity_rows = cur.rows_for("tmdb_identity")
        assert identity_rows == [("tt1", 578, "matched", "2026-01-01", None)]
        detail_rows = cur.rows_for("tmdb_detail")
        assert detail_rows[0][0] == "tt1"
        assert detail_rows[0][5] == "en"  # original_language
        genre_rows = cur.rows_for("tmdb_genres")
        assert set(genre_rows) == {("tt1", "Adventure"), ("tt1", "Horror")}
        assert result["wikidata_ids_found"] == {"tt1": "Q1000"}

    def test_no_match_title_gets_identity_only_no_detail(self, monkeypatch):
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = _sqlite_with_title_enrichment()
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt2', NULL, NULL, NULL, NULL, NULL, NULL, NULL, "
            "NULL, NULL, NULL, NULL, NULL, NULL, NULL, '2026-01-01', NULL)"
        )
        cur = FakeCursor()
        reconcile_tmdb(conn, cur, ["tt2"])
        identity_rows = cur.rows_for("tmdb_identity")
        assert identity_rows == [("tt2", None, "no_match", "2026-01-01", None)]
        detail_rows = cur.rows_for("tmdb_detail")
        assert detail_rows == []

    def test_media_type_propagates_when_column_exists(self, monkeypatch):
        # SQLite dbs that predate the media-type-aware resolver don't
        # have this column at all -- the two tests above (unmodified
        # schema) confirm that case falls back to NULL rather than
        # erroring. This confirms the value actually comes through once
        # the column is there.
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = _sqlite_with_title_enrichment()
        conn.execute("ALTER TABLE title_enrichment ADD COLUMN tmdb_media_type TEXT")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at, tmdb_media_type) "
            "VALUES ('tt3', 4321, '2026-01-01', 'tv')"
        )
        cur = FakeCursor()
        reconcile_tmdb(conn, cur, ["tt3"])
        identity_rows = cur.rows_for("tmdb_identity")
        assert identity_rows == [("tt3", 4321, "matched", "2026-01-01", "tv")]


class TestReconcileDdd:
    def test_reports_titles_not_yet_processed(self, monkeypatch):
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_ddd_attempts (tconst TEXT PRIMARY KEY, status TEXT, completed_at TEXT)")
        conn.execute("CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, category TEXT, result TEXT)")
        conn.execute("INSERT INTO title_ddd_attempts VALUES ('tt1', 'matched', '2026-01-01')")
        cur = FakeCursor()
        result = reconcile_ddd(conn, cur, ["tt1", "tt2"])
        assert result["not_yet_processed"] == ["tt2"]
        assert result["content"] == 1


class FakeConn:
    """Minimal stand-in for a psycopg2 connection: .cursor() returns
    the same FakeCursor every time, .commit() is a no-op -- enough for
    sync_watched_titles, which only ever calls those two methods on
    pconn."""
    def __init__(self, cur):
        self._cur = cur

    def cursor(self):
        return self._cur

    def commit(self):
        pass


class TestSyncWatchedTitles:
    def test_rejects_unknown_source(self):
        with pytest.raises(ValueError, match="unknown source"):
            sync_watched_titles(None, None, ["tt1"], sources=("tmdb", "not_a_real_source"))

    def test_only_requested_sources_run(self, monkeypatch):
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = _sqlite_with_title_enrichment()
        conn.execute("CREATE TABLE title_wikidata_full_attempts (tconst TEXT, status TEXT, completed_at TEXT)")
        conn.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn.execute("CREATE TABLE title_wikidata_themes (tconst TEXT, theme_qid TEXT, theme_label TEXT, source TEXT)")
        conn.execute("CREATE TABLE title_awards (tconst TEXT, award_qid TEXT, award_label TEXT, result TEXT, ceremony_qid TEXT, ceremony_label TEXT, year TEXT)")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', 578, 'desc', 'tag', 'p.jpg', 'b.jpg', NULL, NULL, "
            "'en', NULL, NULL, NULL, NULL, NULL, NULL, '2026-01-01', 'Q1000')"
        )
        cur = FakeCursor()
        report = sync_watched_titles(conn, FakeConn(cur), ["tt1"], sources=("tmdb",))
        assert set(report) == {"tmdb"}
        # Cinemorgue/review_scores tables must never be touched when
        # not requested -- this is the whole point of a source-scoped
        # sync for a source-specific batch.
        assert cur.rows_for("cinemorgue_status") is None
        assert cur.rows_for("review_scores") is None

    def test_wikidata_alone_still_gets_wikidata_id_from_tmdb(self, monkeypatch):
        # enrichment.wikidata_facts.wikidata_id has always come from
        # TMDB's own external_ids, not an independent Wikidata fetch --
        # requesting only 'wikidata' must still read it off title_enrichment.
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = _sqlite_with_title_enrichment()
        conn.execute("CREATE TABLE title_wikidata_full_attempts (tconst TEXT, status TEXT, completed_at TEXT)")
        conn.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn.execute("CREATE TABLE title_wikidata_themes (tconst TEXT, theme_qid TEXT, theme_label TEXT, source TEXT)")
        conn.execute("CREATE TABLE title_awards (tconst TEXT, award_qid TEXT, award_label TEXT, result TEXT, ceremony_qid TEXT, ceremony_label TEXT, year TEXT)")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', 578, NULL, NULL, NULL, NULL, NULL, NULL, "
            "NULL, NULL, NULL, NULL, NULL, NULL, NULL, '2026-01-01', 'Q1000')"
        )
        conn.execute("INSERT INTO title_wikidata_full_attempts VALUES ('tt1', 'full_success_with_data', '2026-01-01')")
        cur = FakeCursor()
        report = sync_watched_titles(conn, FakeConn(cur), ["tt1"], sources=("wikidata",))
        assert set(report) == {"wikidata"}
        facts_rows = cur.rows_for("wikidata_facts")
        assert facts_rows == [("tt1", "Q1000", "full_success_with_data", "2026-01-01")]
        # tmdb_identity itself was never requested, so it's never written.
        assert cur.rows_for("tmdb_identity") is None


class TestReconcileCinemorgue:
    def test_unattempted_titles_marked_blocked_with_reason(self, monkeypatch):
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_cinemorgue_attempts (tconst TEXT PRIMARY KEY, status TEXT, completed_at TEXT)")
        conn.execute("""CREATE TABLE cinemorgue_deaths (
            tconst TEXT, nconst TEXT, actor_name TEXT, character_name TEXT,
            death_description TEXT, death_sex TEXT, source_type TEXT, scraped_at TEXT)""")
        conn.execute("INSERT INTO title_cinemorgue_attempts VALUES ('tt1', 'matched', '2026-01-01')")
        cur = FakeCursor()
        result = reconcile_cinemorgue(conn, cur, ["tt1", "tt2"], core_nconsts=set())
        assert result["blocked_recorded"] == 1
        status_rows = [r for sql, rows in cur.inserts if "cinemorgue_status" in sql for r in rows]
        blocked = [r for r in status_rows if r[0] == "tt2"]
        assert blocked == [("tt2", "blocked", "not_attempted_provider_blocked")]

    def test_death_nconst_dropped_when_not_in_core_persons(self, monkeypatch):
        monkeypatch.setattr("psycopg2.extras.execute_values", fake_execute_values)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_cinemorgue_attempts (tconst TEXT PRIMARY KEY, status TEXT, completed_at TEXT)")
        conn.execute("""CREATE TABLE cinemorgue_deaths (
            tconst TEXT, nconst TEXT, actor_name TEXT, character_name TEXT,
            death_description TEXT, death_sex TEXT, source_type TEXT, scraped_at TEXT)""")
        conn.execute("INSERT INTO cinemorgue_deaths VALUES ('tt1', 'nm999', 'Someone', 'Char', 'desc', 'male', 'film', '2026-01-01')")
        cur = FakeCursor()
        reconcile_cinemorgue(conn, cur, ["tt1"], core_nconsts=set())  # nm999 not in core
        deaths_rows = cur.rows_for("cinemorgue_deaths")
        assert deaths_rows[0][1] is None  # nconst dropped, not FK-violating

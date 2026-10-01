"""reconcile_tmdb's guarded upsert (ON CONFLICT ... DO UPDATE ... WHERE
resolution_state = 'needs_reevaluation' AND EXCLUDED.resolution_state
= 'matched') must prove BOTH transitions a manually-marked
needs_reevaluation row (migration 036 -- a TV title whose prior
no_match came from the movie_results-only bug) can go through:
staying put when a legacy sync still only carries the old, stale
no_match (SQLite hasn't been re-run against the fixed resolver yet),
and moving forward to a genuine match once SQLite has one. Uses a REAL
Postgres connection (not the FakeCursor used elsewhere in
test_reconcile_enrichment.py) specifically to prove the actual
ON CONFLICT behavior, not a mocked approximation of it.
"""
import sqlite3

import psycopg2.extras
import pytest

from pipeline.postgres.reconcile_enrichment import reconcile_tmdb
from tests.conftest import requires_pg


def _sqlite_title_enrichment(tconst, *, tmdb_id=None, media_type=None):
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY, tmdb_id INTEGER, overview TEXT, tagline TEXT,
            poster_path TEXT, backdrop_path TEXT, spoken_languages TEXT, origin_country TEXT,
            original_language TEXT, budget INTEGER, revenue INTEGER, tmdb_vote_average REAL,
            tmdb_vote_count INTEGER, tmdb_popularity REAL, tmdb_genres TEXT, enriched_at TEXT,
            wikidata_id TEXT, tmdb_media_type TEXT
        )
    """)
    conn.execute("CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT)")
    conn.execute(
        "INSERT INTO title_enrichment VALUES (?, ?, NULL, NULL, NULL, NULL, NULL, NULL, "
        "NULL, NULL, NULL, NULL, NULL, NULL, NULL, '2026-01-01', NULL, ?)",
        (tconst, tmdb_id, media_type),
    )
    return conn


def _sqlite_with_stale_no_match(tconst):
    # The stale, pre-fix state: a TV title the OLD movie_results-only
    # code already durably cached as a no-match, never re-attempted.
    return _sqlite_title_enrichment(tconst, tmdb_id=None, media_type=None)


@requires_pg
class TestNeedsReevaluationSurvivesReconciliation:
    def _reset(self, cur, tconst):
        cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst=%s", (tconst,))
        cur.connection.commit()

    def test_legacy_sync_does_not_overwrite_needs_reevaluation_with_stale_no_match(self, pg_conn):
        cur = pg_conn.cursor()
        tconst = "tt9000001"
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state) "
            "VALUES (%s, NULL, 'needs_reevaluation')", (tconst,),
        )
        pg_conn.commit()

        sconn = _sqlite_with_stale_no_match(tconst)
        try:
            reconcile_tmdb(sconn, cur, [tconst])
            pg_conn.commit()

            cur.execute("SELECT resolution_state FROM enrichment.tmdb_identity WHERE tconst=%s", (tconst,))
            assert cur.fetchone()[0] == "needs_reevaluation"
        finally:
            self._reset(cur, tconst)
            sconn.close()

    def test_fresh_verified_match_replaces_needs_reevaluation(self, pg_conn):
        # The other half of the same guard: once SQLite genuinely has
        # a match (the fixed resolver found it under tv_results), the
        # pending state must actually move forward, not stay stuck
        # forever just because the guard exists.
        cur = pg_conn.cursor()
        tconst = "tt9000002"
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state) "
            "VALUES (%s, NULL, 'needs_reevaluation')", (tconst,),
        )
        pg_conn.commit()

        sconn = _sqlite_title_enrichment(tconst, tmdb_id=4321, media_type="tv")
        try:
            reconcile_tmdb(sconn, cur, [tconst])
            pg_conn.commit()

            cur.execute(
                "SELECT tmdb_id, resolution_state, media_type FROM enrichment.tmdb_identity WHERE tconst=%s",
                (tconst,),
            )
            assert cur.fetchone() == (4321, "matched", "tv")
        finally:
            self._reset(cur, tconst)
            sconn.close()

    def test_already_matched_row_is_still_never_touched(self, pg_conn):
        # Confirms the guard doesn't widen into a general overwrite --
        # a row that's already genuinely 'matched' stays exactly as-is
        # even if SQLite's copy has since changed (same principle as
        # the original ON CONFLICT DO NOTHING, preserved for every
        # state except needs_reevaluation specifically).
        cur = pg_conn.cursor()
        tconst = "tt9000003"
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state) "
            "VALUES (%s, 111, 'matched')", (tconst,),
        )
        pg_conn.commit()

        sconn = _sqlite_title_enrichment(tconst, tmdb_id=999, media_type="movie")
        try:
            reconcile_tmdb(sconn, cur, [tconst])
            pg_conn.commit()
            cur.execute("SELECT tmdb_id, resolution_state FROM enrichment.tmdb_identity WHERE tconst=%s", (tconst,))
            assert cur.fetchone() == (111, "matched")
        finally:
            self._reset(cur, tconst)
            sconn.close()

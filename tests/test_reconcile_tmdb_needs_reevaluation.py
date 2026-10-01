"""reconcile_tmdb's INSERT ... ON CONFLICT (tconst) DO NOTHING means an
existing enrichment.tmdb_identity row is never touched by a later
sync -- this is what must protect a title manually marked
needs_reevaluation (migration 036) from being silently overwritten
back to a false no_match by a legacy SQLite-side reconciliation run
that still has the stale, pre-fix no_match cached. Uses a REAL
Postgres connection (not the FakeCursor used elsewhere in
test_reconcile_enrichment.py) specifically to prove the actual
ON CONFLICT behavior, not a mocked approximation of it.
"""
import sqlite3

import psycopg2.extras
import pytest

from pipeline.postgres.reconcile_enrichment import reconcile_tmdb
from tests.conftest import requires_pg


def _sqlite_with_stale_no_match(tconst):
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
    # The stale, pre-fix state: a TV title the OLD movie_results-only
    # code already durably cached as a no-match, never re-attempted.
    conn.execute(
        "INSERT INTO title_enrichment VALUES (?, NULL, NULL, NULL, NULL, NULL, NULL, NULL, "
        "NULL, NULL, NULL, NULL, NULL, NULL, NULL, '2026-01-01', NULL)", (tconst,),
    )
    return conn


@requires_pg
class TestNeedsReevaluationSurvivesReconciliation:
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
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst=%s", (tconst,))
            pg_conn.commit()
            sconn.close()

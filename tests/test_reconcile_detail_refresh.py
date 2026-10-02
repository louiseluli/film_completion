"""reconcile_tmdb/reconcile_wikidata/reconcile_ddd's detail-level
tables (tmdb_detail, wikidata_facts, ddd_content) used ON CONFLICT
(tconst) DO NOTHING -- fine the first time a row is ever written, but
silently dropping every later refresh once a row already exists. Real
impact confirmed against film_completion_v2: a title matched before
its TMDB full detail was ever fetched (tmdb_id set, enriched_at NULL)
gets a real, mostly-NULL placeholder row; once SQLite later completes
a genuine full-detail fetch, the fresh data was never reaching
Postgres on resync. Uses a REAL Postgres connection to prove the
actual upsert behavior, not a mocked approximation."""
import sqlite3

import pytest

from pipeline.postgres.reconcile_enrichment import reconcile_ddd, reconcile_tmdb, reconcile_wikidata
from tests.conftest import requires_pg


def _sqlite_title_enrichment(tconst, **fields):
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
    defaults = dict(
        tmdb_id=None, overview=None, tagline=None, poster_path=None, backdrop_path=None,
        spoken_languages=None, origin_country=None, original_language=None, budget=None,
        revenue=None, tmdb_vote_average=None, tmdb_vote_count=None, tmdb_popularity=None,
        tmdb_genres=None, enriched_at=None, wikidata_id=None,
    )
    defaults.update(fields)
    conn.execute(
        "INSERT INTO title_enrichment VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tconst, defaults["tmdb_id"], defaults["overview"], defaults["tagline"], defaults["poster_path"],
         defaults["backdrop_path"], defaults["spoken_languages"], defaults["origin_country"],
         defaults["original_language"], defaults["budget"], defaults["revenue"], defaults["tmdb_vote_average"],
         defaults["tmdb_vote_count"], defaults["tmdb_popularity"], defaults["tmdb_genres"],
         defaults["enriched_at"], defaults["wikidata_id"]),
    )
    return conn


@requires_pg
class TestTmdbDetailRefresh:
    def test_full_detail_overwrites_a_stale_identity_only_placeholder_row(self, pg_conn):
        cur = pg_conn.cursor()
        tconst = "tt9000005"
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state) "
            "VALUES (%s, 555, 'matched')", (tconst,),
        )
        pg_conn.commit()
        try:
            # First sync: identity-only state (enriched_at NULL) -- this
            # is the real shape of a title matched but not yet detailed.
            sconn1 = _sqlite_title_enrichment(tconst, tmdb_id=555)
            reconcile_tmdb(sconn1, cur, [tconst])
            pg_conn.commit()
            cur.execute("SELECT overview, enriched_at FROM enrichment.tmdb_detail WHERE tconst=%s", (tconst,))
            assert cur.fetchone() == (None, None)

            # Second sync: SQLite has now completed a genuine full-detail
            # fetch. The real row must actually land, not be dropped.
            sconn2 = _sqlite_title_enrichment(
                tconst, tmdb_id=555, overview="A real plot summary", original_language="en",
                tmdb_vote_average=7.5, tmdb_vote_count=100, enriched_at="2026-10-01T00:00:00+00:00",
            )
            reconcile_tmdb(sconn2, cur, [tconst])
            pg_conn.commit()
            cur.execute(
                "SELECT overview, vote_average, vote_count, enriched_at FROM enrichment.tmdb_detail WHERE tconst=%s",
                (tconst,),
            )
            overview, vote_average, vote_count, enriched_at = cur.fetchone()
            assert (overview, vote_average, vote_count) == ("A real plot summary", 7.5, 100)
            assert enriched_at is not None
        finally:
            cur.execute("DELETE FROM enrichment.tmdb_detail WHERE tconst=%s", (tconst,))
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst=%s", (tconst,))
            pg_conn.commit()


@requires_pg
class TestWikidataFactsRefresh:
    def test_resolution_state_upgrades_on_resync(self, pg_conn):
        # Reuses an existing seed fixture title rather than inserting a
        # throwaway core.titles row -- core.titles has FK-referencing
        # triggers/invariants (title_snapshot_attempts, title_principals)
        # that make a bare insert+delete of a brand-new tconst unsafe.
        cur = pg_conn.cursor()
        tconst = "tt9000006"
        cur.execute("DELETE FROM enrichment.wikidata_facts WHERE tconst=%s", (tconst,))
        pg_conn.commit()
        try:
            sconn1 = sqlite3.connect(":memory:")
            sconn1.execute("CREATE TABLE title_wikidata_full_attempts (tconst TEXT, status TEXT, completed_at TEXT)")
            sconn1.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
            sconn1.execute("CREATE TABLE title_wikidata_themes (tconst TEXT, theme_qid TEXT, theme_label TEXT, source TEXT)")
            sconn1.execute("CREATE TABLE title_awards (tconst TEXT, award_qid TEXT, award_label TEXT, result TEXT, ceremony_qid TEXT, ceremony_label TEXT, year TEXT)")
            sconn1.execute("INSERT INTO title_wikidata_full_attempts VALUES (?, 'not_applicable', '2026-09-01')", (tconst,))
            reconcile_wikidata(sconn1, cur, [tconst], {})
            pg_conn.commit()
            cur.execute("SELECT resolution_state FROM enrichment.wikidata_facts WHERE tconst=%s", (tconst,))
            assert cur.fetchone() == ("not_applicable",)

            sconn2 = sqlite3.connect(":memory:")
            sconn2.execute("CREATE TABLE title_wikidata_full_attempts (tconst TEXT, status TEXT, completed_at TEXT)")
            sconn2.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
            sconn2.execute("CREATE TABLE title_wikidata_themes (tconst TEXT, theme_qid TEXT, theme_label TEXT, source TEXT)")
            sconn2.execute("CREATE TABLE title_awards (tconst TEXT, award_qid TEXT, award_label TEXT, result TEXT, ceremony_qid TEXT, ceremony_label TEXT, year TEXT)")
            sconn2.execute("INSERT INTO title_wikidata_full_attempts VALUES (?, 'full_success_with_data', '2026-10-01')", (tconst,))
            reconcile_wikidata(sconn2, cur, [tconst], {tconst: "Q12345"})
            pg_conn.commit()
            cur.execute("SELECT wikidata_id, resolution_state FROM enrichment.wikidata_facts WHERE tconst=%s", (tconst,))
            assert cur.fetchone() == ("Q12345", "full_success_with_data")
        finally:
            cur.execute("DELETE FROM enrichment.wikidata_facts WHERE tconst=%s", (tconst,))
            pg_conn.commit()


@requires_pg
class TestDddContentRefresh:
    def test_resolution_state_upgrades_on_resync(self, pg_conn):
        cur = pg_conn.cursor()
        tconst = "tt9000007"
        cur.execute("DELETE FROM enrichment.ddd_content WHERE tconst=%s", (tconst,))
        pg_conn.commit()
        try:
            sconn1 = sqlite3.connect(":memory:")
            sconn1.execute("CREATE TABLE title_ddd_attempts (tconst TEXT, status TEXT, completed_at TEXT)")
            sconn1.execute("CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, category TEXT, result TEXT)")
            sconn1.execute("INSERT INTO title_ddd_attempts VALUES (?, 'no_match', '2026-09-01')", (tconst,))
            reconcile_ddd(sconn1, cur, [tconst])
            pg_conn.commit()
            cur.execute("SELECT resolution_state FROM enrichment.ddd_content WHERE tconst=%s", (tconst,))
            assert cur.fetchone() == ("no_match",)

            sconn2 = sqlite3.connect(":memory:")
            sconn2.execute("CREATE TABLE title_ddd_attempts (tconst TEXT, status TEXT, completed_at TEXT)")
            sconn2.execute("CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, category TEXT, result TEXT)")
            sconn2.execute("INSERT INTO title_ddd_attempts VALUES (?, 'matched', '2026-10-01')", (tconst,))
            reconcile_ddd(sconn2, cur, [tconst])
            pg_conn.commit()
            cur.execute("SELECT resolution_state FROM enrichment.ddd_content WHERE tconst=%s", (tconst,))
            assert cur.fetchone() == ("matched",)
        finally:
            cur.execute("DELETE FROM enrichment.ddd_content WHERE tconst=%s", (tconst,))
            pg_conn.commit()

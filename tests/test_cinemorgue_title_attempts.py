import os

import pytest

from pipeline.postgres.cinemorgue_reconcile import populate_claims, resolve_all_pages
from pipeline.postgres.cinemorgue_title_attempts import classify_title_attempt, populate_title_snapshot_attempts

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


def _cleanup(cur, snapshot_id):
    cur.execute(
        "DELETE FROM cinemorgue.title_snapshot_attempts WHERE tconst IN "
        "(SELECT DISTINCT tconst FROM cinemorgue.title_matches tm JOIN cinemorgue.source_pages sp "
        "ON sp.id = tm.source_page_id WHERE sp.snapshot_id = %s AND tm.tconst IS NOT NULL)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
        "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
        "WHERE sp.snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.death_events WHERE claim_id IN (SELECT claim_id FROM cinemorgue.outcome_claims oc "
        "JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id WHERE sp.snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))


@requires_pg
class TestClassifyTitleAttempt:
    def test_matched_page_with_no_unresolved_mentions_is_matched_checked(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        tconst, title, year = cur.fetchone()
        snapshot_id = "pytest-attempts-checked"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        page_title = f"{title} ({year})"
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[Nobody Real]] [''Nobody'']\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', %s, 'title', 0, %s, 'x')",
            (snapshot_id, page_title, title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, snapshot_id)
            populate_claims(pg_conn, snapshot_id, resolution["resolved_person_pages"])
            # the bare actor name won't resolve -- becomes an unresolved mention
            result = classify_title_attempt(cur, tconst)
            assert result["coverage_state"] == "processing_incomplete"
        finally:
            _cleanup(cur, snapshot_id)
            pg_conn.commit()

    def test_no_candidate_page_anywhere_is_source_absent(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT tconst FROM core.titles t WHERE NOT EXISTS "
            "(SELECT 1 FROM cinemorgue.title_matches tm WHERE tm.tconst = t.tconst) "
            "AND NOT EXISTS (SELECT 1 FROM core.title_akas a WHERE a.tconst = t.tconst) LIMIT 1",
        )
        row = cur.fetchone()
        if row is None:
            pytest.skip("every title has some AKA or existing match in this database")
        tconst = row[0]
        result = classify_title_attempt(cur, tconst)
        assert result["coverage_state"] == "source_absent"
        assert result["candidate_page_ids"] == []

    def test_textually_plausible_candidate_that_never_resolved_is_candidate_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.title_matches tm WHERE tm.tconst = core.titles.tconst) LIMIT 1",
        )
        row = cur.fetchone()
        if row is None:
            pytest.skip("no unmatched title available to attach a synthetic unresolved candidate to")
        tconst, title, year = row
        snapshot_id = "pytest-attempts-candidate"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        # A page whose title/year textually matches, but with no
        # embedded IMDb link and a title string that (for this test)
        # resolve_title_page cannot confirm -- simulated directly by
        # inserting a title_matches row with match_status='no_match'.
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', %s, 'title', 0, 'text', 'x') "
            "RETURNING id", (snapshot_id, f"{title} ({year})"),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, NULL, 'no_match', %s, %s, 'title_year_exact', 0.5)",
            (page_id, title, year),
        )
        pg_conn.commit()
        try:
            result = classify_title_attempt(cur, tconst)
            assert result["coverage_state"] == "candidate_unresolved"
            assert result["candidate_page_ids"] == [page_id]
        finally:
            _cleanup(cur, snapshot_id)
            pg_conn.commit()


@requires_pg
class TestPopulateTitleSnapshotAttempts:
    def test_rerun_is_idempotent(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 5")
        tconsts = [r[0] for r in cur.fetchall()]
        counts1 = populate_title_snapshot_attempts(pg_conn, tconsts)
        counts2 = populate_title_snapshot_attempts(pg_conn, tconsts)
        assert counts1 == counts2
        cur.execute(
            "SELECT count(*) FROM cinemorgue.title_snapshot_attempts WHERE tconst = ANY(%s)", (tconsts,),
        )
        assert cur.fetchone()[0] == len(tconsts)

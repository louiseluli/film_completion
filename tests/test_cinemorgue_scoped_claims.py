import pytest

from pipeline.postgres.cinemorgue_reconcile import populate_title_page_claims_for_titles
from tests.conftest import requires_pg

SNAPSHOT_ID = "pytest-scoped-claims"


@requires_pg
class TestPopulateTitlePageClaimsForTitles:
    @pytest.fixture
    def two_title_pages(self, pg_conn):
        """Two REAL (title, actor) pairs with zero existing Cinemorgue
        data, each given its own title page -- one is the in-scope
        target, the other is a control that must be left untouched."""
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 2",
        )
        rows = cur.fetchall()
        assert len(rows) == 2, "fixture needs at least 2 untouched (actor,title) pairs in the seed data"
        (nconst_a, name_a, tconst_a, title_a, year_a), (nconst_b, name_b, tconst_b, title_b, year_b) = rows

        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (SNAPSHOT_ID,),
        )
        for (name, tconst, title, year) in [(name_a, tconst_a, title_a, year_a), (name_b, tconst_b, title_b, year_b)]:
            wikitext = (
                f"{title} ({year})\n\nDirector: Someone\n\n"
                f"== Male Deaths ==\n* [[{name}]] [''Some Character'']: Shot to death.\n"
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, %s, 'title', 0, %s, 'x') RETURNING id",
                (SNAPSHOT_ID, tconst, f"{title} ({year})", wikitext),
            )
            page_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
                "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', %s, %s, 'title_year_exact', 0.9)",
                (page_id, tconst, title, year),
            )
        pg_conn.commit()
        yield {"a": tconst_a, "b": tconst_b}

        cur.execute(
            "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
            "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
            "WHERE sp.snapshot_id = %s)", (SNAPSHOT_ID,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.death_events WHERE claim_id IN (SELECT claim_id FROM cinemorgue.outcome_claims oc "
            "JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id WHERE sp.snapshot_id = %s)", (SNAPSHOT_ID,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (SNAPSHOT_ID,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.page_categories WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (SNAPSHOT_ID,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (SNAPSHOT_ID,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (SNAPSHOT_ID,),
        )
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (SNAPSHOT_ID,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (SNAPSHOT_ID,))
        pg_conn.commit()

    def test_creates_claims_and_events_for_in_scope_title(self, pg_conn, two_title_pages):
        cur = pg_conn.cursor()
        tconst_a = two_title_pages["a"]
        report = populate_title_page_claims_for_titles(pg_conn, [tconst_a])
        assert report["titles_in_scope"] == 1
        assert report["title_pages_processed"] == 1
        assert report["claims_inserted"] == 1
        assert report["death_events_inserted"] == 1
        cur.execute("SELECT count(*) FROM cinemorgue.death_events WHERE tconst=%s", (tconst_a,))
        assert cur.fetchone()[0] == 1

    def test_out_of_scope_title_is_never_touched(self, pg_conn, two_title_pages):
        cur = pg_conn.cursor()
        tconst_a, tconst_b = two_title_pages["a"], two_title_pages["b"]
        populate_title_page_claims_for_titles(pg_conn, [tconst_a])
        cur.execute("SELECT count(*) FROM cinemorgue.outcome_claims WHERE tconst=%s", (tconst_b,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM cinemorgue.death_events WHERE tconst=%s", (tconst_b,))
        assert cur.fetchone()[0] == 0

    def test_coverage_state_recomputed_for_in_scope_title(self, pg_conn, two_title_pages):
        cur = pg_conn.cursor()
        tconst_a = two_title_pages["a"]
        populate_title_page_claims_for_titles(pg_conn, [tconst_a])
        cur.execute("SELECT coverage_state FROM cinemorgue.title_snapshot_attempts WHERE tconst=%s", (tconst_a,))
        assert cur.fetchone()[0] == "matched_checked"

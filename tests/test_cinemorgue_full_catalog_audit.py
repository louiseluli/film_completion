import gzip
import os

import pytest

from pipeline.postgres.cinemorgue_full_catalog_audit import audit_out_of_cohort_links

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


def _write_title_basics(tmp_path, rows):
    path = tmp_path / "title.basics.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres\n")
        for row in rows:
            f.write("\t".join(row) + "\n")
    return str(path)


@requires_pg
class TestAuditOutOfCohortLinks:
    def _insert_page(self, cur, snapshot_id, cinemorgue_page_id, page_title, embedded_tconst):
        wikitext = f"[http://www.imdb.com/title/{embedded_tconst}/ {page_title}]"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, %s, 'title', 0, %s, 'x') RETURNING id",
            (snapshot_id, cinemorgue_page_id, page_title, wikitext),
        )
        page_id = cur.fetchone()[0]
        # tconst is NULL by construction for an out-of-cohort embedded
        # link (title_matches.tconst FKs to core.titles) -- the real
        # embedded id lives only in raw_wikitext, matching production.
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, NULL, 'needs_review', %s, NULL, "
            "'imdb_link_direct', NULL)", (page_id, page_title),
        )
        return page_id

    def test_classifies_compatible_conflict_and_missing(self, pg_conn, tmp_path):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-full-catalog-audit"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        p1 = self._insert_page(cur, snapshot_id, "p1", "Definitely Compatible Xyz (2005)", "tt8888801")
        p2 = self._insert_page(cur, snapshot_id, "p2", "A Totally Different Movie Xyz (2005)", "tt8888802")
        p3 = self._insert_page(cur, snapshot_id, "p3", "A Missing Movie Xyz (2005)", "tt8888899")
        pg_conn.commit()

        title_basics_path = _write_title_basics(tmp_path, [
            ("tt8888801", "movie", "Definitely Compatible Xyz", "Definitely Compatible Xyz", "0", "2005", "\\N", "90", "Drama"),
            ("tt8888802", "movie", "Some Unrelated Film", "Some Unrelated Film", "0", "1980", "\\N", "90", "Drama"),
        ])
        try:
            counts = audit_out_of_cohort_links(pg_conn, title_basics_path, snapshot_id)
            assert counts["compatible"] >= 1
            assert counts["title_conflict"] >= 1
            assert counts["missing_from_imdb_snapshot"] >= 1

            cur.execute("SELECT audit_status FROM cinemorgue.full_catalog_link_audit WHERE source_page_id=%s", (p1,))
            assert cur.fetchone()[0] == "compatible"
            cur.execute("SELECT audit_status FROM cinemorgue.full_catalog_link_audit WHERE source_page_id=%s", (p2,))
            assert cur.fetchone()[0] == "title_conflict"
            cur.execute("SELECT audit_status FROM cinemorgue.full_catalog_link_audit WHERE source_page_id=%s", (p3,))
            assert cur.fetchone()[0] == "missing_from_imdb_snapshot"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.full_catalog_link_audit WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

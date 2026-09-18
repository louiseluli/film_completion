import os

import pytest

from pipeline.postgres.cinemorgue_resolve import (
    resolve_actor_name,
    resolve_claim_title,
    resolve_person_page,
    resolve_title_page,
)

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
def sample_snapshot(pg_conn):
    cur = pg_conn.cursor()
    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "downloaded_at) VALUES ('pytest-snap', 'x.xml', 'deadbeef', 'https://example.com', now())",
    )
    pg_conn.commit()
    yield "pytest-snap"
    cur.execute("DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id='pytest-snap')")
    cur.execute("DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id='pytest-snap')")
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id='pytest-snap'")
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-snap'")
    pg_conn.commit()


def _insert_page(cur, snapshot_id, title, page_type, wikitext):
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, %s, %s, 0, %s, 'x') RETURNING id",
        (snapshot_id, title, title, page_type, wikitext),
    )
    return cur.fetchone()[0]


@requires_pg
class TestResolvePersonPage:
    def test_matches_when_nconst_exists_in_core(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst FROM core.persons LIMIT 1")
        real_nconst = cur.fetchone()[0]
        page_id = _insert_page(cur, sample_snapshot, "Some Actor", "person",
                                f"[http://www.imdb.com/name/{real_nconst}/ Some Actor]")
        match = resolve_person_page(cur, page_id, f"[http://www.imdb.com/name/{real_nconst}/ Some Actor]")
        assert match["match_status"] == "matched"
        assert match["nconst"] == real_nconst
        assert match["match_method"] == "embedded_imdb_link"
        assert match["confidence"] == 1.0

    def test_needs_review_when_nconst_not_in_core(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        page_id = _insert_page(cur, sample_snapshot, "Unknown Actor", "person",
                                "[http://www.imdb.com/name/nm9999999/ Unknown Actor]")
        match = resolve_person_page(cur, page_id, "[http://www.imdb.com/name/nm9999999/ Unknown Actor]")
        assert match["match_status"] == "needs_review"
        assert match["nconst"] is None

    def test_no_match_when_no_imdb_link_present(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        page_id = _insert_page(cur, sample_snapshot, "No Link Actor", "person", "Just some text, no link.")
        match = resolve_person_page(cur, page_id, "Just some text, no link.")
        assert match["match_status"] == "no_match"
        assert match["nconst"] is None


@requires_pg
class TestResolveTitlePage:
    def test_matches_via_embedded_tconst(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        page_title = f"{title} ({year})"
        wikitext = f"[http://www.imdb.com/title/{real_tconst}/ {title}] ({year})"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", wikitext)
        match = resolve_title_page(cur, page_id, page_title, wikitext)
        assert match["match_status"] == "matched"
        assert match["tconst"] == real_tconst
        assert match["match_method"] == "imdb_link_direct"  # not the weaker title_year_exact
        assert match["confidence"] == 1.0

    def test_matches_via_normalized_title_and_year_fallback(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        page_title = f"{title} ({year})"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", "no imdb link here")
        match = resolve_title_page(cur, page_id, page_title, "no imdb link here")
        assert match["match_status"] == "matched"
        assert match["tconst"] == real_tconst
        assert match["match_method"] == "title_year_exact"
        assert match["confidence"] < 1.0  # less certain than an embedded id

    def test_no_match_for_nonexistent_title(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        page_title = "Definitely Not A Real Title Xyz (1899)"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", "text")
        match = resolve_title_page(cur, page_id, page_title, "text")
        assert match["match_status"] == "no_match"
        assert match["tconst"] is None


@requires_pg
class TestResolveActorName:
    def test_prefers_already_resolved_person_page_over_direct_lookup(self, pg_conn):
        cur = pg_conn.cursor()
        resolved = {"Vincent Price": "nm0001637"}
        result = resolve_actor_name(cur, "Vincent Price", resolved)
        assert result == "nm0001637"

    def test_falls_back_to_exact_core_persons_name_match(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst, primary_name FROM core.persons LIMIT 1")
        real_nconst, real_name = cur.fetchone()
        result = resolve_actor_name(cur, real_name, {})
        assert result == real_nconst

    def test_returns_none_for_unknown_name(self, pg_conn):
        cur = pg_conn.cursor()
        result = resolve_actor_name(cur, "Definitely Not A Real Person Xyz123", {})
        assert result is None

    def test_ambiguous_name_resolves_via_cast_overlap_on_the_specific_title(self, pg_conn):
        # A real, if rare, case: two different people share the exact
        # same primary_name in core.persons (e.g. two actors both
        # named "Robert Russell"). A bare name lookup must stay
        # unresolved (len(rows) > 1), but if exactly ONE of them is
        # actually credited as cast on THIS specific tconst, that's
        # real structural evidence -- not a guess from the name alone.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT primary_name, array_agg(nconst) FROM core.persons GROUP BY primary_name HAVING count(*) > 1",
        )
        candidates = cur.fetchall()
        if not candidates:
            pytest.skip("no name-colliding persons in this database")
        for name, nconsts in candidates:
            cur.execute(
                "SELECT tconst FROM core.title_principals WHERE nconst = ANY(%s) "
                "AND category IN ('actor','actress') GROUP BY tconst HAVING count(DISTINCT nconst) = 1",
                (nconsts,),
            )
            title_row = cur.fetchone()
            if title_row is not None:
                break
        else:
            pytest.skip("no name-colliding pair with a resolvable cast-overlap title")
        tconst = title_row[0]
        cur.execute(
            "SELECT nconst FROM core.title_principals WHERE tconst=%s AND nconst = ANY(%s) LIMIT 1",
            (tconst, nconsts),
        )
        expected_nconst = cur.fetchone()[0]

        assert resolve_actor_name(cur, name, {}) is None   # bare lookup stays ambiguous
        assert resolve_actor_name(cur, name, {}, tconst=tconst) == expected_nconst

    def test_ambiguous_name_with_no_cast_overlap_stays_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT primary_name, array_agg(nconst) FROM core.persons GROUP BY primary_name "
            "HAVING count(*) > 1 LIMIT 1",
        )
        row = cur.fetchone()
        if row is None:
            pytest.skip("no name-colliding persons in this database")
        name, nconsts = row
        cur.execute(
            "SELECT tconst FROM core.titles WHERE NOT EXISTS "
            "(SELECT 1 FROM core.title_principals pr WHERE pr.tconst = core.titles.tconst "
            "AND pr.nconst = ANY(%s)) LIMIT 1",
            (nconsts,),
        )
        tconst = cur.fetchone()[0]
        assert resolve_actor_name(cur, name, {}, tconst=tconst) is None


@requires_pg
class TestResolveClaimTitle:
    def test_resolves_exact_title_year(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        result = resolve_claim_title(cur, title, year)
        assert result == real_tconst

    def test_returns_none_when_not_found(self, pg_conn):
        cur = pg_conn.cursor()
        result = resolve_claim_title(cur, "Definitely Not A Real Title Xyz", 1899)
        assert result is None

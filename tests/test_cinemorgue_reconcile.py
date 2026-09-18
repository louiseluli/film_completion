import os

import pytest

from pipeline.postgres.cinemorgue_reconcile import populate_claims, resolve_all_pages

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
def synthetic_snapshot(pg_conn):
    """A tiny, real (not fabricated) pair of pages: an actor page and a
    title page that reference each other, both resolvable against a
    real title/person already in core.*. Isolated under its own
    snapshot_id so it never touches the real 2026-05-04 data."""
    cur = pg_conn.cursor()
    # picked to have zero existing real Cinemorgue data, so assertions
    # below aren't at the mercy of whichever pair LIMIT 1 happens to
    # return coinciding with the real 2026-05-04 reconciliation.
    cur.execute(
        "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
        "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
        "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
        "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
        "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
    )
    row = cur.fetchone()
    if row is None:  # fall back if every pair somehow already has data
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') LIMIT 1",
        )
        row = cur.fetchone()
    nconst, actor_name, tconst, title, year = row

    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "downloaded_at) VALUES ('pytest-reconcile', 'x.xml', 'deadbeef', 'https://example.com', now())",
    )
    person_wikitext = (
        f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
        f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Some Character'']: Shot to death.\n"
    )
    title_wikitext = (
        f"{title} ({year})\n\nDirector: Someone\n\n"
        f"== Male Deaths ==\n* [[{actor_name}]] [''Some Character'']\n"
        f"[[Category:Pytest Fixture Category]]\n"
    )
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, raw_wikitext, content_sha256) VALUES ('pytest-reconcile', 'p1', %s, 'person', 0, %s, 'x')",
        (actor_name, person_wikitext),
    )
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, raw_wikitext, content_sha256) VALUES ('pytest-reconcile', 't1', %s, 'title', 0, %s, 'x')",
        (f"{title} ({year})", title_wikitext),
    )
    pg_conn.commit()
    yield nconst, tconst

    cur.execute(
        "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
        "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
        "WHERE sp.snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.death_events WHERE claim_id IN (SELECT claim_id FROM cinemorgue.outcome_claims oc "
        "JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id WHERE sp.snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.page_categories WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile'")
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-reconcile'")
    pg_conn.commit()


@requires_pg
class TestResolveAllPages:
    def test_resolves_both_pages_and_returns_person_page_map(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        result = resolve_all_pages(pg_conn, "pytest-reconcile")
        assert result["person_matched"] == 1
        assert result["title_matched"] == 1
        assert list(result["resolved_person_pages"].values()) == [nconst]


@requires_pg
class TestPopulateClaims:
    def test_actor_and_title_claims_merge_into_one_event_with_two_sources(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        result = populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])
        # two claims (actor page + title page, both about the same
        # death), reconciled into ONE event backed by both as sources --
        # not two separate events.
        assert result["claims_inserted"] == 2
        assert result["death_events_inserted"] == 1

        cur = pg_conn.cursor()
        cur.execute(
            "SELECT count(*) FROM cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp "
            "ON sp.id = oc.source_page_id WHERE oc.nconst=%s AND oc.tconst=%s AND sp.snapshot_id='pytest-reconcile'",
            (nconst, tconst),
        )
        assert cur.fetchone()[0] == 2

        cur.execute(
            "SELECT count(*) FROM cinemorgue.death_event_sources des JOIN cinemorgue.death_events de "
            "ON de.event_id = des.event_id WHERE de.nconst=%s AND de.tconst=%s", (nconst, tconst),
        )
        assert cur.fetchone()[0] == 2  # both claims linked as sources to the one event

    def test_resolved_outcome_view_shows_confirmed_death(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])

        cur = pg_conn.cursor()
        cur.execute(
            "SELECT resolved_state FROM cinemorgue.person_title_outcomes WHERE nconst=%s AND tconst=%s",
            (nconst, tconst),
        )
        assert cur.fetchone()[0] == "confirmed_death"

    def test_rerun_is_idempotent_no_duplicate_claims(self, pg_conn, synthetic_snapshot):
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])
        resolution2 = resolve_all_pages(pg_conn, "pytest-reconcile")
        result2 = populate_claims(pg_conn, "pytest-reconcile", resolution2["resolved_person_pages"])
        assert result2["claims_inserted"] == 2  # not 4

    def test_categories_stored_separately_from_imdb_genres(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        cur = pg_conn.cursor()
        cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst = %s", (tconst,))
        genres_before = {r[0] for r in cur.fetchall()}

        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])

        cur.execute(
            "SELECT pc.category FROM cinemorgue.page_categories pc "
            "JOIN cinemorgue.source_pages sp ON sp.id = pc.source_page_id "
            "WHERE sp.snapshot_id = 'pytest-reconcile' AND sp.page_type = 'title'",
        )
        assert cur.fetchall() == [("Pytest Fixture Category",)]

        # the Cinemorgue category must never leak into IMDb's own genres
        cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst = %s", (tconst,))
        genres_after = {r[0] for r in cur.fetchall()}
        assert genres_after == genres_before
        assert "Pytest Fixture Category" not in genres_after


@requires_pg
class TestConflictingClaimsReconciliation:
    def test_dies_and_survives_claims_merge_with_disputed_certainty(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-conflict', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Some Character'']: Shot to death.\n"
        )
        title_wikitext = (
            f"{title} ({year})\n\n== Male Deaths ==\n"
            f"* [[{actor_name}]] [''Some Character'']: Actually survives the film in a director's cut.\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-conflict', 'p1', %s, 'person', 0, %s, 'x')",
            (actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-conflict', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-conflict")
            result = populate_claims(pg_conn, "pytest-conflict", resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 1

            cur.execute(
                "SELECT certainty FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            assert cur.fetchone()[0] == "disputed"

            cur.execute(
                "SELECT resolved_state FROM cinemorgue.person_title_outcomes WHERE nconst=%s AND tconst=%s",
                (nconst, tconst),
            )
            assert cur.fetchone()[0] == "source_conflict"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
                "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
                "WHERE sp.snapshot_id = 'pytest-conflict')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-conflict'")
            pg_conn.commit()


@requires_pg
class TestManuallyConfirmedMappingPreserved:
    def test_confirmed_match_is_not_recomputed_on_rerun(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolve_all_pages(pg_conn, "pytest-reconcile")

        cur = pg_conn.cursor()
        # simulate a human manually correcting/confirming the person match
        cur.execute(
            "UPDATE cinemorgue.person_matches SET review_status='confirmed', nconst=%s "
            "WHERE source_page_id IN (SELECT id FROM cinemorgue.source_pages "
            "WHERE snapshot_id='pytest-reconcile' AND page_type='person')", (nconst,),
        )
        pg_conn.commit()

        result = resolve_all_pages(pg_conn, "pytest-reconcile")
        assert result["person_manually_confirmed"] == 1
        # the confirmed row must still be exactly what was set, not recomputed away
        cur.execute(
            "SELECT nconst, review_status FROM cinemorgue.person_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id='pytest-reconcile' AND page_type='person')",
        )
        assert cur.fetchone() == (nconst, "confirmed")

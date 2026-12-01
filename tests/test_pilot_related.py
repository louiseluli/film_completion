"""The /api/related payload on the test database: documented links with sources, a qualified reading, a title collision that never
appears, the empty message, and no section where the relationship table is missing."""
import pytest

from pilot import related as pr
from tests.conftest import requires_pg

ANCHOR, FOLLOW_UP, COLLISION, LONELY = "tt9000001", "tt9000002", "tt9000003", "tt9000004"


@pytest.fixture
def facts(pg_conn):
    cur = pg_conn.cursor()
    rows = [
        (ANCHOR, "QA", "production_company", "QCO", "Some Studio", None, None),
        (FOLLOW_UP, "QB", "follows", "QA", "Anchor film", "same_series", "a follow-up with the same character"),
        (COLLISION, "QC", "distinct_from", "QA", "Anchor film", None, None),
    ]
    for t, q, kind, tq, tl, dt, dl in rows:
        cur.execute("INSERT INTO enrichment.title_relation_facts (tconst, film_qid, kind, target_qid, target_label, source, source_url, "
                    "display_type, display_label) VALUES (%s,%s,%s,%s,%s,'Test catalog','https://example.org/c',%s,%s)", (t, q, kind, tq, tl, dt, dl))
    pg_conn.commit()
    yield cur
    pg_conn.rollback()
    cur.execute("DELETE FROM enrichment.title_relation_facts WHERE tconst = ANY(%s)", ([ANCHOR, FOLLOW_UP, COLLISION, LONELY],))
    pg_conn.commit()


@requires_pg
class TestRelatedPayload:
    def test_a_documented_follow_up_appears_with_its_source_and_the_collision_does_not(self, facts):
        p = pr.related_payload(facts, ANCHOR, watchability={})
        assert p["available"] and [c["tconst"] for c in p["related"]] == [FOLLOW_UP]
        rel = p["related"][0]["relationships"][0]
        assert rel["type"] == "same_series" and rel["detail"] == "a follow-up with the same character"
        assert rel["sources"][0] == {"name": "Test catalog", "url": "https://example.org/c"}
        assert p["related"][0]["access"]["state"] == "not_checked"
        assert COLLISION not in [c["tconst"] for c in p["related"]]

    def test_a_film_with_no_documented_link_gets_the_empty_message(self, facts):
        p = pr.related_payload(facts, LONELY, watchability={})
        assert p["related"] == [] and p["empty_message"] == "No documented links in this catalog."
        assert p["anchor_has_relationship_data"] is False

    def test_access_comes_from_the_watchability_record_and_is_separate(self, facts):
        w = {FOLLOW_UP: {"access": [{"kind": "commercial_release_reported", "where": "DVD noted"}], "survival": [{"source": "X", "claim": "extant"}]}}
        c = pr.related_payload(facts, ANCHOR, watchability=w)["related"][0]
        assert c["access"]["state"] == "no_link_found" and c["access"]["url"] is None and c["survival"][0]["claim"] == "extant"

    def test_no_section_where_the_relationship_table_is_missing(self, facts, monkeypatch):
        monkeypatch.setattr(pr, "table_available", lambda cur: False)
        assert pr.related_payload(facts, ANCHOR) == {"available": False}

    def test_unknown_title_is_refused(self, facts):
        with pytest.raises(LookupError):
            pr.related_payload(facts, "tt0000000", watchability={})


@requires_pg
class TestSharedFilmmakers:
    def test_a_person_who_directed_or_wrote_both_films_is_reported_with_roles_and_source(self, pg_conn):
        from pipeline.postgres.related_films import shared_filmmakers
        cur = pg_conn.cursor()
        cur.execute("SELECT snapshot_id FROM core.titles WHERE tconst=%s", (ANCHOR,))
        snap = cur.fetchone()[0]
        cur.executemany("INSERT INTO core.persons (nconst, primary_name, snapshot_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                        [("nm9900001", "Shared Director", snap), ("nm9900002", "Only On One", snap)])
        cur.executemany("INSERT INTO core.title_crew_members (tconst, nconst, role) VALUES (%s,%s,%s)",
                        [(ANCHOR, "nm9900001", "director"), (FOLLOW_UP, "nm9900001", "writer"), (ANCHOR, "nm9900002", "director")])
        pg_conn.commit()
        try:
            got = shared_filmmakers(cur, ANCHOR, FOLLOW_UP)
            assert got == [{"nconst": "nm9900001", "name": "Shared Director", "roles": ["director", "writer"], "source": "IMDb credits"}]
            assert shared_filmmakers(cur, ANCHOR, LONELY) == []
        finally:
            pg_conn.rollback()
            cur.execute("DELETE FROM core.title_crew_members WHERE nconst IN ('nm9900001','nm9900002')")
            cur.execute("DELETE FROM core.persons WHERE nconst IN ('nm9900001','nm9900002')")
            pg_conn.commit()

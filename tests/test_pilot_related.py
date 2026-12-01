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

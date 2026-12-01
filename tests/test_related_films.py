"""Related films: relationship types stay distinct, need a documented source, and lists are never treated as series. Pure tests."""
from pipeline.postgres import related_films as rf

SERIES = ["Q24856"]          # film series
BOOK_SERIES = ["Q277759"]    # book series
LIST = ["Q13406463"]         # Wikimedia list article


def f(kind, target, label=None, classes=None, via=None, via_label=None, source="Wikidata", url=None):
    return {"kind": kind, "target_qid": target, "target_label": label or target, "target_classes": classes or [],
            "via_qid": via, "via_label": via_label, "source": source, "source_url": url}


def types(rels):
    return sorted({r["type"] for r in rels})


def test_same_source_work_is_distinct_from_a_shared_world_built_on_different_books():
    patchwork = [f("based_on", "Q615227", "The Patchwork Girl of Oz"),
                 f("source_part_of_series", "Q2167095", "Oz books", BOOK_SERIES, via="Q615227", via_label="The Patchwork Girl of Oz"),
                 f("source_fictional_universe", "Q15912693", "Land of Oz", via="Q615227")]
    wizard = [f("based_on", "Q130295", "The Wonderful Wizard of Oz"),
              f("source_part_of_series", "Q2167095", "Oz books", BOOK_SERIES, via="Q130295", via_label="The Wonderful Wizard of Oz"),
              f("source_fictional_universe", "Q15912693", "Land of Oz", via="Q130295")]
    rels = rf.relationships("QA", patchwork, "QB", wizard)
    assert types(rels) == ["shared_fictional_world"]                       # NOT same_source_work: different books
    assert any("different works" in r["detail"] for r in rels)
    wizard_1939 = [f("based_on", "Q130295", "The Wonderful Wizard of Oz")]
    assert types(rf.relationships("QB", wizard, "QC", wizard_1939)) == ["same_source_work"]


def test_a_list_used_as_a_series_is_not_a_series():
    a = [f("part_of_series", "QBBC", "BBC's 100 Greatest Films of the 21st Century", LIST)]
    b = [f("part_of_series", "QBBC", "BBC's 100 Greatest Films of the 21st Century", LIST)]
    assert rf.relationships("QA", a, "QB", b) == []
    a2 = [f("part_of_series", "QALIEN", "Alien", SERIES)]
    assert types(rf.relationships("QA", a2, "QB", [f("part_of_series", "QALIEN", "Alien", SERIES)])) == ["same_series"]


def test_a_direct_sequel_link_is_reported_once():
    a = [f("followed_by", "QB")]
    b = [f("follows", "QA")]
    rels = rf.relationships("QA", a, "QB", b)
    assert [r["type"] for r in rels] == ["same_series"] and "directly follows" in rels[0]["detail"]


def test_production_company_and_author_are_context_never_a_qualifying_relationship():
    a = [f("production_company", "QOZCO", "The Oz Film Manufacturing Company"), f("source_author", "QBAUM", "L. Frank Baum", via="Q1")]
    b = [f("production_company", "QOZCO", "The Oz Film Manufacturing Company"), f("source_author", "QBAUM", "L. Frank Baum", via="Q2")]
    rels = rf.relationships("QA", a, "QB", b)
    assert types(rels) == ["same_production_company", "same_source_author"]
    assert not any(r["type"] in rf.QUALIFYING for r in rels)


def test_a_catalog_fact_fills_a_wikidata_gap_and_keeps_its_source():
    patchwork = [f("source_fictional_universe", "Q15912693", "Land of Oz", via="Q615227")]
    scarecrow = [f("fictional_universe", "Q15912693", "Land of Oz", source="Silent Era PSFL", url="https://www.silentera.com/x")]
    rels = rf.relationships("QA", patchwork, "QB", scarecrow)
    assert types(rels) == ["shared_fictional_world"]
    assert any("Silent Era PSFL" in s for s in rels[0]["sources"]) and any(s.startswith("Wikidata") for s in rels[0]["sources"])


def test_no_facts_means_no_relationship_claimed():
    assert rf.relationships("QA", [], "QB", [f("based_on", "Q1")]) == []

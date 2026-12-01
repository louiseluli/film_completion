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


def test_a_qualified_reading_replaces_the_label_but_keeps_the_raw_claim_and_its_source():
    nosferatu = [f("based_on", "Q41542", "Dracula")]
    vampires = [{**f("based_on", "Q41542", "Dracula"), "display_type": "uses_same_characters",
                 "display_label": "uses characters created by Bram Stoker", "qualifier_source": "The Hammer Graveyard", "qualifier_url": "https://h"}]
    rels = rf.relationships("QA", nosferatu, "QB", vampires)
    assert [r["type"] for r in rels] == ["uses_same_characters"]
    assert rels[0]["qualified"] and rels[0]["raw_claim"] == "both based on Dracula"
    assert any(s.startswith("The Hammer Graveyard") for s in rels[0]["sources"])


def test_a_catalog_follow_up_keeps_its_own_label():
    tillie_1914 = [f("production_company", "QKEY", "Keystone")]
    wakes_up = [{**f("follows", "QT1914", source="Wikipedia; AFI Catalog", url="https://en.wikipedia.org/wiki/Tillie_Wakes_Up"),
                 "display_type": "same_series", "display_label": "a follow-up: Marie Dressler plays Tillie again"}]
    rels = rf.relationships("QT1914", tillie_1914, "QWAKE", wakes_up)
    assert [r["type"] for r in rels] == ["same_series"] and rels[0]["detail"].startswith("a follow-up")
    assert rels[0]["raw_claim"] is None and rels[0]["qualified"] is False          # a catalog fact IS the claim
    assert rf.relationships("QT1914", tillie_1914, "Q1928", [f("production_company", "QPAR", "Paramount")]) == []   # the title collision


def test_viewing_access_has_four_states_and_only_verified_copies_or_fragments_get_a_link():
    from pilot.related import access_state
    assert access_state(None)["state"] == "not_checked"
    v = access_state({"access": [{"kind": "verified_copy_completeness_unverified", "url": "https://archive.org/x", "notes": "85-min cut"}]})
    assert v["state"] == "verified_copy" and v["url"] and "85-min" in v["note"]
    fr = access_state({"access": [{"kind": "verified_fragment", "url": "https://nfpf/x", "where": "18 min"}]})
    assert fr["state"] == "fragment" and fr["url"]
    for kind in ("none_found", "clips_only", "commercial_release_reported"):
        s = access_state({"access": [{"kind": kind, "url": "https://example/x", "where": "DVD"}]})
        assert s["state"] == "no_link_found" and s["url"] is None


def test_a_verified_link_is_not_called_a_complete_copy_unless_completeness_is_known():
    from pilot.related import access_state
    unknown = access_state({"access": [{"kind": "verified_copy_completeness_unverified", "url": "https://a/x", "completeness": "unknown",
                                        "completeness_note": "55 min of 59 documented"}]})
    assert unknown["label"] == "Viewing link verified · completeness unknown" and unknown["note"] == "55 min of 59 documented"
    cut = access_state({"access": [{"kind": "verified_copy_completeness_unverified", "url": "https://a/y", "completeness": "cut",
                                    "completeness_note": "85-min cut edition"}]})
    assert cut["label"] == "Viewing link verified · cut version" and "85-min" in cut["note"]
    legacy = access_state({"access": [{"kind": "verified_copy_completeness_unverified", "url": "https://a/z"}]})   # no completeness recorded
    assert legacy["label"] == "Viewing link verified · completeness unknown"
    full = access_state({"access": [{"kind": "verified_full_copy", "url": "https://a/w"}]})
    assert full["label"] == "Verified complete copy"
    frag = access_state({"access": [{"kind": "verified_fragment", "url": "https://a/f", "completeness_note": "18-min reel"}]})
    assert frag["state"] == "fragment" and frag["label"] == "Fragment" and frag["note"] == "18-min reel"

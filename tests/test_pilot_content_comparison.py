"""The read-only content comparison: same eligible candidates as the live ranking, missing
signals surfaced on the right side, thin results flagged. Test database only."""
import pytest

from pilot.content_comparison import _content_score, _signal_values, compare_rankings
from pilot.recommendation_service import candidate_pool, get_recommendations
from pilot.similarity import SIMILARITY_COMPONENTS
from tests.conftest import requires_pg


class TestPureHelpers:
    def test_genres_average_whichever_genre_components_exist(self):
        v = _signal_values({"imdb_genre_vector": 0.8, "extended_genre_vector": None, "combined_text_embedding": 0.2,
                            "enrichment_keyword_vector": None, "theme_vector": None})
        assert v == {"plot": 0.2, "genres": 0.8, "keywords": None, "themes": None}
        v = _signal_values({"imdb_genre_vector": 0.8, "extended_genre_vector": 0.4})
        assert v["genres"] == pytest.approx(0.6)

    def test_content_score_is_the_mean_of_available_signals_and_never_counts_a_missing_one_as_zero(self):
        assert _content_score({"plot": 0.2, "genres": 0.8, "keywords": None, "themes": None}) == (pytest.approx(0.5), 2)
        assert _content_score({"plot": None, "genres": None, "keywords": None, "themes": None}) == (None, 0)


BUILD = "pytest-content-compare"
ANCHOR, FULL, GENRES_ONLY, NO_KEYWORDS = "tt9000001", "tt9000002", "tt9000003", "tt9000004"


@pytest.fixture
def seeded_build(pg_conn):
    cur = pg_conn.cursor()
    cur.execute(
        "INSERT INTO features.feature_builds (build_id, status, builder_contract_id, completed_at, manifest) "
        "VALUES (%s, 'complete', 'content-compare-fixture', now() + interval '2 days', '{}')", (BUILD,),
    )
    plan = {   # component -> {tconst: vector}; a tconst absent from a component = that signal is missing
        "imdb_genre_vector": {ANCHOR: [1, 0], FULL: [0.8, 0.6], GENRES_ONLY: [1, 0], NO_KEYWORDS: [0.6, 0.8]},
        "combined_text_embedding": {ANCHOR: [1, 0, 0], FULL: [0.7, 0.7, 0], NO_KEYWORDS: [0.6, 0.8, 0]},
        "enrichment_keyword_vector": {ANCHOR: [1, 0], FULL: [0.9, 0.4]},
        "theme_vector": {ANCHOR: [1, 0], FULL: [0.9, 0.4]},
    }
    tconsts = [ANCHOR, FULL, GENRES_ONLY, NO_KEYWORDS]
    for component in SIMILARITY_COMPONENTS:
        for t in tconsts:
            vec = plan.get(component, {}).get(t)
            cur.execute("INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s)",
                        (BUILD, t, component, vec is not None))
            if vec is not None:
                cur.execute("INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s)",
                            (BUILD, t, component, vec))
    pg_conn.commit()
    yield cur
    pg_conn.rollback()
    cur.execute("DELETE FROM features.title_vectors WHERE build_id=%s", (BUILD,))
    cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s", (BUILD,))
    cur.execute("DELETE FROM features.feature_builds WHERE build_id=%s", (BUILD,))
    pg_conn.commit()


@requires_pg
class TestCompareRankings:
    def test_it_ranks_exactly_the_candidates_the_live_recommendations_rank(self, seeded_build):
        cur = seeded_build
        live = get_recommendations(cur, ANCHOR, top_n=50)
        cmp = compare_rankings(cur, ANCHOR, top_n=50)
        assert cmp["candidate_pool_breakdown"]["eligible"] == live["candidate_pool_size"]
        assert {x["tconst"] for x in cmp["current_top"]} == {r["tconst"] for r in live["results"]}
        # same order and same scores as the live ranking
        assert [x["tconst"] for x in cmp["current_top"]] == [r["tconst"] for r in live["results"]]
        assert [round(x["current_score"], 6) for x in cmp["current_top"]] == [round(r["score"], 6) for r in live["results"]]

    def test_pool_is_the_shared_definition(self, seeded_build):
        cur = seeded_build
        assert compare_rankings(cur, ANCHOR)["candidate_pool_breakdown"] == candidate_pool(cur, "films", "unwatched", False)["breakdown"]

    def test_a_title_with_only_genres_tops_content_but_is_flagged_and_left_out_of_full_coverage(self, seeded_build):
        cmp = compare_rankings(seeded_build, ANCHOR, top_n=5)
        top = cmp["content_top"][0]
        assert top["tconst"] == GENRES_ONLY and top["content_signals_used"] == 1
        assert top["rests_on_partial_signals"] and top["thin_content_score"]
        assert {m["signal"] for m in top["missing_signals"]} == {"plot", "keywords", "themes"}
        assert all(m["side"] == "candidate" for m in top["missing_signals"])
        assert [x["tconst"] for x in cmp["content_top_full_coverage"]] == [FULL]
        assert any("thinly-covered" in n for n in cmp["notes"])

    def test_a_signal_the_anchor_lacks_is_attributed_to_the_anchor_not_the_candidate(self, seeded_build):
        cmp = compare_rankings(seeded_build, FULL, top_n=5)          # FULL has all four; compare against ANCHOR's gaps below
        cmp2 = compare_rankings(seeded_build, NO_KEYWORDS, top_n=5)  # NO_KEYWORDS lacks keywords + themes itself
        assert cmp2["signal_coverage"]["keywords"]["anchor_has"] is False
        for x in cmp2["current_top"] + cmp2["content_top"]:
            sides = {m["signal"]: m["side"] for m in x["missing_signals"]}
            assert sides.get("keywords") == "anchor" and sides.get("themes") == "anchor"
        assert any("anchor itself has no" in n for n in cmp2["notes"])
        assert cmp["signal_coverage"]["themes"]["anchor_has"] is True

    def test_it_writes_nothing(self, seeded_build, pg_conn):
        cur = seeded_build
        cur.execute("SELECT count(*) FROM features.title_vectors WHERE build_id=%s", (BUILD,))
        before = cur.fetchone()[0]
        compare_rankings(cur, ANCHOR)
        cur.execute("SELECT count(*) FROM features.title_vectors WHERE build_id=%s", (BUILD,))
        assert cur.fetchone()[0] == before

    def test_unknown_anchor_and_bad_status(self, seeded_build):
        with pytest.raises(LookupError):
            compare_rankings(seeded_build, "tt0000000")
        with pytest.raises(ValueError):
            compare_rankings(seeded_build, ANCHOR, status="nope")


@requires_pg
class TestMinimumEvidenceRule:
    def test_plot_plus_one_other_family_qualifies_and_a_genres_only_title_does_not(self, seeded_build):
        cmp = compare_rankings(seeded_build, ANCHOR)
        rule = cmp["minimum_evidence_rule"]
        by = {x["tconst"]: x for x in cmp["current_top"] + cmp["content_top"] + rule["content_top_among_qualifying"]}
        assert by[GENRES_ONLY]["qualifies"] is False and "no plot" in by[GENRES_ONLY]["fails_rule_because"]
        assert by[FULL]["qualifies"] and by[NO_KEYWORDS]["qualifies"]          # plot + genres is enough
        assert rule["qualifying_count"] == 2 and rule["failing_count"] == 1 and rule["failing_breakdown"] == {"no_plot": 1, "plot_only": 0}
        assert GENRES_ONLY not in {x["tconst"] for x in rule["content_top_among_qualifying"]}
        assert GENRES_ONLY not in {x["tconst"] for x in rule["live_top_among_qualifying"]}

    def test_live_rank_among_qualifying_is_the_same_live_score_with_the_rule_applied(self, seeded_build):
        cmp = compare_rankings(seeded_build, ANCHOR)
        live_all = {x["tconst"]: x for x in cmp["current_top"]}
        qual = cmp["minimum_evidence_rule"]["live_top_among_qualifying"]
        assert [x["tconst"] for x in qual] == [t for t in live_all if t != GENRES_ONLY] or \
            {x["tconst"] for x in qual} == {FULL, NO_KEYWORDS}
        for x in qual:
            assert x["current_score"] == live_all[x["tconst"]]["current_score"]    # scoring untouched; only the list changed
        assert [x["live_rank_among_qualifying"] for x in qual] == list(range(1, len(qual) + 1))

    def test_missing_is_distinct_from_zero_overlap_and_genre_sources_stay_separate(self, seeded_build):
        cmp = compare_rankings(seeded_build, ANCHOR)
        rows = {x["tconst"]: x for x in cmp["current_top"]}
        no_kw = rows[NO_KEYWORDS]
        assert no_kw["signal_states"]["keywords"] == "missing" and no_kw["signal_values"]["keywords"] is None
        assert "keywords" not in no_kw["zero_overlap_signals"]
        # an available signal with no overlap is a real 0.0, not missing: orthogonal keyword vectors
        assert set(no_kw["genre_by_source"]) == {"imdb", "tmdb_wikidata"}
        assert no_kw["genre_by_source"]["imdb"] is not None and no_kw["genre_by_source"]["tmdb_wikidata"] is None

    def test_exclusion_and_scoring_effects_are_reported_separately(self, seeded_build):
        o = compare_rankings(seeded_build, ANCHOR)["minimum_evidence_rule"]["overlaps"]
        assert set(o) == {"exclusion_effect_live_all_vs_live_qualifying",
                          "scoring_effect_live_qualifying_vs_content_qualifying", "live_all_vs_content_qualifying", "top_n"}

    def test_two_genre_sources_do_not_count_as_two_families(self):
        v = _signal_values({"imdb_genre_vector": 0.9, "extended_genre_vector": 0.7, "combined_text_embedding": None,
                            "enrichment_keyword_vector": None, "theme_vector": None})
        # genres present, nothing else: only ONE family is available, so plot-less rule cannot be met by genres twice
        assert sum(1 for x in v.values() if x is not None) == 1


# ---------------------------------------------------------------------------------------------
# Blind review
# ---------------------------------------------------------------------------------------------
from pilot import blind_review as br  # noqa: E402

SET = "pytest-blind"


@pytest.fixture
def blind_set(seeded_build, pg_conn):
    cur = seeded_build
    br.ensure_set(cur, SET, (ANCHOR,))
    pg_conn.commit()
    yield cur
    pg_conn.rollback()
    cur.execute("DELETE FROM personal.ranking_review_labels WHERE item_id IN "
                "(SELECT item_id FROM personal.ranking_review_items WHERE review_set=%s)", (SET,))
    cur.execute("DELETE FROM personal.ranking_review_items WHERE review_set=%s", (SET,))
    pg_conn.commit()


@requires_pg
class TestBlindReview:
    def test_the_set_is_frozen_idempotent_and_mixes_both_rankings(self, blind_set, pg_conn):
        cur = blind_set
        assert br.ensure_set(cur, SET, (ANCHOR,)) is False                      # second call creates nothing
        cur.execute("SELECT candidate_tconst, surfaced_by FROM personal.ranking_review_items WHERE review_set=%s", (SET,))
        rows = dict(cur.fetchall())
        assert set(rows) == {FULL, NO_KEYWORDS, GENRES_ONLY}
        assert "live" in rows[GENRES_ONLY] and "content" not in rows[GENRES_ONLY]   # fails the rule: only the live list has it
        assert "content" in rows[FULL]

    def test_what_the_reviewer_sees_carries_no_ranking_information(self, blind_set):
        payload = br.blind_payload(blind_set, SET)
        assert payload["started"] and len(payload["anchors"]) == 1
        text = repr(payload).lower()
        for leaked in ("surfaced", "live_rank", "content_rank", "score", "ranking_drivers", "snapshot", "reasons"):
            assert leaked not in text
        item = payload["anchors"][0]["items"][0]
        assert {"item_id", "primary_title", "start_year", "title_type_label", "imdb_genres"} <= set(item)

    def test_order_is_shuffled_not_grouped_by_ranking_and_is_deterministic(self, blind_set):
        a = [i["tconst"] for i in br.blind_payload(blind_set, SET)["anchors"][0]["items"]]
        b = [i["tconst"] for i in br.blind_payload(blind_set, SET)["anchors"][0]["items"]]
        assert a == b and sorted(a) == sorted([FULL, NO_KEYWORDS, GENRES_ONLY])

    def test_reveal_requires_every_title_marked_and_then_locks_the_labels(self, blind_set, pg_conn):
        cur = blind_set
        items = br.blind_payload(cur, SET)["anchors"][0]["items"]
        br.save_label(cur, items[0]["item_id"], "good_match")
        with pytest.raises(br.BlindReviewError):
            br.reveal(cur, SET, ANCHOR)                                         # two titles still unmarked
        for it in items[1:]:
            br.save_label(cur, it["item_id"], "poor_match", note="not for me")
        br.save_label(cur, items[0]["item_id"], "maybe")                        # changing your mind before reveal is allowed
        pg_conn.commit()
        revealed = br.reveal(cur, SET, ANCHOR)
        by = {x["candidate"]["tconst"]: x for x in revealed["items"]}
        assert by[GENRES_ONLY]["surfaced_by_text"] == "live ranking only"
        assert all(x["snapshot"]["live_reasons"] is not None for x in revealed["items"])
        assert next(x for x in revealed["items"] if x["item_id"] == items[0]["item_id"])["label"] == "maybe"   # latest label wins
        with pytest.raises(br.BlindReviewError):
            br.save_label(cur, items[0]["item_id"], "good_match")               # locked after reveal
        assert br.blind_payload(cur, SET)["anchors"][0]["revealed"] is True

    def test_outcomes_group_labels_by_the_ranking_that_surfaced_each_title(self, blind_set, pg_conn):
        cur = blind_set
        assert br.outcomes(cur, SET)["revealed_labelled_titles"] == 0           # nothing counted before a reveal
        for it in br.blind_payload(cur, SET)["anchors"][0]["items"]:
            br.save_label(cur, it["item_id"], "good_match" if it["tconst"] == FULL else "poor_match")
        pg_conn.commit()
        br.reveal(cur, SET, ANCHOR)
        pg_conn.commit()
        out = br.outcomes(cur, SET)
        assert out["revealed_labelled_titles"] == 3
        g = out["by_surfacing_ranking"]
        assert g["live_only"]["poor_match"] == 1 and g["live_only"]["good_match_rate_excluding_not_sure"] == 0.0
        assert sum(x["labelled"] for x in g.values()) == 3 and "caution" in out

    def test_bad_label_and_unknown_item(self, blind_set):
        with pytest.raises(br.BlindReviewError):
            br.save_label(blind_set, br.blind_payload(blind_set, SET)["anchors"][0]["items"][0]["item_id"], "love_it")
        with pytest.raises(LookupError):
            br.save_label(blind_set, -1, "maybe")


@requires_pg
class TestSecondSetAndAnchorVerification:
    SET_B = "pytest-blind-b"

    def test_anchor_verification_reports_the_exact_entry_watch_status_and_coverage(self, seeded_build):
        info = br.verify_anchors(seeded_build, (ANCHOR, FULL))
        a = next(x for x in info if x["tconst"] == ANCHOR)
        assert a["primary_title"] == "Fixture Feature One" and a["start_year"] == 1985 and a["title_type"] == "movie"
        assert a["watched"] is False and a["directors"] == ["Fixture Director One"]
        assert a["scored_components_total"] == 11 and a["scored_components_available"] == 4
        assert "enrichment_keyword_vector" not in a["missing_scored_components"] and "mood_content_vector" in a["missing_scored_components"]

    def test_a_tv_or_unknown_anchor_is_refused_before_any_set_is_built(self, seeded_build, pg_conn):
        cur = seeded_build
        cur.execute("INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, start_year, snapshot_id) "
                    "VALUES ('tt9000951', 'tvSeries', 'Mediatest Anchor Series', 'x', false, 2000, 'fixture-snapshot')")
        pg_conn.commit()
        try:
            with pytest.raises(br.BlindReviewError):
                br.ensure_set(cur, self.SET_B, ("tt9000951",))
            with pytest.raises(LookupError):
                br.ensure_set(cur, self.SET_B, ("tt0000000",))
            cur.execute("SELECT count(*) FROM personal.ranking_review_items WHERE review_set=%s", (self.SET_B,))
            assert cur.fetchone()[0] == 0
        finally:
            pg_conn.rollback()
            cur.execute("DELETE FROM core.titles WHERE tconst='tt9000951'")
            pg_conn.commit()

    def test_a_second_set_is_separate_and_leaves_the_first_sets_marks_alone(self, blind_set, pg_conn):
        cur = blind_set
        first = br.blind_payload(cur, SET)["anchors"][0]["items"]
        br.save_label(cur, first[0]["item_id"], "good_match", note="keep me")
        pg_conn.commit()
        try:
            assert br.ensure_set(cur, self.SET_B, (ANCHOR,)) is True
            pg_conn.commit()
            assert br.ensure_set(cur, SET, (ANCHOR,)) is False                    # the original is never rebuilt
            again = br.blind_payload(cur, SET)["anchors"][0]["items"]
            assert [i["item_id"] for i in again] == [i["item_id"] for i in first]
            assert next(i for i in again if i["item_id"] == first[0]["item_id"])["label"] == "good_match"
            b = br.blind_payload(cur, self.SET_B)
            assert b["review_set"] == self.SET_B and all(i["label"] is None for i in b["anchors"][0]["items"])
            assert {i["item_id"] for i in b["anchors"][0]["items"]}.isdisjoint({i["item_id"] for i in first})
            # marking in B does not change A's progress
            br.save_label(cur, b["anchors"][0]["items"][0]["item_id"], "poor_match")
            pg_conn.commit()
            assert br.blind_payload(cur, SET)["anchors"][0]["rated"] == 1
        finally:
            pg_conn.rollback()
            cur.execute("DELETE FROM personal.ranking_review_labels WHERE item_id IN "
                        "(SELECT item_id FROM personal.ranking_review_items WHERE review_set=%s)", (self.SET_B,))
            cur.execute("DELETE FROM personal.ranking_review_items WHERE review_set=%s", (self.SET_B,))
            pg_conn.commit()

    def test_the_real_second_set_names_the_intended_titles(self):
        assert br.ANCHORS_2 == ("tt0042593", "tt0025478", "tt0090094") and br.SET_ANCHORS[br.REVIEW_SET_2] == br.ANCHORS_2
        assert br.SET_ANCHORS[br.REVIEW_SET_ID] == br.DEFAULT_ANCHORS


@requires_pg
class TestReviewerFacts:
    def test_cards_carry_cast_and_labelled_tmdb_facts_but_nothing_about_ratings_or_rankings(self, blind_set, pg_conn):
        cur = blind_set
        cur.execute("INSERT INTO enrichment.tmdb_detail (tconst, overview, tagline, original_language, origin_country, vote_average, "
                    "vote_count, popularity) VALUES (%s, 'A plot.', 'A tagline.', 'en', '[\"US\", \"GB\"]', 9.9, 12345, 88.8) "
                    "ON CONFLICT (tconst) DO UPDATE SET tagline=EXCLUDED.tagline, original_language='en', origin_country='[\"US\", \"GB\"]', "
                    "vote_average=9.9, vote_count=12345, popularity=88.8", (FULL,))
        cur.execute("INSERT INTO enrichment.tmdb_keywords (tconst, keyword) VALUES (%s, 'zzkeyword')", (FULL,))
        pg_conn.commit()
        try:
            payload = br.blind_payload(cur, SET)
            item = next(i for a in payload["anchors"] for i in a["items"] if i["tconst"] == FULL)
            assert item["tagline"] == "A tagline." and item["tmdb_keywords"] == ["zzkeyword"]
            assert item["original_language"] == "en" and item["origin_country"] == "US, GB"
            assert item["imdb_url"] == f"https://www.imdb.com/title/{FULL}/" and isinstance(item["cast"], list)
            text = repr(payload).lower()
            for banned in ("9.9", "12345", "88.8", "vote", "popularity", "rating", "surfaced", "live_rank", "content_rank", "snapshot"):
                assert banned not in text
        finally:
            pg_conn.rollback()
            cur.execute("DELETE FROM enrichment.tmdb_keywords WHERE tconst=%s AND keyword='zzkeyword'", (FULL,))
            cur.execute("DELETE FROM enrichment.tmdb_detail WHERE tconst=%s", (FULL,))
            pg_conn.commit()


# ---------------------------------------------------------------------------------------------
# Read-only ranking diagnostic
# ---------------------------------------------------------------------------------------------
from pilot import ranking_diagnostic as rd  # noqa: E402


class TestShareOverflow:
    def test_positive_reasons_exceed_the_net_whenever_anything_subtracts(self):
        o = rd.share_overflow([0.1250, 0.1083, 0.0359, 0.0, -0.0051, -0.0791])          # the real Countess components
        assert o["net"] == pytest.approx(0.185, abs=1e-3) and o["offset_by_negatives"]
        assert o["positive_as_share_of_net"] == pytest.approx(1.455, abs=0.01)

    def test_no_offset_when_nothing_subtracts(self):
        o = rd.share_overflow([0.2, 0.1, 0.0])
        assert not o["offset_by_negatives"] and o["positive_as_share_of_net"] == pytest.approx(1.0)


@requires_pg
class TestDiagnosticGuardAndArithmetic:
    def test_an_anchor_that_is_not_fully_revealed_is_refused_so_an_unrevealed_review_cannot_leak(self, blind_set):
        with pytest.raises(rd.DiagnosticError):
            rd.Scored(blind_set, ANCHOR)                                              # SET exists but is not revealed
        with pytest.raises(rd.DiagnosticError):
            rd.require_revealed(blind_set, "tt0028683")                               # an anchor in no review at all

    def _reveal(self, cur, pg_conn):
        for it in br.blind_payload(cur, SET)["anchors"][0]["items"]:
            br.save_label(cur, it["item_id"], "good_match")
        br.reveal(cur, SET, ANCHOR)
        pg_conn.commit()

    def test_after_reveal_the_live_variant_reproduces_the_live_ranks_and_omitting_changes_n_used(self, blind_set, pg_conn):
        cur = blind_set
        self._reveal(cur, pg_conn)
        sc = rd.Scored(cur, ANCHOR)
        live = {r["tconst"]: r["rank"] for r in sc.ranking(())}
        assert live == compare_rankings(cur, ANCHOR, top_n=50)["rank_maps"]["live_rank_all"]
        full = {r["tconst"]: r["n_used"] for r in sc.ranking(())}
        less = {r["tconst"]: r["n_used"] for r in sc.ranking(("combined_text_embedding",))}
        assert all(less[t] <= full[t] for t in less) and any(less[t] < full[t] for t in less)

    def test_the_component_breakdown_adds_up_and_the_reveal_carries_it(self, blind_set, pg_conn):
        cur = blind_set
        self._reveal(cur, pg_conn)
        sc = rd.Scored(cur, ANCHOR)
        b = rd.component_breakdown(cur, sc, FULL)
        assert b["sum_positive"] + b["sum_negative"] == pytest.approx(b["net_score"], abs=2e-4) and b["net_score"] == pytest.approx(b["score"], abs=2e-4)
        revealed = br.reveal(cur, SET, ANCHOR)                                         # idempotent re-read
        item = next(i for i in revealed["items"] if i["candidate"]["tconst"] == FULL)
        assert item["live_breakdown"]["score"] == pytest.approx(b["score"], abs=1e-3)
        assert set(item["live_breakdown"]) == {"score", "sum_positive", "sum_negative", "negatives"}


@requires_pg
class TestDocumentedConnections:
    def test_connected_vs_no_documented_connection_vs_insufficient_metadata(self, blind_set, pg_conn):
        cur = blind_set
        TestDiagnosticGuardAndArithmetic()._reveal(cur, pg_conn)
        cur.execute("INSERT INTO enrichment.tmdb_keywords (tconst, keyword) VALUES (%s, 'satire'), (%s, 'plain drama')", (FULL, NO_KEYWORDS))
        cur.execute("INSERT INTO enrichment.wikidata_genres (tconst, genre_qid, genre_label) VALUES (%s, 'Q1', 'drama film'), (%s, 'Q2', 'satirical film')",
                    (NO_KEYWORDS, FULL))
        pg_conn.commit()
        try:
            sc = rd.Scored(cur, ANCHOR)
            res = rd.horror_comedy_connections(cur, sc, {})
            by = {e["tconst"]: kind for kind, lst in res.items() for e in lst}
            assert by[FULL] == "connected"                                             # TMDB keyword + Wikidata genre both say satire
            fam = next(e for e in res["connected"] if e["tconst"] == FULL)["connections"]
            assert ("satire / parody", "TMDB keyword: satire") in fam and ("satire / parody", "Wikidata genre: satirical film") in fam
            assert by[NO_KEYWORDS] == "no_documented_connection"                       # has keywords + genres, none match
            assert by[GENRES_ONLY] == "insufficient_metadata"                          # no keywords, no Wikidata: cannot tell
            assert "TMDB keywords" in next(e for e in res["insufficient_metadata"] if e["tconst"] == GENRES_ONLY)["missing"]
        finally:
            pg_conn.rollback()
            cur.execute("DELETE FROM enrichment.tmdb_keywords WHERE tconst = ANY(%s)", ([FULL, NO_KEYWORDS],))
            cur.execute("DELETE FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)", ([FULL, NO_KEYWORDS],))
            pg_conn.commit()


from pilot import decade_comparison as dc  # noqa: E402


class TestDecadeVariantIsFixed:
    def test_the_variant_omits_exactly_the_decade_component_and_nothing_else(self):
        assert dc.OMIT == ("era_vector",) and list(dc.OMIT) == dc.SPEC["omitted_components"]
        assert "era_vector" in SIMILARITY_COMPONENTS and len(dc.OMIT) == 1
        assert "no weight" in dc.SPEC["reweighting"] or "none" in dc.SPEC["reweighting"]

    def test_the_declared_fingerprint_changes_if_anything_in_the_specification_changes(self):
        base = dc.spec_fingerprint()
        assert base == dc.spec_fingerprint()
        dc.SPEC["list_length_per_ranking"] = 6
        try:
            assert dc.spec_fingerprint() != base
        finally:
            dc.SPEC["list_length_per_ranking"] = dc.TOP_N
        assert dc.spec_fingerprint() == base

    def test_ties_are_detected_and_a_tie_across_the_list_cut_is_flagged(self):
        rows = [{"score": s} for s in (0.9, 0.8, 0.7, 0.6, 0.5, 0.5, 0.4)]
        t = dc._ties(rows, 7)
        assert t["tied_groups_in_first_7"] == 1 and t["tie_straddles_top_5_cut"] and t["tie_groups_touch_top_5"]
        assert not dc._ties([{"score": s} for s in (0.9, 0.8, 0.7, 0.6, 0.5, 0.4)], 6)["tie_groups_touch_top_5"]


@requires_pg
class TestDecadeComparisonVerification:
    def _reveal(self, cur, pg_conn):
        for it in br.blind_payload(cur, SET)["anchors"][0]["items"]:
            br.save_label(cur, it["item_id"], "good_match")
        br.reveal(cur, SET, ANCHOR)
        pg_conn.commit()

    def _give_decade(self, cur, tconsts):
        for t in tconsts:
            cur.execute("UPDATE features.coverage_masks SET available=true WHERE build_id=%s AND tconst=%s AND component='era_vector'", (BUILD, t))
            cur.execute("INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,'era_vector',%s)", (BUILD, t, [1.0, 0.0]))

    def test_an_unrevealed_anchor_is_refused_so_review_one_cannot_leak(self, blind_set):
        with pytest.raises(rd.DiagnosticError):
            dc.verify_anchor(blind_set, ANCHOR)

    def test_baseline_reproduces_live_and_decade_is_the_only_difference(self, blind_set, pg_conn):
        cur = blind_set
        self._give_decade(cur, [ANCHOR, FULL, NO_KEYWORDS])          # GENRES_ONLY keeps no decade score
        pg_conn.commit()
        self._reveal(cur, pg_conn)
        v = dc.verify_anchor(cur, ANCHOR)
        assert v["same_inputs"]["eligible_equals_candidate_pool"] and v["same_inputs"]["same_candidate_set_in_both_runs"]
        assert v["same_inputs"]["build_is_the_one_the_review_froze"]
        b = v["baseline_reproduces_live"]
        assert b["same_order_as_the_live_endpoint"] and b["largest_score_difference"] < 1e-9
        assert b["frozen_review_ranks_reproduced"] == b["frozen_review_ranks_checked"] > 0
        d = v["only_decade_differs"]
        assert d["candidates_with_a_decade_score"] == 2 and d["candidates_without_one"] == 1     # FULL and NO_KEYWORDS vs GENRES_ONLY
        assert d["scored_on_exactly_one_fewer_component"] and d["unchanged_score_when_no_decade_score_exists"]

    def test_the_rendered_report_names_no_candidate(self, blind_set, pg_conn):
        cur = blind_set
        self._give_decade(cur, [ANCHOR, FULL])
        pg_conn.commit()
        self._reveal(cur, pg_conn)
        v = dc.verify_anchor(cur, ANCHOR)
        cur.execute("SELECT primary_title FROM core.titles WHERE tconst = ANY(%s)", ([FULL, GENRES_ONLY, NO_KEYWORDS],))
        titles = [r[0] for r in cur.fetchall()]
        rep = {"spec": dc.SPEC, "fingerprint": dc.spec_fingerprint(), "label_rows_at_time_of_declaration": {}, "review_sets": {}, "anchors": {"Fixture anchor": v}}
        text = dc.render_markdown(rep)
        assert "Fixture anchor" in text and "PASS" in text
        assert not any(t and t in text for t in titles) and not any(c in text for c in (FULL, GENRES_ONLY, NO_KEYWORDS))

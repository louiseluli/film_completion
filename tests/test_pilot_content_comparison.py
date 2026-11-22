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

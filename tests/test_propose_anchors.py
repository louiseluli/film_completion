from pipeline.postgres.propose_anchors import (
    AnchorCandidate,
    NoveltyState,
    assign_mainstream_tier,
    greedy_fill_tier,
    propose_balanced_anchors,
    select_mandatory_titles,
)


def make(tconst, **kwargs):
    defaults = dict(genres=frozenset(), directors=frozenset(), lead_actors=frozenset(),
                     taste_profiles=frozenset())
    defaults.update(kwargs)
    return AnchorCandidate(tconst=tconst, **defaults)


class TestAssignMainstreamTier:
    def test_bottom_third_is_obscure(self):
        counts = list(range(1, 31))  # 1..30
        assert assign_mainstream_tier(counts, 5) == "obscure"

    def test_top_third_is_mainstream(self):
        counts = list(range(1, 31))
        assert assign_mainstream_tier(counts, 29) == "mainstream"

    def test_middle_third_is_mid(self):
        counts = list(range(1, 31))
        assert assign_mainstream_tier(counts, 15) == "mid"

    def test_empty_population_defaults_to_mid(self):
        assert assign_mainstream_tier([], 100) == "mid"


class TestSelectMandatoryTitles:
    def test_only_rated_titles_selected(self):
        candidates = [make("tt1", personal_rating=10), make("tt2"), make("tt3", personal_rating=1)]
        mandatory = select_mandatory_titles(candidates, cap=10)
        assert {c.tconst for c in mandatory} == {"tt1", "tt3"}

    def test_respects_cap(self):
        candidates = [make(f"tt{i}", personal_rating=5) for i in range(5)]
        mandatory = select_mandatory_titles(candidates, cap=2)
        assert len(mandatory) == 2


class TestNoveltyState:
    def test_score_rewards_new_genres(self):
        state = NoveltyState()
        c = make("tt1", genres=frozenset({"Drama", "Comedy"}))
        assert state.score(c) == 2
        state.update(c)
        assert state.score(c) == 0

    def test_score_rewards_new_language_and_country(self):
        state = NoveltyState()
        c = make("tt1", language="fr", country="FR")
        assert state.score(c) == 4  # 2 for language + 2 for country
        state.update(c)
        c2 = make("tt2", language="fr", country="FR")
        assert state.score(c2) == 0


class TestGreedyFillTier:
    def test_picks_most_novel_first(self):
        state = NoveltyState()
        candidates = [
            make("tt1", genres=frozenset({"Drama"})),
            make("tt2", genres=frozenset({"Drama", "Comedy", "Horror"})),
        ]
        picked = greedy_fill_tier(candidates, state, n=1)
        assert picked[0].tconst == "tt2"

    def test_stops_when_pool_exhausted(self):
        state = NoveltyState()
        candidates = [make("tt1")]
        picked = greedy_fill_tier(candidates, state, n=5)
        assert len(picked) == 1


class TestProposeBalancedAnchors:
    def test_mandatory_rated_titles_always_included(self):
        candidates = [make(f"tt{i}", vote_count=i * 100) for i in range(50)]
        candidates[0].personal_rating = 1
        candidates[1].personal_rating = 10
        result = propose_balanced_anchors(candidates, target=10, mandatory_cap=8)
        selected_ids = {c.tconst for c in result}
        assert "tt0" in selected_ids
        assert "tt1" in selected_ids

    def test_respects_target_count(self):
        candidates = [make(f"tt{i}", vote_count=i * 100, genres=frozenset({f"G{i%5}"})) for i in range(100)]
        result = propose_balanced_anchors(candidates, target=24, mandatory_cap=8)
        assert len(result) == 24

    def test_no_duplicate_selections(self):
        candidates = [make(f"tt{i}", vote_count=i * 100, genres=frozenset({f"G{i%5}"})) for i in range(100)]
        result = propose_balanced_anchors(candidates, target=24, mandatory_cap=8)
        assert len({c.tconst for c in result}) == len(result)

    def test_spans_all_three_tiers_when_available(self):
        candidates = [make(f"tt{i}", vote_count=i, genres=frozenset({f"G{i%7}"})) for i in range(1, 91)]
        result = propose_balanced_anchors(candidates, target=24, mandatory_cap=0)
        tiers_hit = {assign_mainstream_tier([c.vote_count for c in candidates], c.vote_count) for c in result}
        assert tiers_hit == {"mainstream", "mid", "obscure"}

    def test_handles_fewer_candidates_than_target(self):
        candidates = [make(f"tt{i}", vote_count=i) for i in range(5)]
        result = propose_balanced_anchors(candidates, target=24, mandatory_cap=8)
        assert len(result) == 5

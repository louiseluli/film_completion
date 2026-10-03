from pipeline.postgres.build_features import (
    MOOD_UNANSWERED_SENTINEL,
    build_death_content_vector,
    build_metadata_vector,
    build_mood_content_vector,
    build_vocab_index,
    one_hot_vector,
)


class TestBuildVocabIndex:
    def test_assigns_unique_indices(self):
        idx = build_vocab_index(["b", "a", "c"])
        assert set(idx.keys()) == {"a", "b", "c"}
        assert sorted(idx.values()) == [0, 1, 2]

    def test_deterministic_order(self):
        idx1 = build_vocab_index(["z", "a", "m"])
        idx2 = build_vocab_index(["m", "z", "a"])
        assert idx1 == idx2


class TestOneHotVector:
    def test_single_item(self):
        idx = {"Drama": 0, "Comedy": 1, "Horror": 2}
        assert one_hot_vector({"Comedy"}, idx) == [0.0, 1.0, 0.0]

    def test_multiple_items(self):
        idx = {"Drama": 0, "Comedy": 1, "Horror": 2}
        vec = one_hot_vector({"Drama", "Horror"}, idx)
        assert vec == [1.0, 0.0, 1.0]

    def test_empty_set(self):
        idx = {"Drama": 0, "Comedy": 1}
        assert one_hot_vector(set(), idx) == [0.0, 0.0]


class TestBuildMoodContentVector:
    def test_covered_topic_uses_result_score(self):
        idx = {"death": 0, "violence": 1}
        vec = build_mood_content_vector(idx, {"death": "yes", "violence": "no"})
        assert vec == [1.0, 0.0]

    def test_uncovered_topic_is_the_unanswered_sentinel_not_a_neutral_half(self):
        # Corrected behavior: a topic the page never covered must never
        # look like real evidence of "half agreement" -- it's marked
        # with a sentinel a comparison function can detect and exclude,
        # not blended in as a value that could cosine-match another
        # title's equally-uncovered topic.
        idx = {"death": 0, "violence": 1}
        vec = build_mood_content_vector(idx, {"death": "yes"})
        assert vec == [1.0, MOOD_UNANSWERED_SENTINEL]

    def test_unclear_and_unknown_both_map_to_the_unanswered_sentinel(self):
        # Neither is binary yes/no evidence -- both collapse to the same
        # "not usable" sentinel as a topic with no row at all. Only
        # explicit "yes"/"no" answers are preserved as real evidence.
        idx = {"a": 0, "b": 1}
        vec = build_mood_content_vector(idx, {"a": "unclear", "b": "unknown"})
        assert vec == [MOOD_UNANSWERED_SENTINEL, MOOD_UNANSWERED_SENTINEL]

    def test_explicit_no_is_distinguishable_from_unanswered(self):
        idx = {"death": 0, "violence": 1}
        vec = build_mood_content_vector(idx, {"death": "no"})
        assert vec[0] == 0.0
        assert vec[0] != MOOD_UNANSWERED_SENTINEL
        assert vec[1] == MOOD_UNANSWERED_SENTINEL


class TestBuildDeathContentVector:
    def test_empty_rows_all_zero_but_available(self):
        vec = build_death_content_vector([])
        assert vec == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    def test_counts_by_sex_and_source(self):
        rows = [("male", "film"), ("female", "artist"), (None, "film"), ("male", "film")]
        vec = build_death_content_vector(rows)
        assert vec == [4.0, 2.0, 1.0, 1.0, 3.0, 1.0]


class TestBuildMetadataVector:
    def test_encodes_runtime_adult_and_title_type(self):
        idx = {"movie": 0, "tvMovie": 1}
        vec = build_metadata_vector(120, False, "movie", idx)
        assert vec == [120, 0.0, 1.0, 0.0]

    def test_missing_runtime_defaults_to_zero(self):
        idx = {"movie": 0}
        vec = build_metadata_vector(None, True, "movie", idx)
        assert vec == [0.0, 1.0, 1.0]

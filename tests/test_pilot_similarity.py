import pytest

from pilot.similarity import (
    compute_standardization_stats,
    cosine_similarity,
    overall_similarity,
    pairwise_component_score,
    standardize,
)


def test_cosine_identical_vectors_is_one():
    assert cosine_similarity([1.0, 0.0, 1.0], [1.0, 0.0, 1.0]) == pytest.approx(1.0)


def test_cosine_orthogonal_vectors_is_zero():
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0


def test_cosine_zero_magnitude_vector_is_none_not_zero():
    # A title with no genres at all isn't "maximally dissimilar" from
    # one that has genres -- it's undefined, and must never silently
    # score as 0.0 via cosine's own divide-by-zero.
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) is None


def test_pairwise_score_none_when_either_side_unavailable():
    assert pairwise_component_score("quality_vector", None, [1.0]) is None
    assert pairwise_component_score("quality_vector", [1.0], None) is None
    assert pairwise_component_score("quality_vector", None, None) is None


def test_pairwise_score_computes_when_both_available():
    assert pairwise_component_score("imdb_genre_vector", [1.0, 0.0], [1.0, 0.0]) == 1.0


def test_overall_similarity_averages_only_available_components():
    scores = {"a": 1.0, "b": None, "c": 0.5}
    avg, n_used = overall_similarity(scores)
    assert avg == 0.75
    assert n_used == 2


def test_overall_similarity_none_when_nothing_comparable():
    avg, n_used = overall_similarity({"a": None, "b": None})
    assert avg is None
    assert n_used == 0


def test_standardization_centers_and_scales():
    pool = [[10.0, 100.0], [20.0, 200.0], [30.0, 300.0]]
    means, stds = compute_standardization_stats(pool)
    assert means == [20.0, 200.0]
    standardized = standardize([20.0, 200.0], means, stds)
    assert standardized == [0.0, 0.0]


def test_standardization_handles_constant_dimension_without_div_by_zero():
    pool = [[5.0, 1.0], [5.0, 1.0], [5.0, 1.0]]
    means, stds = compute_standardization_stats(pool)
    assert stds == [1.0, 1.0]  # guarded, not 0.0
    standardized = standardize([5.0, 1.0], means, stds)
    assert standardized == [0.0, 0.0]


def test_vote_count_scale_does_not_dominate_after_standardization():
    # The real-world problem this exists for: quality_vector mixes a
    # 0-10 rating with vote counts that can run into the thousands.
    # Without standardization, two titles with near-identical ratings
    # but very different vote counts would score as dissimilar purely
    # from the count's raw magnitude swamping the rating's contribution.
    pool = [
        [7.0, 100.0], [7.1, 50000.0], [3.0, 200.0], [2.9, 80000.0],
    ]
    means, stds = compute_standardization_stats(pool)
    anchor = standardize([7.0, 100.0], means, stds)
    close_rating_far_votes = standardize([7.1, 50000.0], means, stds)
    far_rating_close_votes = standardize([3.0, 200.0], means, stds)
    sim_close_rating = cosine_similarity(anchor, close_rating_far_votes)
    sim_far_rating = cosine_similarity(anchor, far_rating_close_votes)
    assert sim_close_rating > sim_far_rating

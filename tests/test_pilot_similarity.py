import pytest

from pilot.similarity import (
    MOOD_UNANSWERED_SENTINEL,
    compute_standardization_stats,
    cosine_similarity,
    joint_observed_similarity,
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


U = MOOD_UNANSWERED_SENTINEL


class TestJointObservedSimilarityMoodFix:
    """Regression coverage for the confirmed v10/v11 bug: padding every
    DDD topic a title wasn't asked about with a shared neutral filler
    value manufactured agreement between films with zero real overlap,
    and widening the global DDD topic vocabulary (which happens every
    time newly-imported titles are enriched) silently changed existing
    pairs' mood similarity with no new information about either film."""

    def test_sentinel_constant_matches_the_writer_module(self):
        # The sentinel is duplicated (not imported) between the
        # Postgres-side writer and the pilot's read-only comparator by
        # design (see pilot.similarity's module docstring) -- this test
        # is what keeps the two from silently drifting apart.
        from pipeline.postgres.build_features import MOOD_UNANSWERED_SENTINEL as writer_sentinel
        assert writer_sentinel == MOOD_UNANSWERED_SENTINEL

    def test_adding_entirely_unanswered_topics_leaves_existing_pair_score_unchanged(self):
        # The exact bug: two films' real, jointly-answered topics are
        # unchanged, but the global vocabulary grows (e.g. new titles
        # introduce topics neither of these two was ever asked about).
        before = joint_observed_similarity([1.0, 0.0], [1.0, 1.0])
        after = joint_observed_similarity([1.0, 0.0, U, U], [1.0, 1.0, U, U])
        assert before == after

    def test_two_profiles_with_no_usable_shared_answers_are_unavailable(self):
        # Film A was only asked about topic 0; film B was only asked
        # about topic 1. Zero jointly-observed evidence -- must be
        # unavailable, never a fabricated positive similarity from the
        # shared sentinel padding.
        assert joint_observed_similarity([1.0, U], [U, 1.0]) is None

    def test_explicit_negative_answers_are_evidence_not_erased_like_cosine_would(self):
        # Both films explicitly say "no" to the same topic -- real,
        # meaningful agreement. A plain cosine would score this (0,0)
        # pair as contributing nothing (0*0=0 to both the dot product
        # and each magnitude), making two otherwise-identical "both no"
        # profiles look undefined/zero instead of a perfect match.
        assert joint_observed_similarity([0.0], [0.0]) == 1.0

    def test_genuine_disagreement_lowers_similarity(self):
        # One real yes/no agreement, one real disagreement -- must land
        # strictly between a perfect match and a perfect mismatch, not
        # be swallowed by the sentinel-exclusion logic.
        assert joint_observed_similarity([1.0, 0.0], [1.0, 1.0]) == pytest.approx(0.5)
        assert joint_observed_similarity([1.0, 1.0], [1.0, 1.0]) == 1.0
        assert joint_observed_similarity([1.0, 1.0], [0.0, 0.0]) == 0.0

    def test_unanswered_dimension_excluded_even_when_the_other_side_answered(self):
        # Film A answered "no" to topic 0; film B never covered topic 0
        # at all -- this single dimension must be excluded from the
        # comparison entirely (not treated as a disagreement, and not
        # treated as agreement), rather than counted either way.
        assert joint_observed_similarity([0.0, 1.0], [U, 1.0]) == 1.0

    def test_pairwise_component_score_routes_mood_through_joint_observed(self):
        assert pairwise_component_score("mood_content_vector", [1.0, U], [U, 1.0]) is None
        assert pairwise_component_score("mood_content_vector", [1.0, 0.0], [1.0, 1.0]) == pytest.approx(0.5)

    def test_other_components_still_use_plain_cosine_unaffected(self):
        # Scoped correction: only mood_content_vector's comparison
        # changed. No other component's weighting or formula moved.
        assert pairwise_component_score("imdb_genre_vector", [1.0, 0.0], [1.0, 0.0]) == 1.0

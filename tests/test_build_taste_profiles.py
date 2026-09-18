import numpy as np

from pipeline.postgres.build_taste_profiles import (
    assign_overlapping_memberships,
    build_weighted_vector,
    l2_normalize,
    silhouette_band,
    sweep_k_with_stability,
)


class TestSilhouetteBand:
    def test_weak(self):
        assert silhouette_band(0.1) == "weak"
        assert silhouette_band(0.1151) == "weak"

    def test_moderate(self):
        assert silhouette_band(0.3) == "moderate"

    def test_strong(self):
        assert silhouette_band(0.6) == "strong"

    def test_boundary_values(self):
        assert silhouette_band(0.25) == "moderate"
        assert silhouette_band(0.5) == "strong"


class TestL2Normalize:
    def test_unit_norm_after_normalization(self):
        v = l2_normalize([3.0, 4.0])
        assert np.isclose(np.linalg.norm(v), 1.0)
        assert np.allclose(v, [0.6, 0.8])

    def test_zero_vector_stays_zero(self):
        assert l2_normalize([0.0, 0.0, 0.0]) == [0.0, 0.0, 0.0]


class TestBuildWeightedVector:
    def test_dimensionality_does_not_dominate_after_weighting(self):
        # A 3-dim family and a 300-dim family, both one-hot-like, equal
        # weight: after per-family L2 normalization each contributes a
        # unit-norm block, so neither's raw dimension count inflates
        # its share of the total vector's energy.
        small = [1.0, 0.0, 0.0]
        large = [1.0] + [0.0] * 299
        weights = {"small": 1.0, "large": 1.0}
        dims = {"small": 3, "large": 300}
        vec = build_weighted_vector({"small": small, "large": large}, dims, weights)
        small_block = vec[:3]
        large_block = vec[3:]
        assert np.isclose(np.linalg.norm(small_block), 1.0)
        assert np.isclose(np.linalg.norm(large_block), 1.0)

    def test_missing_component_renormalizes_remaining_weight(self):
        # Title only has "a" (weight 1.0) out of {"a": 1.0, "b": 1.0} --
        # its weight budget (originally split 1.0/1.0) should be fully
        # carried by "a" alone (with "b"'s slot zero-filled), not left
        # at half-strength.
        weights = {"a": 1.0, "b": 1.0}
        dims = {"a": 2, "b": 2}
        vec_full = build_weighted_vector({"a": [1.0, 0.0], "b": [1.0, 0.0]}, dims, weights)
        vec_missing_b = build_weighted_vector({"a": [1.0, 0.0]}, dims, weights)
        # both vectors are the SAME fixed length (dims sum) ...
        assert vec_full.shape == vec_missing_b.shape == (4,)
        # ... but "a"'s block in vec_missing_b carries the FULL weight
        # sum (2.0), not just its own original weight (1.0), while "b"'s
        # slot is zero rather than a spurious "confirmed zero" signal.
        assert np.isclose(np.linalg.norm(vec_missing_b[:2]), 2.0)
        assert np.allclose(vec_missing_b[2:], 0.0)
        assert np.isclose(np.linalg.norm(vec_full[:2]) + np.linalg.norm(vec_full[2:]), 2.0)

    def test_no_components_returns_all_zero_fixed_length_vector(self):
        dims = {"a": 3}
        vec = build_weighted_vector({}, dims, {"a": 1.0})
        assert vec.shape == (3,)
        assert np.allclose(vec, 0.0)

    def test_ignores_components_not_in_weights(self):
        dims = {"a": 1}
        vec = build_weighted_vector({"a": [1.0], "unknown_family": [5.0, 5.0]}, dims, {"a": 1.0})
        assert vec.tolist() == [1.0]

    def test_every_title_produces_the_same_shape(self):
        weights = {"a": 1.0, "b": 1.0, "c": 0.5}
        dims = {"a": 2, "b": 3, "c": 1}
        vec_all = build_weighted_vector({"a": [1, 0], "b": [1, 0, 0], "c": [1]}, dims, weights)
        vec_some = build_weighted_vector({"a": [1, 0]}, dims, weights)
        vec_none = build_weighted_vector({}, dims, weights)
        assert vec_all.shape == vec_some.shape == vec_none.shape == (6,)


class TestSweepKWithStability:
    def test_selects_a_k_and_reports_stability(self):
        rng = np.random.RandomState(0)
        cluster_a = rng.normal(loc=[0, 0], scale=0.1, size=(20, 2))
        cluster_b = rng.normal(loc=[5, 5], scale=0.1, size=(20, 2))
        data = np.vstack([cluster_a, cluster_b])
        outcome = sweep_k_with_stability(data, min_k=2, max_k=4, seeds=[1, 2, 3])
        assert outcome.best_k == 2
        assert len(outcome.sweep_results) == 3
        best_result = next(r for r in outcome.sweep_results if r.k == 2)
        assert best_result.mean_silhouette > 0.9
        assert best_result.stability_ari > 0.9
        assert best_result.band == "strong"

    def test_skips_k_at_or_above_sample_count(self):
        data = np.array([[0.0, 0.0], [1.0, 1.0], [2.0, 2.0]])
        outcome = sweep_k_with_stability(data, min_k=2, max_k=8, seeds=[1])
        assert all(r.k < len(data) for r in outcome.sweep_results)


class TestAssignOverlappingMemberships:
    def test_single_clear_nearest_cluster(self):
        distances = np.array([[0.1, 10.0, 20.0]])
        memberships = assign_overlapping_memberships(distances, tolerance=0.15)
        assert len(memberships[0]) == 1
        assert memberships[0][0] == (0, 0.1, True)

    def test_close_clusters_both_included(self):
        distances = np.array([[1.0, 1.05, 10.0]])
        memberships = assign_overlapping_memberships(distances, tolerance=0.15)
        assert len(memberships[0]) == 2
        idxs = {m[0] for m in memberships[0]}
        assert idxs == {0, 1}

    def test_exactly_one_membership_marked_primary(self):
        distances = np.array([[1.0, 1.05, 1.1]])
        memberships = assign_overlapping_memberships(distances, tolerance=0.2)
        primaries = [m for m in memberships[0] if m[2]]
        assert len(primaries) == 1
        assert primaries[0][0] == 0

    def test_multiple_titles_independent(self):
        distances = np.array([[0.1, 5.0], [5.0, 0.1]])
        memberships = assign_overlapping_memberships(distances, tolerance=0.1)
        assert memberships[0][0][0] == 0
        assert memberships[1][0][0] == 1

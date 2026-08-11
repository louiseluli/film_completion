"""Tests for the scorer registry and preset system."""

from __future__ import annotations

import json

import numpy as np
import pytest

from scorers import (
    BaseVectorScorer,
    GenreScorer,
    KeywordScorer,
    MoodScorer,
    NNScorer,
    PersonScorer,
    QualityScorer,
    ScorerRegistry,
    TextScorer,
    Watch2VecScorer,
    _cosine_similarity,
    _jaccard_similarity,
)
from presets import PRESETS, get_preset, list_presets, validate_preset


# ── Helper to build feature dicts ────────────────────────

def _make_feat(dim: int = 200, *, seed: int = 0, col: str = "genre_vector") -> dict:
    """Build a minimal feature dict with one BLOB vector."""
    rng = np.random.RandomState(seed)
    vec = rng.randn(dim).astype(np.float32)
    vec /= np.linalg.norm(vec) + 1e-9
    return {col: vec.tobytes()}


def _identical_pair(dim: int = 200, col: str = "genre_vector") -> tuple[dict, dict]:
    """Two feature dicts with identical vectors."""
    blob = _make_feat(dim, seed=42, col=col)[col]
    return {col: blob}, {col: blob}


def _orthogonal_pair(dim: int = 200, col: str = "genre_vector") -> tuple[dict, dict]:
    """Two feature dicts with orthogonal vectors."""
    a = np.zeros(dim, dtype=np.float32)
    a[0] = 1.0
    b = np.zeros(dim, dtype=np.float32)
    b[1] = 1.0
    return {col: a.tobytes()}, {col: b.tobytes()}


# ── Cosine / Jaccard primitives ──────────────────────────

class TestCosine:
    def test_identical_vectors_give_one(self):
        vec = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        assert _cosine_similarity(vec, vec) == pytest.approx(1.0, abs=1e-6)

    def test_orthogonal_vectors_give_zero(self):
        a = np.array([1.0, 0.0], dtype=np.float32)
        b = np.array([0.0, 1.0], dtype=np.float32)
        assert _cosine_similarity(a, b) == pytest.approx(0.0, abs=1e-6)

    def test_zero_vector_gives_zero(self):
        a = np.array([1.0, 2.0], dtype=np.float32)
        z = np.zeros(2, dtype=np.float32)
        assert _cosine_similarity(a, z) == 0.0


class TestJaccard:
    def test_identical_sets(self):
        s = {"a", "b", "c"}
        assert _jaccard_similarity(s, s) == pytest.approx(1.0)

    def test_disjoint_sets(self):
        assert _jaccard_similarity({"a"}, {"b"}) == pytest.approx(0.0)

    def test_partial_overlap(self):
        assert _jaccard_similarity({"a", "b"}, {"b", "c"}) == pytest.approx(1 / 3)

    def test_empty_sets(self):
        assert _jaccard_similarity(set(), {"a"}) == 0.0
        assert _jaccard_similarity(set(), set()) == 0.0


# ── BaseVectorScorer ─────────────────────────────────────

class TestBaseVectorScorer:
    def test_identical_vectors_score_one(self):
        scorer = GenreScorer()
        a, b = _identical_pair(200, "genre_vector")
        assert scorer.score(a, b) == pytest.approx(1.0, abs=1e-5)

    def test_orthogonal_vectors_score_zero(self):
        scorer = GenreScorer()
        a, b = _orthogonal_pair(200, "genre_vector")
        assert scorer.score(a, b) == pytest.approx(0.0, abs=1e-5)

    def test_none_vector_scores_zero(self):
        scorer = GenreScorer()
        a = _make_feat(200, col="genre_vector")
        b = {"genre_vector": None}
        assert scorer.score(a, b) == 0.0

    def test_both_none_scores_zero(self):
        scorer = GenreScorer()
        assert scorer.score({"genre_vector": None}, {"genre_vector": None}) == 0.0

    def test_batch_score_length_matches(self):
        scorer = KeywordScorer()
        q = _make_feat(500, seed=0, col="keyword_vector")
        candidates = [_make_feat(500, seed=i, col="keyword_vector") for i in range(5)]
        scores = scorer.batch_score(q, candidates)
        assert len(scores) == 5
        assert all(0.0 <= s <= 1.0 for s in scores)


# ── PersonScorer ─────────────────────────────────────────

class TestPersonScorer:
    def test_identical_sets(self):
        scorer = PersonScorer()
        ps = json.dumps(["nm0000001", "nm0000002"])
        assert scorer.score({"person_set": ps}, {"person_set": ps}) == pytest.approx(1.0)

    def test_disjoint_sets(self):
        scorer = PersonScorer()
        a = {"person_set": json.dumps(["nm0000001"])}
        b = {"person_set": json.dumps(["nm0000002"])}
        assert scorer.score(a, b) == pytest.approx(0.0)

    def test_partial_overlap(self):
        scorer = PersonScorer()
        a = {"person_set": json.dumps(["nm0000001", "nm0000002"])}
        b = {"person_set": json.dumps(["nm0000002", "nm0000003"])}
        assert scorer.score(a, b) == pytest.approx(1 / 3)

    def test_none_person_set(self):
        scorer = PersonScorer()
        a = {"person_set": json.dumps(["nm0000001"])}
        b = {"person_set": None}
        assert scorer.score(a, b) == 0.0


# ── ScorerRegistry ───────────────────────────────────────

class TestScorerRegistry:
    def test_all_nine_scorers_registered(self):
        reg = ScorerRegistry()
        assert len(reg.scorer_names) == 9
        expected = {"genre", "keyword", "text", "metadata", "person",
                    "mood", "quality", "nn", "watch2vec"}
        assert set(reg.scorer_names) == expected

    def test_compute_identical_features_high_score(self):
        """If all scorer vectors are identical, weighted score should be ~1.0."""
        reg = ScorerRegistry()
        cols = {
            "genre_vector": 200, "keyword_vector": 500, "text_embedding": 384,
            "metadata_vector": 65, "mood_vector": 204, "quality_vector": 18,
            "nn_embedding": 128, "watch2vec": 64,
        }
        feat = {}
        for col, dim in cols.items():
            vec = np.ones(dim, dtype=np.float32)
            vec /= np.linalg.norm(vec)
            feat[col] = vec.tobytes()
        feat["person_set"] = json.dumps(["nm0000001"])

        weights = get_preset("default")
        score = reg.compute(feat, feat, weights)
        assert score == pytest.approx(1.0, abs=0.01)

    def test_weight_renormalization(self):
        """Weights with missing scorers auto-renormalize."""
        reg = ScorerRegistry()
        a, b = _identical_pair(200, "genre_vector")
        # Only genre has data, weight is 0.5 out of total 1.0 — should renormalize
        weights = {"genre": 0.5, "keyword": 0.5}
        score = reg.compute(a, b, weights)
        # genre identical → 1.0, keyword missing → excluded → renorm gives 1.0
        assert score == pytest.approx(1.0, abs=0.01)

    def test_batch_compute_returns_correct_count(self):
        reg = ScorerRegistry()
        q = _make_feat(200, seed=0, col="genre_vector")
        candidates = []
        for i in range(3):
            c = _make_feat(200, seed=i + 10, col="genre_vector")
            c["tconst"] = f"tt{i:07d}"
            candidates.append(c)
        weights = {"genre": 1.0}
        results = reg.batch_compute(q, candidates, weights)
        assert len(results) == 3
        assert all(isinstance(r, tuple) and len(r) == 2 for r in results)

    def test_batch_compute_empty_candidates(self):
        reg = ScorerRegistry()
        q = _make_feat(200, col="genre_vector")
        results = reg.batch_compute(q, [], {"genre": 1.0})
        assert results == []


class TestScorerRegistryUnavailableComponents:
    """R4-2A: `unavailable_components` distinguishes "this component is
    disabled for the whole build" from "this component happens to score
    0 for this candidate" — see docs/CONTROLLER_HANDOFF.md's finding that
    watch2vec/nn_embedding's defects were invisible precisely because a
    collapsed/defective vector was scored identically to a genuinely
    dissimilar one. Covers test matrix item K."""

    def _mixed_feat(self, *, genre_seed: int, watch2vec_orthogonal_a: bool) -> dict:
        genre_vec = _make_feat(28, seed=genre_seed, col="genre_vector")["genre_vector"]
        wv = np.zeros(64, dtype=np.float32)
        wv[0 if watch2vec_orthogonal_a else 1] = 1.0
        return {"genre_vector": genre_vec, "watch2vec": wv.tobytes()}

    def test_default_none_matches_omitted_argument(self):
        """Passing unavailable_components=None must produce byte-identical
        results to not passing it at all — the R4-2A change must be a
        pure opt-in addition, not a behavior change for any existing call
        site (recommender.py never passes this parameter)."""
        reg = ScorerRegistry()
        a, b = _identical_pair(200, "genre_vector")
        weights = {"genre": 1.0, "keyword": 0.0}
        assert reg.compute(a, b, weights) == reg.compute(a, b, weights, unavailable_components=None)
        assert reg.compute(a, b, weights) == reg.compute(a, b, weights, unavailable_components=set())

    def test_unavailable_component_excluded_from_denominator(self):
        """A component present in `weights` but marked unavailable must
        contribute NEITHER to the numerator NOR the denominator — the
        remaining weight(s) alone determine the score, exactly as if the
        unavailable component were never in `weights` to begin with."""
        reg = ScorerRegistry()
        query = self._mixed_feat(genre_seed=42, watch2vec_orthogonal_a=True)
        # Identical genre vector (perfect genre match), but orthogonal
        # watch2vec (score 0 for that component specifically).
        candidate = dict(query)
        cand_wv = np.zeros(64, dtype=np.float32)
        cand_wv[1] = 1.0  # orthogonal to query's watch2vec (which has a 1.0 at index 0)
        candidate["watch2vec"] = cand_wv.tobytes()

        weights = {"genre": 0.5, "watch2vec": 0.5}

        # Without exclusion: watch2vec scores 0 but both blobs are
        # present, so has_data=True -> its weight still counts in the
        # denominator -> the 0 drags the combined score down from 1.0.
        penalized = reg.compute(query, candidate, weights)
        assert penalized < 0.9

        # With watch2vec marked unavailable: excluded entirely -> only
        # genre (a perfect match) determines the score -> ~1.0.
        excluded = reg.compute(query, candidate, weights, unavailable_components={"watch2vec"})
        assert excluded == pytest.approx(1.0, abs=0.01)
        assert excluded > penalized

    def test_unavailable_component_excluded_even_when_scorer_would_return_nonzero(self):
        """The exclusion happens before the scorer even runs — an
        unavailable component's weight is never added to the
        denominator, regardless of what score it would have produced."""
        reg = ScorerRegistry()
        a, b = _identical_pair(200, "genre_vector")  # would score 1.0 if scored
        weights = {"genre": 1.0}
        # genre is the only weighted component and is marked unavailable
        # -> nothing left to score -> 0.0, not 1.0.
        score = reg.compute(a, b, weights, unavailable_components={"genre"})
        assert score == 0.0

    def test_batch_compute_unavailable_components_matches_compute(self):
        reg = ScorerRegistry()
        query = self._mixed_feat(genre_seed=1, watch2vec_orthogonal_a=True)
        cand_wv = np.zeros(64, dtype=np.float32)
        cand_wv[1] = 1.0
        candidate = dict(query)
        candidate["watch2vec"] = cand_wv.tobytes()
        candidate["tconst"] = "tt0000001"

        weights = {"genre": 0.5, "watch2vec": 0.5}
        single = reg.compute(query, candidate, weights, unavailable_components={"watch2vec"})
        batch = reg.batch_compute(query, [candidate], weights, unavailable_components={"watch2vec"})
        assert batch[0][1] == pytest.approx(single, abs=1e-6)

    def test_batch_compute_default_none_matches_omitted_argument(self):
        reg = ScorerRegistry()
        q = _make_feat(200, seed=0, col="genre_vector")
        c = _make_feat(200, seed=1, col="genre_vector")
        c["tconst"] = "tt0000001"
        weights = {"genre": 1.0}
        assert reg.batch_compute(q, [c], weights) == reg.batch_compute(
            q, [c], weights, unavailable_components=None
        )


class TestLegacyScoringBackwardCompatibility:
    """R4-2A.1 controller closure gate: prove today's legacy/unmanifested
    store's scoring output is byte-for-byte unchanged by R4-2A, using
    hand-computable exact expected values compared directly against the
    real preset weights — not merely "close to 1.0" approximations.
    `unavailable_components` is never passed (mirrors every real
    recommender.py call site) so this exercises exactly the code path
    that runs in production today.
    """

    _DIMS = {
        "genre_vector": 200, "keyword_vector": 500, "text_embedding": 384,
        "metadata_vector": 65, "mood_vector": 204, "quality_vector": 18,
        "nn_embedding": 128, "watch2vec": 64,
    }

    def _all_identical_feat_pair(self) -> tuple[dict, dict]:
        """Query and candidate with every component identical (cosine=1.0
        everywhere, Jaccard=1.0 for person_set)."""
        feat = {}
        for col, dim in self._DIMS.items():
            vec = np.ones(dim, dtype=np.float32)
            vec /= np.linalg.norm(vec)
            feat[col] = vec.tobytes()
        feat["person_set"] = json.dumps(["nm0000001"])
        return dict(feat), dict(feat)

    def _zero_out_one_component(self, candidate: dict, col: str, dim: int) -> None:
        """Make exactly one component orthogonal (cosine=0.0) between
        query and candidate, leaving every other component identical."""
        a = np.zeros(dim, dtype=np.float32)
        a[0] = 1.0
        b = np.zeros(dim, dtype=np.float32)
        b[1] = 1.0
        candidate[col] = b.tobytes()
        return a.tobytes()

    def test_all_identical_default_preset_scores_exactly_one(self):
        reg = ScorerRegistry()
        query, candidate = self._all_identical_feat_pair()
        weights = get_preset("default")
        score = reg.compute(query, candidate, weights)
        assert score == pytest.approx(1.0, abs=1e-6)

    def test_watch2vec_zero_exact_weighted_score(self):
        """default preset: watch2vec weight = 0.10. With every other
        component identical (score 1.0) and only watch2vec orthogonal
        (score 0.0), the exact weighted result is 1.0 - 0.10 = 0.90 —
        hand-computable directly from the real preset weights dict, not
        approximated."""
        reg = ScorerRegistry()
        query, candidate = self._all_identical_feat_pair()
        query["watch2vec"] = self._zero_out_one_component(candidate, "watch2vec", 64)
        weights = get_preset("default")
        assert weights["watch2vec"] == pytest.approx(0.10)

        score = reg.compute(query, candidate, weights)  # no unavailable_components — legacy call shape
        expected = 1.0 - weights["watch2vec"]
        assert score == pytest.approx(expected, abs=1e-6)
        assert score == pytest.approx(0.90, abs=1e-6)

    def test_nn_embedding_zero_exact_weighted_score(self):
        """default preset: nn weight = 0.05 -> expected 0.95, by the same
        hand-computable arithmetic as the watch2vec case above."""
        reg = ScorerRegistry()
        query, candidate = self._all_identical_feat_pair()
        query["nn_embedding"] = self._zero_out_one_component(candidate, "nn_embedding", 128)
        weights = get_preset("default")
        assert weights["nn"] == pytest.approx(0.05)

        score = reg.compute(query, candidate, weights)
        expected = 1.0 - weights["nn"]
        assert score == pytest.approx(expected, abs=1e-6)
        assert score == pytest.approx(0.95, abs=1e-6)

    def test_disabled_differs_from_available_but_zero(self):
        """The central distinction R4-2A introduces: an AVAILABLE
        component with a genuinely dissimilar (zero-similarity) vector
        still counts against the score (0.90, proven above) — but the
        SAME data marked unavailable_components={"watch2vec"} excludes it
        entirely, renormalizing to the remaining components alone (which
        are all identical -> 1.0). These must be different numbers."""
        reg = ScorerRegistry()
        query, candidate = self._all_identical_feat_pair()
        query["watch2vec"] = self._zero_out_one_component(candidate, "watch2vec", 64)
        weights = get_preset("default")

        available_but_zero = reg.compute(query, candidate, weights)
        disabled = reg.compute(query, candidate, weights, unavailable_components={"watch2vec"})

        assert available_but_zero == pytest.approx(0.90, abs=1e-6)
        assert disabled == pytest.approx(1.0, abs=1e-6)
        assert disabled != pytest.approx(available_but_zero, abs=1e-6)

    def test_vibe_match_preset_watch2vec_weight_exact(self):
        """Cross-check against a second preset (vibe_match: watch2vec=0.15,
        not 0.10) to prove the arithmetic tracks whatever weight the
        active preset actually assigns, not a hardcoded expectation."""
        reg = ScorerRegistry()
        query, candidate = self._all_identical_feat_pair()
        query["watch2vec"] = self._zero_out_one_component(candidate, "watch2vec", 64)
        weights = get_preset("vibe_match")
        assert weights["watch2vec"] == pytest.approx(0.15)

        score = reg.compute(query, candidate, weights)
        assert score == pytest.approx(1.0 - 0.15, abs=1e-6)

    def test_recommender_module_never_passes_unavailable_components(self):
        """Static confirmation that the new opt-in parameter is dormant
        in production: no call site in recommender.py — the only module
        that calls ScorerRegistry.compute/batch_compute in the running
        product — passes it. This must stay true until a manifested
        build explicitly supplies availability state (a separate,
        explicitly authorized future batch)."""
        import pathlib
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        recommender_source = (repo_root / "recommender.py").read_text()
        assert "unavailable_components" not in recommender_source


# ── Presets ──────────────────────────────────────────────

class TestPresets:
    def test_all_presets_exist(self):
        expected = {"default", "vibe_match", "hidden_gem",
                    "award_circuit", "same_director", "genre_deep_dive"}
        assert set(PRESETS.keys()) == expected

    def test_preset_weights_sum_to_one(self):
        for name, preset in PRESETS.items():
            weights = preset["weights"]
            total = sum(weights.values())
            assert total == pytest.approx(1.0, abs=0.02), (
                f"Preset '{name}' weights sum to {total}"
            )

    def test_get_preset_returns_nine_keys(self):
        weights = get_preset("default")
        assert len(weights) == 9

    def test_get_preset_unknown_falls_back(self):
        weights = get_preset("nonexistent_preset")
        default = get_preset("default")
        assert weights == default

    def test_validate_preset_clips_negatives(self):
        """Negative weights are dropped; remaining are renormalized."""
        weights = {"genre": -0.5, "keyword": 0.8}
        result = validate_preset(weights)
        # genre negative → dropped; keyword retained and renormalized
        assert "genre" not in result
        assert sum(result.values()) == pytest.approx(1.0, abs=0.01)

    def test_validate_preset_renormalizes(self):
        weights = {"genre": 0.5, "keyword": 0.5}
        result = validate_preset(weights)
        total = sum(result.values())
        assert total == pytest.approx(1.0, abs=0.01)

    def test_list_presets_returns_all(self):
        presets = list_presets()
        assert len(presets) == 6
        assert "default" in presets
        assert "description" in presets["default"]

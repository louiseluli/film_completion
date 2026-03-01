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

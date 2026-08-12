"""Scorer registry for the recommendation engine.

9 scorers: genre, keyword, text, metadata, person, mood, quality, nn, watch2vec.
Each scorer computes a similarity score ∈ [0, 1] between a query and candidate.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import numpy as np

log = logging.getLogger(__name__)


def _from_blob(blob: bytes | None) -> np.ndarray | None:
    """Deserialize BLOB to float32 array."""
    if blob is None:
        return None
    return np.frombuffer(blob, dtype=np.float32).copy()


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Compute cosine similarity between two vectors."""
    dot = float(np.dot(a, b))
    norm_a = float(np.linalg.norm(a))
    norm_b = float(np.linalg.norm(b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _jaccard_similarity(set_a: set, set_b: set) -> float:
    """Compute Jaccard similarity between two sets."""
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    return intersection / union if union > 0 else 0.0


# ── Scorer base classes ──────────────────────────────────

@dataclass
class ScorerResult:
    """Result from a single scorer."""
    name: str
    score: float  # [0, 1]
    weight: float


class BaseVectorScorer:
    """Base scorer using cosine similarity on BLOB vector columns."""

    def __init__(self, name: str, col: str):
        self.name = name
        self.col = col  # column name in title_features

    def score(self, query_feat: dict, candidate_feat: dict) -> float:
        """Compute similarity between query and candidate feature dicts."""
        q_blob = query_feat.get(self.col)
        c_blob = candidate_feat.get(self.col)
        q_vec = _from_blob(q_blob)
        c_vec = _from_blob(c_blob)
        if q_vec is None or c_vec is None:
            return 0.0
        if len(q_vec) != len(c_vec):
            return 0.0
        return max(0.0, _cosine_similarity(q_vec, c_vec))

    def batch_score(
        self, query_feat: dict, candidates: list[dict]
    ) -> list[float]:
        """Score multiple candidates against a query."""
        q_blob = query_feat.get(self.col)
        q_vec = _from_blob(q_blob)
        if q_vec is None:
            return [0.0] * len(candidates)

        scores = []
        for c in candidates:
            c_blob = c.get(self.col)
            c_vec = _from_blob(c_blob)
            if c_vec is None or len(c_vec) != len(q_vec):
                scores.append(0.0)
            else:
                scores.append(max(0.0, _cosine_similarity(q_vec, c_vec)))
        return scores


class PersonScorer:
    """Scorer using Jaccard similarity on person sets."""

    name = "person"

    @staticmethod
    def _to_set(ps) -> set:
        """Convert person_set (str, list, set, or None) to a set."""
        if ps is None:
            return set()
        if isinstance(ps, set):
            return ps
        if isinstance(ps, str):
            return set(json.loads(ps))
        if isinstance(ps, (list, tuple)):
            return set(ps)
        return set()

    def score(self, query_feat: dict, candidate_feat: dict) -> float:
        q_set = self._to_set(query_feat.get("person_set"))
        c_set = self._to_set(candidate_feat.get("person_set"))
        return _jaccard_similarity(q_set, c_set)

    def batch_score(
        self, query_feat: dict, candidates: list[dict]
    ) -> list[float]:
        q_set = self._to_set(query_feat.get("person_set"))
        scores = []
        for c in candidates:
            c_set = self._to_set(c.get("person_set"))
            scores.append(_jaccard_similarity(q_set, c_set))
        return scores


# ── Concrete scorers ─────────────────────────────────────

class GenreScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("genre", "genre_vector")


class KeywordScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("keyword", "keyword_vector")


class TextScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("text", "text_embedding")


class MetadataScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("metadata", "metadata_vector")


class MoodScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("mood", "mood_vector")


class QualityScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("quality", "quality_vector")


class NNScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("nn", "nn_embedding")


class Watch2VecScorer(BaseVectorScorer):
    def __init__(self):
        super().__init__("watch2vec", "watch2vec")


# ── Registry ─────────────────────────────────────────────

class ScorerRegistry:
    """Registry of all scorers. Computes weighted combination scores."""

    def __init__(self):
        self._scorers: dict[str, BaseVectorScorer | PersonScorer] = {}
        # Register all scorers
        for scorer_cls in [
            GenreScorer, KeywordScorer, TextScorer, MetadataScorer,
            MoodScorer, QualityScorer, NNScorer, Watch2VecScorer,
        ]:
            s = scorer_cls()
            self._scorers[s.name] = s
        ps = PersonScorer()
        self._scorers[ps.name] = ps

    @property
    def scorer_names(self) -> list[str]:
        return list(self._scorers.keys())

    def compute(
        self,
        query_feat: dict,
        candidate_feat: dict,
        weights: dict[str, float],
        unavailable_components: set[str] | None = None,
    ) -> float:
        """Compute weighted similarity score ∈ [0, 1].

        Weights auto-renormalize for missing per-row data (scorer returns
        0 when a vector is None for a given query/candidate pair).

        `unavailable_components` (R4-2A, default None — no behavior
        change for any current call site) is a different, coarser
        exclusion: component NAMES a manifest has marked
        DISABLED/UNAVAILABLE for the whole build, not just absent for one
        row. These are skipped before the scorer ever runs, so their
        weight is never added to `total_weight` at all — an unavailable
        component's absence is excluded from the denominator, not
        silently scored as 0 similarity and held against the candidate.
        This is the fix for the R4-1 finding that a defective/collapsed
        component (e.g. nn_embedding for 90% of the legacy store) was
        indistinguishable from "a real vector that happens to be
        dissimilar" — see docs/CONTROLLER_HANDOFF.md.
        """
        total_score = 0.0
        total_weight = 0.0
        unavailable = unavailable_components or set()

        for name, weight in weights.items():
            if weight <= 0 or name not in self._scorers or name in unavailable:
                continue
            scorer = self._scorers[name]
            s = scorer.score(query_feat, candidate_feat)
            if s > 0:
                total_score += s * weight
                total_weight += weight
            else:
                # Check if both query and candidate have data for this scorer
                # If neither has data, exclude from normalization
                has_data = True
                if isinstance(scorer, BaseVectorScorer):
                    q_blob = query_feat.get(scorer.col)
                    c_blob = candidate_feat.get(scorer.col)
                    if q_blob is None or c_blob is None:
                        has_data = False
                if has_data:
                    # Scorer returned 0 but data exists — count weight
                    total_weight += weight

        if total_weight == 0:
            return 0.0
        return total_score / total_weight

    def compute_breakdown(
        self,
        query_feat: dict,
        candidate_feat: dict,
        weights: dict[str, float],
        unavailable_components: set[str] | None = None,
    ) -> list[dict]:
        """Same computation as `compute()`, but returns a per-component
        breakdown instead of only the combined score — for deterministic
        "why this result" explanation UIs (R4-2C.2A). Mirrors `compute()`'s
        exact branching (same `has_data` check, same weight accumulation)
        so `sum(e["contribution"] for e in result)` equals what
        `compute()` would return for the same inputs. Never called by the
        production scoring path — `compute()`/`batch_compute()` are
        unchanged by this addition."""
        unavailable = unavailable_components or set()
        entries: list[dict] = []
        total_weight = 0.0

        for name, weight in weights.items():
            if weight <= 0 or name not in self._scorers:
                continue
            if name in unavailable:
                entries.append({
                    "name": name, "available": False,
                    "reason": "unavailable_for_build",
                    "similarity": None, "weight": weight, "countedInScore": False,
                })
                continue
            scorer = self._scorers[name]
            s = scorer.score(query_feat, candidate_feat)
            counted = False
            if s > 0:
                total_weight += weight
                counted = True
            else:
                has_data = True
                if isinstance(scorer, BaseVectorScorer):
                    q_blob = query_feat.get(scorer.col)
                    c_blob = candidate_feat.get(scorer.col)
                    if q_blob is None or c_blob is None:
                        has_data = False
                if has_data:
                    total_weight += weight
                    counted = True
            entries.append({
                "name": name, "available": True, "similarity": round(s, 4),
                "weight": weight, "countedInScore": counted,
            })

        for e in entries:
            if e["available"] and e["countedInScore"] and total_weight > 0:
                e["effectiveWeight"] = round(e["weight"] / total_weight, 4)
                e["contribution"] = round((e["similarity"] * e["weight"]) / total_weight, 4)
            else:
                e["effectiveWeight"] = 0.0
                e["contribution"] = 0.0
        return entries

    def batch_compute(
        self,
        query_feat: dict,
        candidates: list[dict],
        weights: dict[str, float],
        unavailable_components: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Score all candidates against query. Returns [(tconst, score)].

        `unavailable_components`: see `compute()`'s docstring — default
        None preserves current behavior exactly for every existing call
        site (recommender.py does not pass this today).
        """
        n = len(candidates)
        if n == 0:
            return []

        unavailable = unavailable_components or set()

        # Gather per-scorer batch scores
        scorer_scores: dict[str, list[float]] = {}
        active_weights: dict[str, float] = {}

        for name, weight in weights.items():
            if weight <= 0 or name not in self._scorers or name in unavailable:
                continue
            scorer = self._scorers[name]
            scorer_scores[name] = scorer.batch_score(query_feat, candidates)
            active_weights[name] = weight

        if not active_weights:
            return [(c.get("tconst", ""), 0.0) for c in candidates]

        # Weighted combination with per-candidate renormalization
        results = []
        for i in range(n):
            total_score = 0.0
            total_weight = 0.0
            for name, weight in active_weights.items():
                s = scorer_scores[name][i]
                if s > 0:
                    total_score += s * weight
                    total_weight += weight
                else:
                    # Check if data exists
                    scorer = self._scorers[name]
                    has_data = True
                    if isinstance(scorer, BaseVectorScorer):
                        c_blob = candidates[i].get(scorer.col)
                        q_blob = query_feat.get(scorer.col)
                        if c_blob is None or q_blob is None:
                            has_data = False
                    if has_data:
                        total_weight += weight

            final_score = total_score / total_weight if total_weight > 0 else 0.0
            tconst = candidates[i].get("tconst", "")
            results.append((tconst, final_score))

        return results


# Singleton registry
registry = ScorerRegistry()

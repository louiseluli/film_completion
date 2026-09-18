"""Redesigned taste-profile builder, replacing the original scratchpad
K-Means-only prototype. Three concrete problems in the original build
are fixed here:

1. Components of very different dimensionality (23-dim imdb_genre_vector
   vs 865-dim theme_vector) were concatenated and L2-normalized ONCE,
   globally. A global normalization equalizes total magnitude but not
   per-block contribution to variance -- a sparse 865-dim block still
   dominates the resulting distance geometry simply by having far more
   dimensions than a 23-dim block. Fixed by normalizing each family's
   sub-vector to unit L2 norm INDEPENDENTLY, then applying an explicit
   scalar weight per family (`FAMILY_WEIGHTS`) -- dimensionality no
   longer determines influence, the weight does.

2. Missing/masked components were zero-filled and silently averaged in
   like a real, confirmed-zero signal. Fixed with per-title weight
   renormalization (`build_weighted_vector`): a title's applied weights
   are renormalized to sum to the same total over only the components
   IT actually has, so absence of an optional component redistributes
   that title's weight budget rather than injecting a spurious "zero"
   value alongside titles that share the same component.

3. K was chosen from a single KMeans fit per K with one fixed seed and
   no stability check, and every title got exactly one hard cluster
   label. Fixed with a multi-seed sweep (`sweep_k_with_stability`,
   mean/std silhouette across seeds + pairwise Adjusted Rand Index as
   an explicit stability score) and soft/overlapping membership
   (`assign_overlapping_memberships`) -- a title within a tolerance of
   more than one centroid belongs to all of them, with the nearest
   marked `is_primary`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations

import numpy as np
from sklearn.cluster import KMeans
from sklearn.metrics import adjusted_rand_score, silhouette_score

# Rationale for each weight: dense, well-covered, semantically rich
# signals get more say; sparse or partially-covered families get less,
# independent of their raw dimensionality (that's what per-family L2
# normalization below already neutralizes).
FAMILY_WEIGHTS = {
    "imdb_genre_vector": 1.0,        # core signal, always available
    "extended_genre_vector": 1.0,    # core signal, broad coverage
    "theme_vector": 0.75,            # valuable but only ~32% coverage
    "tmdb_text_embedding": 1.5,      # richest single signal, dense, well-covered
    "mood_content_vector": 0.5,      # useful auxiliary signal
    "language_vector": 0.5,
    "era_vector": 0.5,
}


def silhouette_band(score: float) -> str:
    """Informal, commonly-used silhouette interpretation bands -- named
    explicitly so a weak score is reported as weak, not left to look
    however a bare float happens to read."""
    if score < 0.25:
        return "weak"
    if score < 0.5:
        return "moderate"
    return "strong"


def l2_normalize(vec: list[float]) -> list[float]:
    arr = np.asarray(vec, dtype=np.float64)
    norm = np.linalg.norm(arr)
    if norm == 0:
        return arr.tolist()
    return (arr / norm).tolist()


def build_weighted_vector(
    components: dict[str, list[float]], dims: dict[str, int], weights: dict[str, float] = FAMILY_WEIGHTS,
) -> np.ndarray:
    """Concatenates per-family L2-normalized, weighted sub-vectors for
    ONE title into a FIXED-length vector -- every title gets the same
    dimensionality (zero-filled for components it lacks), which
    clustering requires (rows in one matrix must all be the same
    shape). `dims` gives each component's full width (from the build
    overall, not just this title) so the zero-fill is the right size.

    Weights are renormalized to sum to the same total as the full
    `weights` dict would over ALL families, so a title missing an
    optional family isn't penalized relative to one that has it --
    its remaining, PRESENT families carry proportionally more weight,
    while the missing family's block is zeros (contributing nothing to
    distance) rather than a spuriously "confirmed zero" signal at full
    weight."""
    available = [f for f in weights if f in components]
    full_weight_sum = sum(weights.values())
    available_weight_sum = sum(weights[f] for f in available)
    scale = full_weight_sum / available_weight_sum if available_weight_sum else 0.0
    parts = []
    for f in weights:
        if f in components:
            normalized = l2_normalize(components[f])
            parts.append(np.asarray(normalized) * (weights[f] * scale))
        else:
            parts.append(np.zeros(dims[f]))
    return np.concatenate(parts)


@dataclass
class KSweepResult:
    k: int
    mean_silhouette: float
    std_silhouette: float
    stability_ari: float
    band: str


@dataclass
class ClusteringOutcome:
    best_k: int
    sweep_results: list[KSweepResult]
    labels: np.ndarray          # primary (nearest-centroid) label per title, from the best seed
    centroids: np.ndarray
    distances: np.ndarray       # (n_titles, k) distance to every centroid


def sweep_k_with_stability(
    data: np.ndarray, min_k: int, max_k: int, seeds: list[int],
) -> ClusteringOutcome:
    """For each K, fits KMeans once per seed, reports mean/std
    silhouette across seeds, and a stability score (mean pairwise
    Adjusted Rand Index between every pair of seeds' label assignments
    -- 1.0 = seeds agree perfectly, ~0 = agreement no better than
    chance). Selects the K with the highest mean silhouette; ties
    broken by higher stability."""
    sweep_results = []
    per_k_models = {}
    for k in range(min_k, max_k + 1):
        if k >= len(data):
            break
        scores, label_sets, models = [], [], []
        for seed in seeds:
            km = KMeans(n_clusters=k, random_state=seed, n_init=10)
            labels = km.fit_predict(data)
            scores.append(silhouette_score(data, labels))
            label_sets.append(labels)
            models.append(km)
        aris = [adjusted_rand_score(a, b) for a, b in combinations(label_sets, 2)]
        stability = float(np.mean(aris)) if aris else 1.0
        mean_s, std_s = float(np.mean(scores)), float(np.std(scores))
        sweep_results.append(KSweepResult(k, mean_s, std_s, stability, silhouette_band(mean_s)))
        per_k_models[k] = models[int(np.argmax(scores))]  # best-seed model for this K

    best = max(sweep_results, key=lambda r: (r.mean_silhouette, r.stability_ari))
    best_model = per_k_models[best.k]
    return ClusteringOutcome(
        best_k=best.k, sweep_results=sweep_results, labels=best_model.labels_,
        centroids=best_model.cluster_centers_, distances=best_model.transform(data),
    )


def assign_overlapping_memberships(
    distances: np.ndarray, tolerance: float = 0.15,
) -> list[list[tuple[int, float, bool]]]:
    """For each title (row in `distances`), returns every cluster
    within `tolerance` (fractional) of its nearest centroid distance --
    e.g. tolerance=0.15 keeps any cluster whose distance is within 15%
    of the closest one. Always includes at least the nearest cluster,
    marked is_primary=True; any additional qualifying clusters are
    marked is_primary=False. This is what makes profiles overlapping
    instead of one exclusive label per title."""
    memberships = []
    for row in distances:
        nearest = row.min()
        threshold = nearest * (1 + tolerance)
        qualifying = [(int(i), float(d), False) for i, d in enumerate(row) if d <= threshold]
        qualifying.sort(key=lambda x: x[1])
        if qualifying:
            i, d, _ = qualifying[0]
            qualifying[0] = (i, d, True)
        memberships.append(qualifying)
    return memberships

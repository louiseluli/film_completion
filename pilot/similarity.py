"""Read-only watched-cohort similarity engine for the recommendation
pilot. Deliberately separate from recommender.py -- never imported by
it, never touches SQLite, never activates anything production reads.
Operates only against features.title_vectors/coverage_masks for the
latest complete build in film_completion_v2.

Core contract, enforced throughout:
  - A component missing (coverage_masks.available = False) for EITHER
    the anchor or the candidate is excluded from that pair's score --
    never substituted with a zero vector. Missing data must never look
    like an observed absence.
  - death_content_vector is never part of the similarity score at all.
    This pilot measures content/taste similarity among already-watched
    films; a documented death count is not a preference signal, and
    must never be read as one.
  - Raw-scale numeric components (quality_vector: vote counts and
    popularity can run into the thousands; metadata_vector: runtime
    minutes) are z-score standardized across the candidate pool before
    any cosine/distance computation, so a large raw magnitude can't
    dominate an otherwise bounded [0,1] comparison.
"""
from __future__ import annotations

import math

SIMILARITY_COMPONENTS = (
    "imdb_genre_vector", "extended_genre_vector", "theme_vector",
    "combined_text_embedding", "enrichment_keyword_vector",
    "language_vector", "country_vector", "era_vector",
    "mood_content_vector", "quality_vector", "metadata_vector",
)

# Z-score these components before comparing -- unbounded raw
# magnitudes (vote counts, popularity, runtime minutes) that would
# otherwise swamp every bounded [0,1] one-hot/embedding component.
STANDARDIZE_COMPONENTS = ("quality_vector", "metadata_vector")

COMPONENT_LABELS = {
    "imdb_genre_vector": "IMDb genres",
    "extended_genre_vector": "TMDB/Wikidata genres",
    "theme_vector": "Wikidata themes",
    "combined_text_embedding": "plot/overview text",
    "enrichment_keyword_vector": "TMDB keywords",
    "language_vector": "original language",
    "country_vector": "origin country",
    "era_vector": "decade",
    "mood_content_vector": "DoesTheDogDie content topics",
    "quality_vector": "ratings/popularity",
    "metadata_vector": "runtime/title type",
}


def cosine_similarity(a: list[float], b: list[float]) -> float | None:
    """Plain cosine similarity. None if either vector has zero
    magnitude (e.g. a title with no genres recorded under any of the
    vocabulary's categories) -- a zero-magnitude vector isn't
    "maximally dissimilar", it's undefined, and must not silently
    score as 0.0 (which cosine's formula would otherwise do via a
    divide-by-zero guard)."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return None
    return dot / (na * nb)


def compute_standardization_stats(vectors: list[list[float]]) -> tuple[list[float], list[float]]:
    """Per-dimension (mean, std) across every available vector for one
    component in the candidate pool. A zero std (every title has the
    exact same value, e.g. an all-zero is_adult dimension) maps to
    std=1.0 so that dimension just centers to 0 rather than dividing by
    zero -- it contributes nothing to similarity either way, which is
    correct for a constant dimension."""
    n_dims = len(vectors[0])
    means = [sum(v[i] for v in vectors) / len(vectors) for i in range(n_dims)]
    stds = []
    for i in range(n_dims):
        variance = sum((v[i] - means[i]) ** 2 for v in vectors) / len(vectors)
        std = math.sqrt(variance)
        stds.append(std if std > 1e-9 else 1.0)
    return means, stds


def standardize(vec: list[float], means: list[float], stds: list[float]) -> list[float]:
    return [(v - m) / s for v, m, s in zip(vec, means, stds, strict=True)]


# Must exactly match pipeline.postgres.build_features.MOOD_UNANSWERED_SENTINEL
# -- the value that writer uses to mark a DDD topic with no usable
# yes/no answer for one title (never covered, or an explicit
# "unknown"/"unclear" DDD response). Duplicated here (not imported)
# because pilot/ is deliberately decoupled from pipeline/postgres/'s
# SQLite-facing build code and only ever reads the already-persisted
# Postgres vectors; test_pilot_similarity.py pins both modules'
# constants equal so the two can never silently drift apart.
MOOD_UNANSWERED_SENTINEL = -1.0


def joint_observed_similarity(a: list[float], b: list[float], sentinel: float = MOOD_UNANSWERED_SENTINEL) -> float | None:
    """Agreement rate over dimensions where BOTH vectors have a real
    (non-sentinel) value -- the fix for a confirmed bug (live in the
    v10/v11 comparison): padding every unanswered topic with the SAME
    neutral filler value and taking a plain cosine manufactures
    agreement from shared ignorance, not shared evidence. Two films
    that were each asked about entirely different, disjoint DDD topics
    must never show high mood similarity just because they share a
    filler value at every uncovered dimension.

    Deliberately an agreement rate (fraction of jointly-answered topics
    where both titles gave the SAME answer), not a plain cosine:
    mood_content_vector's values are the binary pair {0.0, 1.0} ("no"/
    "yes"), and cosine similarity is structurally biased toward matches
    on 1.0 -- two films that both say "no" to a topic (0.0, 0.0)
    contribute 0*0=0 to cosine's numerator AND to each vector's
    magnitude, the same as if neither had an opinion at all, silently
    erasing exactly the explicit-negative agreement this correction is
    required to preserve as real evidence. An agreement rate treats a
    shared "no" and a shared "yes" identically as a real match, and a
    yes/no mismatch identically as a real disagreement, regardless of
    which value either answer happens to be.

    Returns None -- unavailable, not a fabricated 0.0 or any other
    number -- when the two titles share zero jointly-answered topics.
    This is the "no usable shared evidence" case the correction
    requires: distinct from genuine disagreement (which DOES produce a
    real, low-but-defined similarity over whatever topics both titles
    answered, even if their answers differ)."""
    joint = [(x, y) for x, y in zip(a, b, strict=True) if x != sentinel and y != sentinel]
    if not joint:
        return None
    agreements = sum(1 for x, y in joint if x == y)
    return agreements / len(joint)


def pairwise_component_score(
    component: str, anchor_vec: list[float] | None, candidate_vec: list[float] | None,
) -> float | None:
    """None whenever the component isn't available for BOTH titles --
    the caller must never treat None as 0.0 (that would make "we don't
    know" look like "definitely dissimilar"). mood_content_vector gets
    its own joint-observed comparison (see joint_observed_similarity)
    instead of plain cosine, since its stored vector mixes real yes/no
    evidence with an explicit "unanswered" sentinel that must never be
    treated as a comparable value."""
    if anchor_vec is None or candidate_vec is None:
        return None
    if component == "mood_content_vector":
        return joint_observed_similarity(anchor_vec, candidate_vec)
    return cosine_similarity(anchor_vec, candidate_vec)


def overall_similarity(component_scores: dict[str, float | None]) -> tuple[float | None, int]:
    """Equal-weighted average across only the components actually
    available for both titles. Returns (score, n_components_used);
    score is None if literally nothing was comparable (should be rare
    -- genre/metadata are available for nearly every watched title)."""
    usable = [s for s in component_scores.values() if s is not None]
    if not usable:
        return None, 0
    return sum(usable) / len(usable), len(usable)


class SimilarityEngine:
    """Loads one build's vectors/masks for an explicit tconst pool
    once, then answers repeated recommend() calls against it without
    re-querying Postgres per call."""

    def __init__(self, cur, build_id: str, tconsts: list[str]):
        self.build_id = build_id
        self.tconsts = list(tconsts)
        self._vectors: dict[str, dict[str, list[float]]] = {t: {} for t in self.tconsts}
        self._available: dict[str, dict[str, bool]] = {t: {} for t in self.tconsts}

        cur.execute(
            "SELECT tconst, component, vector FROM features.title_vectors "
            "WHERE build_id = %s AND tconst = ANY(%s) AND component = ANY(%s)",
            (build_id, self.tconsts, list(SIMILARITY_COMPONENTS)),
        )
        for t, component, vector in cur.fetchall():
            self._vectors[t][component] = list(vector)

        cur.execute(
            "SELECT tconst, component, available FROM features.coverage_masks "
            "WHERE build_id = %s AND tconst = ANY(%s) AND component = ANY(%s)",
            (build_id, self.tconsts, list(SIMILARITY_COMPONENTS)),
        )
        for t, component, available in cur.fetchall():
            self._available[t][component] = available

        self._stats: dict[str, tuple[list[float], list[float]]] = {}
        for component in STANDARDIZE_COMPONENTS:
            pool = [self._vectors[t][component] for t in self.tconsts if self._vectors[t].get(component)]
            if pool:
                self._stats[component] = compute_standardization_stats(pool)

    def _vec_for(self, tconst: str, component: str) -> list[float] | None:
        if not self._available.get(tconst, {}).get(component):
            return None
        vec = self._vectors.get(tconst, {}).get(component)
        if vec is None:
            return None
        if component in STANDARDIZE_COMPONENTS and component in self._stats:
            means, stds = self._stats[component]
            return standardize(vec, means, stds)
        return vec

    def recommend(self, anchor_tconst: str, top_n: int = 10) -> list[dict]:
        """Ranks every OTHER title in the pool against anchor_tconst.
        Each result carries the overall score, how many components it
        was based on, and the per-component breakdown (including
        components that were unavailable for this specific pair, shown
        as unavailable rather than omitted, so coverage gaps stay
        visible in the UI's details panel)."""
        results = []
        for candidate in self.tconsts:
            if candidate == anchor_tconst:
                continue
            component_scores = {}
            for component in SIMILARITY_COMPONENTS:
                a = self._vec_for(anchor_tconst, component)
                c = self._vec_for(candidate, component)
                component_scores[component] = pairwise_component_score(component, a, c)
            score, n_used = overall_similarity(component_scores)
            if score is None:
                continue
            results.append({
                "tconst": candidate, "score": score, "n_components_used": n_used,
                "component_scores": component_scores,
            })
        results.sort(key=lambda r: r["score"], reverse=True)
        return results[:top_n]

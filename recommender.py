"""
recommender.py – Similarity engine with MMR diversity re-ranking
              and personalised recommendation sections.

This module provides two main public functions:

    get_similar(conn, tconst, n=12)
        → list of similar titles for a given title (for title detail page)

    get_personalised_recommendations(conn, n=30)
        → dict with themed recommendation sections (for discover page)

Architecture:
    - Feature vectors are loaded from `title_features` table (pre-built
      by pipeline/build_features.py).
    - Two-tier loading: query features + SQL-prefiltered unwatched candidates.
    - Weighted cosine similarity across 5 feature components.
    - MMR (Maximal Marginal Relevance) for diversity re-ranking.
    - Popularity de-biasing to avoid recommending only blockbusters.
    - Recommends only UNWATCHED titles (from the full 3M+ feature pool).
"""
from __future__ import annotations

import json
import logging
import math
import random
import re
import sqlite3
import time

import numpy as np

from config import (
    RECOMMENDER_MMR_GENRE_BONUS,
    RECOMMENDER_MMR_LAMBDA,
    RECOMMENDER_MMR_LANGUAGE_BONUS,
    RECOMMENDER_POPULARITY_ALPHA,
    RECOMMENDER_WEIGHTS,
    TMDB_IMAGE_BASE,
)
from presets import get_preset, validate_preset
from scorers import ScorerRegistry

log = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────

COMPONENT_NAMES = ["genre", "keyword", "text", "metadata", "person",
                   "mood", "quality", "nn", "watch2vec"]
BLOB_COLS = ["genre_vector", "keyword_vector", "text_embedding", "metadata_vector",
             "mood_vector", "quality_vector", "nn_embedding", "watch2vec"]

_scorer_registry = ScorerRegistry()


# ── Feature Loading ─────────────────────────────────────

# Movie types we recommend (no TV episodes, shorts, etc.) — the historical
# default, still used by explicit title-detail similarity so opening a
# series/miniseries someone actually watches keeps working.
_MOVIE_TYPES = ("movie", "tvMovie", "tvMiniSeries", "tvSeries")

# R4-2C.3A.3A: Home's feature-based sections (Because You Watched, Same
# Vibe) are film-specific — a tvSeries/tvMiniSeries sharing a broad IMDb
# genre with a watched film is not a film recommendation. This
# intentionally removes series/miniseries from normal Home output;
# broader explicit title-detail similarity (_MOVIE_TYPES) is unaffected.
# Separately, once candidate output was scoped to films, restricting
# eligible ANCHORS to films too was measured to cost zero additional
# film candidates (R4-2C.3A.2B/.2C) — that anchor restriction, not the
# candidate-scope decision itself, is the "zero loss" finding.
_FILM_TYPES = ("movie", "tvMovie")


_SAFE_TABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _load_features_for(
    conn: sqlite3.Connection,
    tconsts: list[str] | set[str],
    feature_table: str = "title_features",
) -> dict[str, dict]:
    """Load feature vectors for a specific set of tconsts.

    `feature_table` (R4-2C.2A, default "title_features" — every existing
    call site is unaffected): the table to read from. Callers must only
    ever pass an already-validated name (e.g. a `FeatureStoreTarget`'s
    `.table_name` — never raw request text); the regex check here is
    defense-in-depth, not the primary safety gate.

    Returns: {tconst: {genre_vector: np.array, keyword_vector: ..., ...}}
    """
    if not tconsts:
        return {}
    if not _SAFE_TABLE_NAME_RE.match(feature_table):
        raise ValueError(f"unsafe feature_table name: {feature_table!r}")

    target_list = list(tconsts)
    features: dict[str, dict] = {}
    batch_size = 500
    for i in range(0, len(target_list), batch_size):
        batch = target_list[i:i + batch_size]
        placeholders = ",".join("?" * len(batch))
        rows = conn.execute(f"""
            SELECT tconst, genre_vector, keyword_vector, text_embedding,
                   metadata_vector, person_set,
                   mood_vector, quality_vector, nn_embedding, watch2vec
            FROM {feature_table}
            WHERE tconst IN ({placeholders})
        """, batch).fetchall()

        for r in rows:
            feature = {}
            for col in BLOB_COLS:
                blob = r[col]
                if blob is not None:
                    feature[col] = np.frombuffer(blob, dtype=np.float32).copy()
                else:
                    feature[col] = None
            ps = r["person_set"]
            feature["person_set"] = json.loads(ps) if ps else []
            features[r["tconst"]] = feature

    log.debug("Loaded features for %d / %d requested tconsts", len(features), len(target_list))
    return features


def _find_unwatched_candidates(
    conn: sqlite3.Connection,
    query_tconst: str,
    limit: int = 5000,
    feature_table: str = "title_features",
    candidate_types: tuple[str, ...] = _MOVIE_TYPES,
) -> list[str]:
    """Find unwatched candidate movies pre-filtered by genre overlap + quality.

    Uses SQL to narrow the 3M+ feature pool down to a manageable set
    of candidates (~1-5K) that share genres with the query title and
    have decent ratings. Only candidates with existing features are returned.

    `feature_table` (R4-2C.2A, default "title_features" — every existing
    call site is unaffected): see `_load_features_for`'s docstring —
    same safety contract (validated name only, regex is defense-in-depth).

    `candidate_types` (R4-2C.3A.3A, default `_MOVIE_TYPES` — every
    pre-existing call site, including explicit title-detail similarity via
    `get_similar`, is byte-for-byte unaffected): the scope this specific
    caller wants. Home's film-only sections pass `_FILM_TYPES` explicitly;
    nothing here silently narrows behavior for a caller that doesn't ask.
    """
    if not _SAFE_TABLE_NAME_RE.match(feature_table):
        raise ValueError(f"unsafe feature_table name: {feature_table!r}")
    if not candidate_types or any(not _SAFE_TABLE_NAME_RE.match(t) for t in candidate_types):
        raise ValueError(f"unsafe candidate_types: {candidate_types!r}")
    type_placeholders = ",".join("?" * len(candidate_types))
    title_exists = conn.execute(
        "SELECT 1 FROM titles WHERE tconst = ?", (query_tconst,)
    ).fetchone()
    if not title_exists:
        # Fallback: top-rated unwatched movies with features
        rows = conn.execute(f"""
            SELECT t.tconst
            FROM titles t
            JOIN ratings r ON r.tconst = t.tconst
            JOIN {feature_table} tf ON tf.tconst = t.tconst
            WHERE t.isWatched = 0
              AND t.tconst != ?
              AND t.titleType IN ({type_placeholders})
              AND r.averageRating >= 6.0
              AND r.numVotes >= 1000
            ORDER BY r.averageRating DESC, t.tconst ASC
            LIMIT ?
        """, (query_tconst, *candidate_types, limit)).fetchall()
        return [r[0] for r in rows]

    # Effective genre facets (IMDb + TMDB + mapped Wikidata), not raw
    # titles.genres (IMDb-only canonical storage as of Part 2 Repair
    # R3-2B) — otherwise a TMDB-enriched query title would be matched
    # against a narrower genre set than what the product actually shows
    # for it.
    query_genres = [
        r[0] for r in conn.execute(
            "SELECT genre FROM title_genres WHERE tconst = ?", (query_tconst,)
        ).fetchall()
    ]
    if not query_genres:
        return []

    # Genre-overlap filter via title_genres (effective facets), not a
    # titles.genres LIKE scan — re-benchmarked for R3-2B (production,
    # read-only) against this exact query shape (with the title_features
    # JOIN and numVotes>=500 driving set): EXISTS measured comparable-to-
    # faster than LIKE here (unlike a similar-looking but structurally
    # different query in _find_diverse_recommendations below, which
    # showed a real ~10-15% regression under the same test and was
    # deliberately left on LIKE — see the comment there).
    genre_clauses = " OR ".join(
        ["EXISTS (SELECT 1 FROM title_genres tg WHERE tg.tconst = t.tconst AND tg.genre = ?)"
         for _ in query_genres]
    )
    genre_params = list(query_genres)

    # ORDER BY RANDOM() forces SQLite to materialize and sort the *entire*
    # genre+rating-filtered pool (which can be 100K+ rows for a common
    # genre like Drama) before taking the top `limit` — this was the
    # dominant cost of the whole home-page recommendations endpoint,
    # confirmed live: 13s end-to-end, ~0.7s per call to this function (hit
    # twice per request) purely from the random sort. Fetching an
    # already-ranked slice via the existing numVotes index and shuffling
    # only that slice in Python measured 0.04-0.06s for the same row
    # count — a 12-17x speedup — while still giving day-to-day variety via
    # a 2x oversample before the Python-side sample.
    fetch_n = limit * 2
    rows = conn.execute(f"""
        SELECT t.tconst
        FROM titles t
        JOIN ratings r ON r.tconst = t.tconst
        JOIN {feature_table} tf ON tf.tconst = t.tconst
        WHERE t.isWatched = 0
          AND t.tconst != ?
          AND t.titleType IN ({type_placeholders})
          AND ({genre_clauses})
          AND r.averageRating >= 5.0
          AND r.numVotes >= 500
        ORDER BY r.numVotes DESC, t.tconst ASC
        LIMIT ?
    """, [query_tconst, *candidate_types] + genre_params + [fetch_n]).fetchall()

    pool = [r[0] for r in rows]
    candidates = random.sample(pool, limit) if len(pool) > limit else pool
    log.debug("Found %d unwatched candidates for %s (genres: %s)",
              len(candidates), query_tconst, ", ".join(query_genres))
    return candidates


def _load_watched_features(conn: sqlite3.Connection) -> dict[str, dict]:
    """Load features for watched titles only (for taste profile).

    Every consumer of the returned dict (the recommendation section
    builders below) only ever looks up tconsts drawn from the watched
    set — loading the ~658K-row `title_enrichment` table on top of the
    ~2.3K watched titles was pure dead weight (measured ~54-58s vs
    ~0.6s), so it's deliberately not unioned in here.
    """
    watched_set = {r[0] for r in conn.execute(
        "SELECT tconst FROM titles WHERE isWatched = 1"
    ).fetchall()}
    return _load_features_for(conn, watched_set)


def _load_watched_set(conn: sqlite3.Connection) -> set[str]:
    """Get all tconsts the user has watched."""
    rows = conn.execute("SELECT tconst FROM titles WHERE isWatched = 1").fetchall()
    return {r[0] for r in rows}


def _filter_to_film_types(conn: sqlite3.Connection, tconsts: list[str]) -> set[str]:
    """R4-2C.3A.3A: restrict an anchor candidate pool to `_FILM_TYPES`
    (movie/tvMovie) — used only by Home's film-scoped sections (Because
    You Watched, Same Vibe) so a watched short/video/tvEpisode/tvSeries/
    tvMiniSeries can't anchor a film recommendation. Does not touch the
    general watched set other sections rely on."""
    if not tconsts:
        return set()
    placeholders = ",".join("?" * len(tconsts))
    type_placeholders = ",".join("?" * len(_FILM_TYPES))
    rows = conn.execute(
        f"SELECT tconst FROM titles WHERE tconst IN ({placeholders}) AND titleType IN ({type_placeholders})",
        list(tconsts) + list(_FILM_TYPES),
    ).fetchall()
    return {r[0] for r in rows}


def _load_title_info(conn: sqlite3.Connection, tconsts: list[str]) -> dict[str, dict]:
    """Load basic title info for a list of tconsts."""
    if not tconsts:
        return {}
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(f"""
        SELECT t.tconst, t.primaryTitle, t.originalTitle, t.startYear,
               t.titleType, t.genres, t.runtimeMinutes,
               r.averageRating, r.numVotes, t.isWatched,
               te.poster_path, te.overview, te.composite_rating,
               te.original_language, te.tmdb_vote_average
        FROM titles t
        LEFT JOIN ratings r ON r.tconst = t.tconst
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        WHERE t.tconst IN ({placeholders})
    """, tconsts).fetchall()

    result = {}
    for r in rows:
        result[r["tconst"]] = {
            "tconst": r["tconst"],
            "primaryTitle": r["primaryTitle"],
            "originalTitle": r["originalTitle"],
            "startYear": r["startYear"],
            "titleType": r["titleType"],
            "genres": r["genres"].split(",") if r["genres"] else [],
            "runtimeMinutes": r["runtimeMinutes"],
            "averageRating": r["averageRating"],
            "numVotes": r["numVotes"],
            "isWatched": bool(r["isWatched"]),
            "posterUrl": f"{TMDB_IMAGE_BASE}w342{r['poster_path']}" if r["poster_path"] else None,
            "overview": r["overview"] or "",
            "compositeRating": r["composite_rating"],
            "tmdbVoteAverage": r["tmdb_vote_average"],
            "originalLanguage": r["original_language"],
        }
    return result


# ── Similarity Computation ──────────────────────────────

def _weighted_cosine_similarity(
    query_features: dict,
    candidate_features: dict,
    weights: dict[str, float] | None = None,
) -> float:
    """Compute weighted cosine similarity across feature components.

    Handles missing features gracefully: if a component is None in
    either query or candidate, that component is skipped and the
    remaining weights are re-normalized.
    """
    if weights is None:
        weights = RECOMMENDER_WEIGHTS

    total_weight = 0.0
    total_sim = 0.0

    blob_map = {
        "genre": "genre_vector",
        "keyword": "keyword_vector",
        "text": "text_embedding",
        "metadata": "metadata_vector",
    }

    for component, w in weights.items():
        if component == "person":
            # Jaccard similarity on person sets
            q_persons = set(query_features.get("person_set", []))
            c_persons = set(candidate_features.get("person_set", []))
            if q_persons and c_persons:
                intersection = len(q_persons & c_persons)
                union = len(q_persons | c_persons)
                sim = intersection / union if union > 0 else 0.0
                total_sim += w * sim
                total_weight += w
        else:
            col = blob_map.get(component)
            if col is None:
                continue
            q_vec = query_features.get(col)
            c_vec = candidate_features.get(col)
            if q_vec is None or c_vec is None:
                continue
            # Ensure same dimensions (pad shorter with zeros)
            if len(q_vec) != len(c_vec):
                max_dim = max(len(q_vec), len(c_vec))
                q_padded = np.zeros(max_dim, dtype=np.float32)
                c_padded = np.zeros(max_dim, dtype=np.float32)
                q_padded[:len(q_vec)] = q_vec
                c_padded[:len(c_vec)] = c_vec
                q_vec, c_vec = q_padded, c_padded

            norm_q = np.linalg.norm(q_vec)
            norm_c = np.linalg.norm(c_vec)
            if norm_q > 0 and norm_c > 0:
                sim = float(np.dot(q_vec, c_vec) / (norm_q * norm_c))
                total_sim += w * sim
                total_weight += w

    if total_weight == 0:
        return 0.0

    # Re-normalize if some components were missing
    return total_sim / total_weight


def _popularity_debias(score: float, num_votes: int | None, alpha: float | None = None) -> float:
    """De-bias similarity score by popularity.

    Divides by log(1 + numVotes)^alpha so obscure titles get a slight
    boost and blockbusters don't dominate.
    """
    if alpha is None:
        alpha = RECOMMENDER_POPULARITY_ALPHA
    if num_votes is None or num_votes <= 0:
        return score
    return score / (math.log1p(num_votes) ** alpha)


# ── MMR Re-ranking ──────────────────────────────────────

def _mmr_rerank(
    query_features: dict,
    candidates: list[tuple[str, float]],  # [(tconst, score), ...]
    all_features: dict[str, dict],
    n: int,
    lambda_param: float | None = None,
    genre_floor: int = 3,
    language_floor: int = 2,
    title_info: dict[str, dict] | None = None,
) -> list[tuple[str, float]]:
    """Maximal Marginal Relevance re-ranking for diversity.

    λ=1.0 → pure relevance, λ=0.0 → maximum diversity.
    Also enforces genre and language diversity floors.

    Args:
        query_features: Feature dict for the query title
        candidates: Sorted list of (tconst, similarity_score)
        all_features: Full feature dict for all titles
        n: Number of results to return
        lambda_param: MMR diversity parameter
        genre_floor: Minimum number of distinct genres in results
        language_floor: Minimum number of distinct languages in results
        title_info: Optional title info dict for genre/language checking
    """
    if lambda_param is None:
        lambda_param = RECOMMENDER_MMR_LAMBDA

    if len(candidates) <= n:
        return candidates

    selected: list[tuple[str, float]] = []
    remaining = list(candidates)
    selected_genres: set[str] = set()
    selected_languages: set[str] = set()

    while len(selected) < n and remaining:
        best_idx = -1
        best_mmr = -float("inf")

        for i, (tconst, rel_score) in enumerate(remaining):
            # Relevance term
            relevance = rel_score

            # Redundancy term: max similarity to any already-selected item
            redundancy = 0.0
            if selected:
                cand_feat = all_features.get(tconst, {})
                for sel_t, _ in selected:
                    sel_feat = all_features.get(sel_t, {})
                    sim = _weighted_cosine_similarity(cand_feat, sel_feat)
                    redundancy = max(redundancy, sim)

            # MMR score
            mmr = lambda_param * relevance - (1 - lambda_param) * redundancy

            # Diversity bonus: boost titles with unseen genres/languages
            if title_info and tconst in title_info:
                info = title_info[tconst]
                cand_genres = set(info.get("genres", []))
                cand_lang = info.get("originalLanguage")

                # Genre diversity boost
                if len(selected_genres) < genre_floor and cand_genres - selected_genres:
                    mmr += RECOMMENDER_MMR_GENRE_BONUS

                # Language diversity boost
                if (
                    cand_lang
                    and len(selected_languages) < language_floor
                    and cand_lang not in selected_languages
                ):
                    mmr += RECOMMENDER_MMR_LANGUAGE_BONUS

            if mmr > best_mmr:
                best_mmr = mmr
                best_idx = i

        if best_idx < 0:
            break

        sel_tconst, sel_score = remaining.pop(best_idx)
        selected.append((sel_tconst, sel_score))

        # Track diversity
        if title_info and sel_tconst in title_info:
            info = title_info[sel_tconst]
            selected_genres.update(info.get("genres", []))
            lang = info.get("originalLanguage")
            if lang:
                selected_languages.add(lang)

    return selected


# ── Match Reasons ───────────────────────────────────────

def _compute_match_reasons(
    query_features: dict,
    candidate_features: dict,
    query_info: dict | None = None,
    candidate_info: dict | None = None,
    weights: dict[str, float] | None = None,
) -> list[str]:
    """Generate human-readable match reasons for a similarity.

    Driver reasons (genre/keyword/text/metadata/person/mood/quality/nn/
    watch2vec) are ranked by their ACTUAL measured contribution to this
    specific pair's score -- via scorers.ScorerRegistry.compute_breakdown,
    the same per-component math the real score is built from -- not a
    fixed per-type priority constant. A real, confirmed bug this fixes:
    "mood"/"quality" previously got a flat 0.75/0.65 priority regardless
    of `weights`, and "era"/"language" were ranked at 0.5/0.4 as if they
    were scoring drivers even though no scorer for either exists at all
    (RECOMMENDER_WEIGHTS/every preset only ever cover the 9 names
    ScorerRegistry registers) -- so a film sharing only era+language,
    with zero real driver contribution, could still out-rank genuine
    drivers in the explanation. era/language are kept, since they're
    real shared facts, but always listed after every real driver and
    phrased as "Also:" context, never mixed into the same ranking.

    Returns up to 3 reasons: real drivers first (by measured
    contribution, descending), then non-driver context.
    """
    if weights is None:
        weights = RECOMMENDER_WEIGHTS

    driver_reasons: list[tuple[float, str]] = []
    breakdown = _scorer_registry.compute_breakdown(query_features, candidate_features, weights)
    for entry in breakdown:
        if not entry["available"] or not entry["countedInScore"] or entry["contribution"] <= 0:
            continue
        name, contribution = entry["name"], entry["contribution"]
        if name == "genre":
            q_genres = set(query_info.get("genres", [])) if query_info else set()
            c_genres = set(candidate_info.get("genres", [])) if candidate_info else set()
            shared = q_genres & c_genres
            if shared:
                driver_reasons.append((contribution, f"Shared genres: {', '.join(sorted(shared)[:3])}"))
        elif name == "person":
            q_persons = set(query_features.get("person_set", []))
            c_persons = set(candidate_features.get("person_set", []))
            shared = q_persons & c_persons
            if shared:
                driver_reasons.append((contribution, f"Shared cast/crew ({len(shared)} in common)"))
        elif name == "text" and entry["similarity"] and entry["similarity"] > 0.5:
            driver_reasons.append((contribution, "Similar themes and plot"))
        elif name == "keyword" and entry["similarity"] and entry["similarity"] > 0.3:
            driver_reasons.append((contribution, "Similar keywords"))
        elif name == "mood" and entry["similarity"] and entry["similarity"] > 0.7:
            driver_reasons.append((contribution, "Similar mood and tone"))
        elif name == "quality":
            from scorers import _from_blob
            q_qv = _from_blob(query_features.get("quality_vector"))
            c_qv = _from_blob(candidate_features.get("quality_vector"))
            if q_qv is not None and c_qv is not None and len(q_qv) >= 12 and len(c_qv) >= 12:
                if any(q_qv[6:11] > 0.5) and any(c_qv[6:11] > 0.5):
                    driver_reasons.append((contribution, "Both critically acclaimed"))
        elif name == "nn" and entry["similarity"] and entry["similarity"] > 0.7:
            driver_reasons.append((contribution, "Similar learned content profile"))
        elif name == "watch2vec" and entry["similarity"] and entry["similarity"] > 0.7:
            driver_reasons.append((contribution, "Similar overall viewing pattern"))

    driver_reasons.sort(key=lambda x: x[0], reverse=True)
    reasons = [text for _contribution, text in driver_reasons]

    # Non-driver context: real shared facts, but no scorer for either
    # exists in ScorerRegistry at any weight -- these can never have
    # actually influenced the score, so they're never ranked alongside
    # real drivers, only appended after, and phrased to read as context.
    if len(reasons) < 3 and query_info and candidate_info:
        q_year, c_year = query_info.get("startYear"), candidate_info.get("startYear")
        if q_year and c_year and abs(q_year - c_year) <= 5:
            reasons.append(f"Also: same era ({c_year})")
    if len(reasons) < 3 and query_info and candidate_info:
        q_lang, c_lang = query_info.get("originalLanguage"), candidate_info.get("originalLanguage")
        if q_lang and c_lang and q_lang == c_lang and q_lang != "en":
            reasons.append(f"Also: same language ({c_lang})")

    return reasons[:3]


# ── Public API ──────────────────────────────────────────

def _batch_cosine_similarity(
    query_feat: dict,
    candidate_tconsts: list[str],
    all_features: dict[str, dict],
) -> list[tuple[str, float]]:
    """Fast vectorized similarity computation.

    Uses numpy batch operations for each component, then
    combines with weights. Much faster than per-pair Python loops.
    """
    weights = RECOMMENDER_WEIGHTS
    blob_map = {
        "genre": "genre_vector",
        "keyword": "keyword_vector",
        "text": "text_embedding",
        "metadata": "metadata_vector",
    }

    n_cand = len(candidate_tconsts)
    if n_cand == 0:
        return []

    # Accumulate weighted similarity
    total_sim = np.zeros(n_cand, dtype=np.float64)
    total_weight = np.zeros(n_cand, dtype=np.float64)

    # Vector components: batch cosine similarity
    for component in ["genre", "keyword", "text", "metadata"]:
        w = weights.get(component, 0)
        if w == 0:
            continue
        col = blob_map[component]
        q_vec = query_feat.get(col)
        if q_vec is None:
            continue

        # Collect candidate vectors, track which have data
        q_dim = len(q_vec)
        batch_vecs = []
        valid_mask = []
        for t in candidate_tconsts:
            c_vec = all_features[t].get(col)
            if c_vec is not None and len(c_vec) == q_dim:
                batch_vecs.append(c_vec)
                valid_mask.append(True)
            else:
                batch_vecs.append(np.zeros(q_dim, dtype=np.float32))
                valid_mask.append(False)

        if not any(valid_mask):
            continue

        # Vectorized cosine similarity
        mat = np.array(batch_vecs, dtype=np.float32)
        q = q_vec.reshape(1, -1)
        norms = np.linalg.norm(mat, axis=1)
        q_norm = np.linalg.norm(q)
        if q_norm == 0:
            continue

        # Avoid division by zero
        safe_norms = np.where(norms > 0, norms, 1.0)
        sims = (mat @ q.T).flatten() / (safe_norms * q_norm)
        sims = np.clip(sims, 0, 1)  # clamp negatives

        for i, valid in enumerate(valid_mask):
            if valid:
                total_sim[i] += w * sims[i]
                total_weight[i] += w

    # Person component: Jaccard similarity (not vectorizable easily)
    w_person = weights.get("person", 0)
    if w_person > 0:
        q_persons = set(query_feat.get("person_set", []))
        if q_persons:
            for i, t in enumerate(candidate_tconsts):
                c_persons = set(all_features[t].get("person_set", []))
                if c_persons:
                    intersection = len(q_persons & c_persons)
                    union = len(q_persons | c_persons)
                    if union > 0:
                        total_sim[i] += w_person * (intersection / union)
                        total_weight[i] += w_person

    # Normalize
    safe_weights = np.where(total_weight > 0, total_weight, 1.0)
    final_scores = total_sim / safe_weights

    # Filter near-zero and return sorted
    results = [
        (candidate_tconsts[i], float(final_scores[i]))
        for i in range(n_cand)
        if final_scores[i] > 0.01
    ]
    results.sort(key=lambda x: x[1], reverse=True)
    return results


def get_similar(
    conn: sqlite3.Connection,
    tconst: str,
    n: int = 12,
    preset: str = "default",
    custom_weights: dict[str, float] | None = None,
) -> list[dict]:
    """Find n similar UNWATCHED titles for a given tconst.

    Uses a two-tier strategy:
      1. Load the query title's features
      2. Pre-filter unwatched candidates via SQL (genre overlap + quality)
      3. Load candidate features and compute batch similarity via ScorerRegistry
      4. MMR rerank for diversity
      5. Return top-n unwatched recommendations
    """
    t0 = time.time()

    # Resolve weights
    if custom_weights:
        weights = validate_preset(custom_weights)
    else:
        weights = get_preset(preset)

    # Load query title's features
    query_features = _load_features_for(conn, [tconst])
    if tconst not in query_features:
        log.warning("No features for %s — cannot compute similarity.", tconst)
        return []

    query_feat = query_features[tconst]

    # Find unwatched candidate pool via SQL pre-filter
    candidate_tconsts = _find_unwatched_candidates(conn, tconst, limit=5000)
    if not candidate_tconsts:
        log.info("No unwatched candidates found for %s", tconst)
        return []

    # Load candidate features
    candidate_features = _load_features_for(conn, candidate_tconsts)
    if not candidate_features:
        log.info("No candidate features loaded for %s", tconst)
        return []

    # Merge query + candidates for similarity computation
    all_features = {**candidate_features, tconst: query_feat}
    valid_candidates = [t for t in candidate_tconsts if t in candidate_features]

    # Batch scoring via ScorerRegistry
    cand_feat_list = [candidate_features[t] for t in valid_candidates]
    for i, t in enumerate(valid_candidates):
        cand_feat_list[i]["tconst"] = t
    scored = _scorer_registry.batch_compute(query_feat, cand_feat_list, weights)
    candidates = [(t, s) for t, s in scored if s > 0.01]

    # Sort by similarity
    candidates.sort(key=lambda x: x[1], reverse=True)

    # Take top candidates for MMR (need more than n for diversity)
    pool_size = min(len(candidates), n * 5)
    pool = candidates[:pool_size]

    # Load title info for MMR diversity + display
    pool_tconsts = [t for t, _ in pool]
    title_info = _load_title_info(conn, pool_tconsts + [tconst])

    # Apply popularity de-biasing
    debiased = []
    for t, score in pool:
        info = title_info.get(t, {})
        num_votes = info.get("numVotes")
        debiased_score = _popularity_debias(score, num_votes)
        debiased.append((t, debiased_score))
    debiased.sort(key=lambda x: x[1], reverse=True)

    # MMR re-ranking
    reranked = _mmr_rerank(
        query_feat, debiased, all_features, n,
        title_info=title_info,
    )

    # Build results with match reasons
    query_info = title_info.get(tconst)
    results = []
    for t, score in reranked:
        info = title_info.get(t, {})
        cand_feat = all_features.get(t, {})
        match_reasons = _compute_match_reasons(query_feat, cand_feat, query_info, info, weights)
        results.append({
            **info,
            "similarityScore": round(score, 4),
            "matchReasons": match_reasons,
        })

    elapsed = time.time() - t0
    log.info("get_similar(%s): %d results in %.2fs (candidates=%d, pool=%d)",
             tconst, len(results), elapsed, len(valid_candidates), pool_size)
    return results


def get_personalised_recommendations(
    conn: sqlite3.Connection, n: int = 30, preset: str = "default"
) -> dict:
    """Generate personalised recommendation sections.

    Returns a dict with themed sections:
      - "becauseYouWatched": recs based on a random highly-rated watched film
      - "directorsYouMightLike": titles from directors of watched films
      - "hiddenGems": high-quality low-popularity unwatched titles
      - "expandYourHorizons": titles from underrepresented genres/languages

    Each section contains up to n//4 items.
    """
    t0 = time.time()
    section_size = max(n // 4, 5)
    weights = get_preset(preset)
    watched_features = _load_watched_features(conn)
    watched = _load_watched_set(conn)

    if not watched:
        return {"sections": [], "totalRecommendations": 0}

    sections = []

    # ── Section 1: "Because you watched …" ──
    # Pick a random highly-rated watched title with features — film-scoped
    # (R4-2C.3A.3A): a watched short/video/tvSeries/tvMiniSeries can't
    # anchor a film recommendation here.
    watched_with_features = list(_filter_to_film_types(
        conn, [t for t in watched if t in watched_features],
    ))
    if watched_with_features:
        # Get ratings for watched titles to pick a good anchor
        watched_info = _load_title_info(conn, watched_with_features)
        rated_watched = [
            (t, info.get("averageRating", 0) or 0)
            for t, info in watched_info.items()
            if info.get("averageRating")
        ]
        if rated_watched:
            # Weighted random: prefer highly rated
            rated_watched.sort(key=lambda x: x[1], reverse=True)
            top_n = rated_watched[:min(20, len(rated_watched))]
            pick_probs = np.array([r for _, r in top_n], dtype=np.float32)
            pick_probs = pick_probs / pick_probs.sum()
            idx = np.random.choice(len(top_n), p=pick_probs)
            anchor_tconst = top_n[idx][0]
        else:
            anchor_tconst = np.random.choice(watched_with_features)

        anchor_info = watched_info.get(anchor_tconst, {})
        # Get similar *unwatched* titles
        similar = _get_similar_to_anchor(
            watched_features, anchor_tconst, watched, section_size, conn, weights
        )
        if similar:
            sections.append({
                "type": "becauseYouWatched",
                "title": f"Because you watched {anchor_info.get('primaryTitle', 'a film')}",
                "anchorTconst": anchor_tconst,
                "films": similar,
            })

    # ── Section 2: "Directors you might like" ──
    director_recs = _get_director_recommendations(conn, watched, section_size)
    if director_recs:
        sections.append({
            "type": "directorsYouMightLike",
            "title": "Directors you might like",
            "films": director_recs,
        })

    # ── Section 3: "Hidden gems" ──
    hidden_gems = _get_hidden_gems(conn, watched_features, watched, section_size)
    if hidden_gems:
        sections.append({
            "type": "hiddenGems",
            "title": "Hidden gems",
            "films": hidden_gems,
        })

    # ── Section 4: "Expand your horizons" ──
    horizon_recs = _get_horizon_expansion(conn, watched, section_size)
    if horizon_recs:
        sections.append({
            "type": "expandYourHorizons",
            "title": "Expand your horizons",
            "films": horizon_recs,
        })

    # ── Section 5: "Same vibe" ──
    vibe_recs = _get_same_vibe(conn, watched_features, watched, section_size)
    if vibe_recs:
        sections.append({
            "type": "sameVibe",
            "title": "Same vibe",
            "films": vibe_recs,
        })

    # ── Section 6: "Award winners" ──
    award_recs = _get_award_winners(conn, watched, section_size)
    if award_recs:
        sections.append({
            "type": "awardWinners",
            "title": "Award winners you haven't seen",
            "films": award_recs,
        })

    total = sum(len(s["films"]) for s in sections)
    elapsed = time.time() - t0
    log.info("get_personalised_recommendations: %d sections, %d total in %.2fs",
             len(sections), total, elapsed)

    return {"sections": sections, "totalRecommendations": total}


# ── Recommendation Section Helpers ──────────────────────

def _get_similar_to_anchor(
    watched_features: dict,
    anchor_tconst: str,
    watched: set[str],
    n: int,
    conn: sqlite3.Connection,
    weights: dict[str, float] | None = None,
) -> list[dict]:
    """Get top-n unwatched titles similar to an anchor title.

    Uses the full title_features pool (3M+) to find unwatched candidates.
    Applies taste-cluster affinity boost when clusters exist.
    """
    if anchor_tconst not in watched_features:
        return []

    if weights is None:
        weights = get_preset("default")

    anchor_feat = watched_features[anchor_tconst]

    # Find unwatched candidates from the full feature pool — film-scoped
    # (R4-2C.3A.3A): this section is a Home film recommendation, not
    # explicit title-detail similarity.
    candidate_tconsts = _find_unwatched_candidates(
        conn, anchor_tconst, limit=3000, candidate_types=_FILM_TYPES,
    )
    if not candidate_tconsts:
        return []

    candidate_features = _load_features_for(conn, candidate_tconsts)
    valid_candidates = [t for t in candidate_tconsts if t in candidate_features]
    if not valid_candidates:
        return []

    all_features = {**candidate_features, anchor_tconst: anchor_feat}

    # Score via ScorerRegistry
    cand_feat_list = [candidate_features[t] for t in valid_candidates]
    for i, t in enumerate(valid_candidates):
        cand_feat_list[i]["tconst"] = t
    scored = _scorer_registry.batch_compute(anchor_feat, cand_feat_list, weights)
    candidates = [(t, s) for t, s in scored if s > 0.01]

    # Taste-cluster affinity boost (10%)
    try:
        anchor_cluster = conn.execute(
            "SELECT cluster_id FROM user_taste_assignments WHERE tconst = ?",
            (anchor_tconst,),
        ).fetchone()
        if anchor_cluster:
            cluster_id = anchor_cluster[0]
            cluster_tconsts = {
                r[0] for r in conn.execute(
                    "SELECT tconst FROM user_taste_assignments WHERE cluster_id = ?",
                    (cluster_id,),
                ).fetchall()
            }
            candidates = [
                (t, s * 1.10 if t in cluster_tconsts else s)
                for t, s in candidates
            ]
    except sqlite3.OperationalError:
        pass  # Clusters not built yet

    candidates.sort(key=lambda x: x[1], reverse=True)
    top = candidates[:n * 3]

    if not top:
        return []

    top_tconsts = [t for t, _ in top]
    title_info = _load_title_info(conn, top_tconsts + [anchor_tconst])
    anchor_info = title_info.get(anchor_tconst)

    # De-bias and rerank
    debiased = []
    for t, score in top:
        info = title_info.get(t, {})
        debiased.append((t, _popularity_debias(score, info.get("numVotes"))))
    debiased.sort(key=lambda x: x[1], reverse=True)

    reranked = _mmr_rerank(anchor_feat, debiased, all_features, n, title_info=title_info)

    results = []
    for t, score in reranked:
        info = title_info.get(t, {})
        cand_feat = all_features.get(t, {})
        match_reasons = _compute_match_reasons(anchor_feat, cand_feat, anchor_info, info, weights)
        results.append({
            **info,
            "similarityScore": round(score, 4),
            "matchReasons": match_reasons,
        })
    return results


def _get_director_recommendations(
    conn: sqlite3.Connection,
    watched: set[str],
    n: int,
) -> list[dict]:
    """Recommend unwatched films from directors of watched films.

    Finds directors the user has watched ≥2 films from, then
    recommends their other films sorted by rating.
    """
    if not watched:
        return []

    # Get directors with ≥2 watched films. `INDEXED BY idx_principals_tc`
    # is load-bearing, not decorative: even rewritten as p.tconst IN
    # (watched) instead of joining against titles WHERE isWatched=1,
    # SQLite's cost-based planner still chose to enter via
    # idx_principals_cat and scan every director-credit row in the
    # 97M+-row principals table, probing membership in the ~2K-item IN
    # list per row — 119s. Forcing entry via the tconst index (a direct
    # lookup per watched title, category checked after) measured 1.1s on
    # the real dataset. If principals' schema/indexes ever change, re-time
    # this rather than assuming the hint is still harmless.
    placeholders = ",".join("?" * len(watched))
    rows = conn.execute(f"""
        SELECT p.nconst, pe.primaryName, COUNT(*) AS cnt
        FROM principals p INDEXED BY idx_principals_tc
        JOIN persons pe ON pe.nconst = p.nconst
        WHERE p.category = 'director'
          AND p.tconst IN ({placeholders})
        GROUP BY p.nconst
        HAVING cnt >= 2
        ORDER BY cnt DESC
        LIMIT 10
    """, list(watched)).fetchall()

    if not rows:
        return []

    director_nconsts = [r[0] for r in rows]
    placeholders = ",".join("?" * len(director_nconsts))

    # Get their unwatched films. Same INDEXED BY reasoning as above: left
    # to its own judgment, SQLite entered via idx_principals_cat again
    # here (scanning by category, not by the ~10 director nconsts), which
    # meant probing `titles` for isWatched=0 — effectively the whole
    # titles table minus what's watched (12M+ rows) — for every director
    # credit row. Forcing entry via idx_principals_nc measured <0.1s vs
    # 59s on the real dataset.
    film_rows = conn.execute(f"""
        SELECT DISTINCT p.tconst
        FROM principals p INDEXED BY idx_principals_nc
        JOIN titles t ON t.tconst = p.tconst
        LEFT JOIN ratings r ON r.tconst = t.tconst
        WHERE p.nconst IN ({placeholders})
          AND p.category = 'director'
          AND t.isWatched = 0
          AND t.titleType IN ('movie', 'tvMovie')
          AND (r.averageRating IS NULL OR r.averageRating >= 5.0)
        ORDER BY r.averageRating DESC NULLS LAST
        LIMIT ?
    """, director_nconsts + [n * 3]).fetchall()

    if not film_rows:
        return []

    tconsts = [r[0] for r in film_rows]
    title_info = _load_title_info(conn, tconsts[:n])

    results = []
    for t in tconsts[:n]:
        info = title_info.get(t)
        if info:
            info["matchReasons"] = ["From a director you've enjoyed"]
            info["similarityScore"] = None
            results.append(info)

    return results


def _get_hidden_gems(
    conn: sqlite3.Connection,
    watched_features: dict,
    watched: set[str],
    n: int,
) -> list[dict]:
    """Find high-quality, low-popularity unwatched titles that
    match the user's taste profile.

    "Hidden gem" = rating ≥ 7.0 AND numVotes < 50,000.
    Loads features from the full pool for unwatched candidates.
    """
    # Build user taste profile: average feature vectors of watched titles
    watched_with_features = [t for t in watched if t in watched_features]
    if not watched_with_features:
        return []

    # Average feature vectors as taste profile
    taste_vectors = {}
    for col in BLOB_COLS:
        vecs = [watched_features[t][col] for t in watched_with_features
                if watched_features[t].get(col) is not None]
        if vecs:
            min_dim = min(len(v) for v in vecs)
            truncated = [v[:min_dim] for v in vecs]
            taste_vectors[col] = np.mean(truncated, axis=0).astype(np.float32)

    # Build taste person set (most frequent persons)
    all_persons: dict[str, int] = {}
    for t in watched_with_features:
        for p in watched_features[t].get("person_set", []):
            all_persons[p] = all_persons.get(p, 0) + 1
    top_persons = sorted(all_persons, key=all_persons.get, reverse=True)[:5]
    taste_vectors["person_set"] = top_persons

    # Find hidden gems from DB — use title_features join to ensure we have features.
    #
    # Entering via `ratings` (INDEXED BY idx_ratings_votes_rating) rather
    # than `titles WHERE isWatched=0` matters a lot: the latter lets
    # SQLite's planner start from a 12M+-row scan (nearly the whole
    # titles table) and probe outward, instead of starting from the
    # numVotes/averageRating range — which is actually highly selective
    # (~87K rows on the real dataset) — and probing inward. Measured 12s+
    # vs <0.5s. The `te.composite_rating >= 7.0 OR r.averageRating >= 7.0`
    # condition was simplified to averageRating alone (composite_rating
    # still gets first priority in ORDER BY) because an OR spanning two
    # tables defeats this index entirely, even when forced — a handful of
    # titles that clear the composite-rating bar without also clearing
    # 7.0 on raw IMDb rating are worth losing for a >20x speedup here.
    rows = conn.execute("""
        SELECT t.tconst
        FROM ratings r INDEXED BY idx_ratings_votes_rating
        JOIN titles t ON t.tconst = r.tconst
        JOIN title_features tf ON tf.tconst = t.tconst
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        WHERE t.isWatched = 0
          AND t.titleType IN ('movie', 'tvMovie')
          AND r.numVotes < 50000
          AND r.numVotes >= 500
          AND r.averageRating >= 7.0
        ORDER BY COALESCE(te.composite_rating, r.averageRating) DESC
        LIMIT ?
    """, (n * 20,)).fetchall()

    if not rows:
        return []

    # Load features for these candidates
    candidate_tconsts = [r[0] for r in rows if r[0] not in watched]
    candidate_features = _load_features_for(conn, candidate_tconsts)

    # Score candidates against taste profile using ScorerRegistry
    taste_weights = get_preset("hidden_gem")
    cand_feat_list = [candidate_features[t] for t in candidate_tconsts if t in candidate_features]
    valid_tconsts = [t for t in candidate_tconsts if t in candidate_features]
    for i, t in enumerate(valid_tconsts):
        cand_feat_list[i]["tconst"] = t
    scored = _scorer_registry.batch_compute(taste_vectors, cand_feat_list, taste_weights)
    candidates = [(t, s) for t, s in scored if s > 0.01]

    candidates.sort(key=lambda x: x[1], reverse=True)
    top = candidates[:n]

    tconsts = [t for t, _ in top]
    title_info = _load_title_info(conn, tconsts)

    results = []
    for t, score in top:
        info = title_info.get(t)
        if info:
            info["matchReasons"] = ["Hidden gem matching your taste"]
            info["similarityScore"] = round(score, 4)
            results.append(info)

    return results


def _get_horizon_expansion(
    conn: sqlite3.Connection,
    watched: set[str],
    n: int,
) -> list[dict]:
    """Recommend titles from genres/languages the user hasn't explored yet.

    Finds genres the user has watched <3 titles from and selects
    well-rated films from those genres.
    """
    # Count genre frequency in watched films
    genre_counts: dict[str, int] = {}
    lang_counts: dict[str, int] = {}

    watched_list = list(watched)
    if not watched_list:
        return []

    # Batch query for efficiency
    batch_size = 500
    for i in range(0, len(watched_list), batch_size):
        batch = watched_list[i:i + batch_size]
        placeholders = ",".join("?" * len(batch))

        lang_rows = conn.execute(f"""
            SELECT te.original_language
            FROM titles t
            LEFT JOIN title_enrichment te ON te.tconst = t.tconst
            WHERE t.tconst IN ({placeholders})
        """, batch).fetchall()
        for r in lang_rows:
            if r[0]:
                lang_counts[r[0]] = lang_counts.get(r[0], 0) + 1

        # Effective genre representation (title_genres: IMDb + TMDB +
        # mapped Wikidata), not raw titles.genres — otherwise a genre a
        # watched title only carries via TMDB/Wikidata provenance would
        # never count toward "the user has already seen this genre",
        # making it look permanently underrepresented even after
        # multiple genuine watches, while the candidate side below
        # already searches the same effective layer. One indexed query
        # per batch (title_genres' PK leads with tconst), not per-title.
        genre_rows = conn.execute(f"""
            SELECT genre FROM title_genres WHERE tconst IN ({placeholders})
        """, batch).fetchall()
        for r in genre_rows:
            genre_counts[r[0]] = genre_counts.get(r[0], 0) + 1

    # Find underrepresented genres (< 3 watched)
    underrep_genres = [g for g, c in genre_counts.items() if c < 3]
    if not underrep_genres:
        # All genres well-represented; try languages instead
        underrep_langs = [l for l, c in lang_counts.items() if c < 3 and l != "en"]
        if underrep_langs:
            # Find well-rated films in underrepresented languages
            lang_placeholders = ",".join("?" * len(underrep_langs[:5]))
            rows = conn.execute(f"""
                SELECT t.tconst
                FROM titles t
                JOIN title_enrichment te ON te.tconst = t.tconst
                JOIN ratings r ON r.tconst = t.tconst
                WHERE t.isWatched = 0
                  AND t.titleType IN ('movie', 'tvMovie')
                  AND te.original_language IN ({lang_placeholders})
                  AND r.averageRating >= 7.0
                  AND r.numVotes >= 1000
                ORDER BY r.averageRating DESC
                LIMIT ?
            """, underrep_langs[:5] + [n]).fetchall()
        else:
            return []
    else:
        # Find well-rated films in underrepresented genres, via
        # title_genres (effective facets), not a titles.genres LIKE scan.
        # R3-2B controller gate re-benchmarked four forms against this
        # exact query shape (production, read-only, common/uncommon/
        # multi-genre): LIKE ~0.67-0.71s, EXISTS/JOIN ~0.75-0.79s (a
        # consistent but modest ~0.08-0.1s regression), a candidate
        # IN-subquery form ~0.07s for the rare genre but 2.2-3.9s for
        # common/multi-genre (highly inconsistent, rejected). Chosen:
        # EXISTS — the controller judged ~0.1s an acceptable cost for
        # semantic consistency (this path can now match a TMDB/Wikidata-
        # only effective genre, which the old titles.genres-only LIKE
        # scan could never see once titles.genres became IMDb-only
        # canonical storage).
        genre_clauses = " OR ".join(
            ["EXISTS (SELECT 1 FROM title_genres tg WHERE tg.tconst = t.tconst AND tg.genre = ?)"
             for _ in underrep_genres[:5]]
        )
        genre_params = list(underrep_genres[:5])
        rows = conn.execute(f"""
            SELECT t.tconst
            FROM titles t
            JOIN ratings r ON r.tconst = t.tconst
            WHERE t.isWatched = 0
              AND t.titleType IN ('movie', 'tvMovie')
              AND ({genre_clauses})
              AND r.averageRating >= 7.0
              AND r.numVotes >= 1000
            ORDER BY r.averageRating DESC
            LIMIT ?
        """, genre_params + [n]).fetchall()

    if not rows:
        return []

    tconsts = [r[0] for r in rows][:n]
    title_info = _load_title_info(conn, tconsts)

    results = []
    for t in tconsts:
        info = title_info.get(t)
        if info:
            info["matchReasons"] = ["Explore something different"]
            info["similarityScore"] = None
            results.append(info)

    return results


def _get_same_vibe(
    conn: sqlite3.Connection,
    watched_features: dict,
    watched: set[str],
    n: int,
) -> list[dict]:
    """Find unwatched titles with similar mood/atmosphere to watched titles.

    Averages mood vectors of watched titles, scores candidates by MoodScorer,
    then applies MMR reranking for diversity.
    """
    # Taste profile keeps its historical population (R4-2C.3A.3A
    # correction): Home's output being film-scoped doesn't mean a watched
    # short/video/tvSeries/tvMiniSeries stops informing the user's taste —
    # that would be an unauthorized model-input change, not a candidate/
    # anchor policy cleanup.
    watched_with_mood = [
        t for t in watched
        if t in watched_features and watched_features[t].get("mood_vector") is not None
    ]
    if not watched_with_mood:
        return []

    # Average mood vector as vibe profile
    mood_vecs = [watched_features[t]["mood_vector"] for t in watched_with_mood]
    min_dim = min(len(v) for v in mood_vecs)
    truncated = [v[:min_dim] for v in mood_vecs]
    avg_mood = np.mean(truncated, axis=0).astype(np.float32)

    # Build a synthetic query featuring mainly mood
    taste_profile: dict = {"mood_vector": avg_mood}
    for col in BLOB_COLS:
        if col != "mood_vector":
            vecs = [watched_features[t][col] for t in watched_with_mood
                    if watched_features[t].get(col) is not None]
            if vecs:
                vmin = min(len(v) for v in vecs)
                taste_profile[col] = np.mean([v[:vmin] for v in vecs], axis=0).astype(np.float32)

    # Anchor selection is film-scoped (R4-2C.3A.3A): this section is a
    # Home film recommendation, not explicit title-detail similarity, so
    # only a movie/tvMovie may seed candidate retrieval — but the taste
    # profile above still reflects the full watched-with-mood population.
    film_anchor_pool = list(_filter_to_film_types(conn, watched_with_mood))
    if not film_anchor_pool:
        return []
    anchor = film_anchor_pool[np.random.randint(len(film_anchor_pool))]
    candidate_tconsts = _find_unwatched_candidates(
        conn, anchor, limit=5000, candidate_types=_FILM_TYPES,
    )
    if not candidate_tconsts:
        return []

    candidate_features_map = _load_features_for(conn, candidate_tconsts)
    valid = [t for t in candidate_tconsts if t in candidate_features_map]
    if not valid:
        return []

    # Score with vibe_match preset (heavily weighted toward mood)
    vibe_weights = get_preset("vibe_match")
    cand_list = [candidate_features_map[t] for t in valid]
    for i, t in enumerate(valid):
        cand_list[i]["tconst"] = t
    scored = _scorer_registry.batch_compute(taste_profile, cand_list, vibe_weights)
    scored = [(t, s) for t, s in scored if s > 0.01]
    scored.sort(key=lambda x: x[1], reverse=True)

    top = scored[:n * 3]
    if not top:
        return []

    top_tconsts = [t for t, _ in top]
    title_info = _load_title_info(conn, top_tconsts)
    all_feat = {**candidate_features_map}

    # De-bias + MMR
    debiased = [
        (t, _popularity_debias(s, title_info.get(t, {}).get("numVotes")))
        for t, s in top
    ]
    debiased.sort(key=lambda x: x[1], reverse=True)
    reranked = _mmr_rerank(taste_profile, debiased, all_feat, n, title_info=title_info)

    results = []
    for t, score in reranked:
        info = title_info.get(t, {})
        info["matchReasons"] = ["Similar mood and tone"]
        info["similarityScore"] = round(score, 4)
        results.append(info)

    return results


def _get_award_winners(
    conn: sqlite3.Connection,
    watched: set[str],
    n: int,
) -> list[dict]:
    """Find unwatched award-winning titles sorted by quality.

    Queries title_awards for wins, filters to unwatched, sorted by votes.
    """
    try:
        rows = conn.execute("""
            SELECT DISTINCT ta.tconst
            FROM title_awards ta
            JOIN titles t ON t.tconst = ta.tconst
            JOIN ratings r ON r.tconst = t.tconst
            WHERE ta.result = 'won'
              AND t.isWatched = 0
              AND t.titleType IN ('movie', 'tvMovie')
              AND r.numVotes >= 1000
            ORDER BY r.numVotes DESC
            LIMIT ?
        """, (n * 5,)).fetchall()
    except sqlite3.OperationalError:
        # title_awards table may not exist
        return []

    if not rows:
        return []

    candidate_tconsts = [r[0] for r in rows if r[0] not in watched][:n]
    title_info = _load_title_info(conn, candidate_tconsts)

    results = []
    for t in candidate_tconsts:
        info = title_info.get(t)
        if info:
            info["matchReasons"] = ["Award-winning film"]
            info["similarityScore"] = None
            results.append(info)

    return results

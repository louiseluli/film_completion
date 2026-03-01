#!/usr/bin/env python3
"""
06_build_features.py – Offline feature-extraction pipeline for the
                        Film Completion recommendation engine.

Reads enrichment data from the SQLite database and builds five
feature vectors per title:

  1. genre_vector    – multi-resolution binary+TF-IDF genre features
  2. keyword_vector  – TF-IDF over TMDB keyword vocabulary
  3. text_embedding  – sentence-transformer dense embedding (384-dim)
  4. metadata_vector – decade, runtime, language, country, collection,
                       rating bucket features
  5. person_set      – JSON list of top-5 principal nconsts

All vectors are stored as float32 numpy blobs in the `title_features`
table so the runtime recommender never touches raw enrichment data.

Usage:
    python 06_build_features.py                # build all
    python 06_build_features.py --force        # rebuild everything
    python 06_build_features.py --stats        # report coverage
    python 06_build_features.py --analyze      # data-quality analysis
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

from config import (
    DB_PATH,
    GENRE_ALIAS,
    IMDB_GENRES,
    KEYWORD_TF_IDF_MAX_FEATURES,
    SENTENCE_MODEL_NAME,
)

# ── Logging ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ── Helpers ──────────────────────────────────────────────

def _ensure_schema(conn: sqlite3.Connection):
    """Create the title_features table if it doesn't exist."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS title_features (
            tconst          TEXT PRIMARY KEY,
            genre_vector    BLOB,
            keyword_vector  BLOB,
            text_embedding  BLOB,
            metadata_vector BLOB,
            person_set      TEXT,
            built_at        TEXT
        );
    """)
    conn.commit()


def _to_blob(arr: np.ndarray) -> bytes:
    """Serialize a numpy array to bytes."""
    return arr.astype(np.float32).tobytes()


def _from_blob(blob: bytes | None, dim: int) -> np.ndarray | None:
    """Deserialize a numpy array from bytes."""
    if blob is None:
        return None
    return np.frombuffer(blob, dtype=np.float32).reshape(-1)[:dim]


# ── Genre Vector ─────────────────────────────────────────

def _build_canonical_genre_list(conn: sqlite3.Connection) -> list[str]:
    """Build a deterministic canonical genre list from genre_mapping + IMDb genres."""
    canonical = set()
    # From IMDb genres
    for g in IMDB_GENRES:
        canonical.add(GENRE_ALIAS.get(g, g))
    # From genre_mapping table (includes TMDB + Wikidata)
    try:
        rows = conn.execute("SELECT DISTINCT canonical_name FROM genre_mapping").fetchall()
        for r in rows:
            canonical.add(r[0])
    except sqlite3.OperationalError:
        pass
    return sorted(canonical)


def _build_genre_vectors(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], list[str]]:
    """Build multi-resolution genre vectors for all enriched titles.

    Resolution layers:
      1. Canonical binary vector (from IMDb genres via GENRE_ALIAS)
      2. Wikidata QID binary features (sub-genre granularity)
      3. Wikidata genre label TF-IDF (captures semantic similarity)

    Returns: (tconst→vector mapping, feature_names list)
    """
    canonical_list = _build_canonical_genre_list(conn)
    canonical_idx = {g: i for i, g in enumerate(canonical_list)}

    # Collect all Wikidata QIDs present
    wd_qids = []
    try:
        wd_qids = [r[0] for r in conn.execute(
            "SELECT DISTINCT genre_qid FROM title_wikidata_genres ORDER BY genre_qid"
        ).fetchall()]
    except sqlite3.OperationalError:
        pass
    wd_qid_idx = {q: len(canonical_list) + i for i, q in enumerate(wd_qids)}

    binary_dim = len(canonical_list) + len(wd_qids)

    # Gather titles from the RECOMMENDATION POOL:
    #   1. All watched / enriched titles (always)
    #   2. Quality unwatched candidates: movies with rating ≥ 5, votes ≥ 500
    # This ~20-50K subset keeps the DB small while providing great recommendations.
    rows = conn.execute("""
        SELECT t.tconst, t.genres
        FROM titles t
        WHERE t.genres IS NOT NULL AND t.genres != ''
          AND (
            t.isWatched = 1
            OR EXISTS (SELECT 1 FROM title_enrichment te WHERE te.tconst = t.tconst)
            OR (
              t.titleType IN ('movie', 'tvMovie', 'tvMiniSeries', 'tvSeries')
              AND EXISTS (
                SELECT 1 FROM ratings r
                WHERE r.tconst = t.tconst
                  AND r.averageRating >= 5.0
                  AND r.numVotes >= 500
              )
            )
          )
    """).fetchall()
    log.info("Genre builder: processing %d titles with genres (quality pool)", len(rows))

    tconst_list = [r[0] for r in rows]
    if not tconst_list:
        return {}, []

    # IMDb canonical binary features
    binary_vectors = {}
    for r in rows:
        vec = np.zeros(binary_dim, dtype=np.float32)
        if r[1]:
            for g in r[1].split(","):
                canon = GENRE_ALIAS.get(g.strip(), g.strip())
                if canon in canonical_idx:
                    vec[canonical_idx[canon]] = 1.0
        binary_vectors[r[0]] = vec

    # Add Wikidata QID features
    if wd_qids:
        try:
            wd_rows = conn.execute(
                "SELECT tconst, genre_qid FROM title_wikidata_genres"
            ).fetchall()
            for r in wd_rows:
                if r[0] in binary_vectors and r[1] in wd_qid_idx:
                    binary_vectors[r[0]][wd_qid_idx[r[1]]] = 1.0
        except sqlite3.OperationalError:
            pass

    # TF-IDF on Wikidata genre labels (captures semantic similarity)
    wd_label_docs = {}
    try:
        wd_label_rows = conn.execute(
            "SELECT tconst, genre_label FROM title_wikidata_genres"
        ).fetchall()
        for r in wd_label_rows:
            if r[0] not in wd_label_docs:
                wd_label_docs[r[0]] = []
            wd_label_docs[r[0]].append(r[1] or "")
    except sqlite3.OperationalError:
        pass

    tfidf_dim = 0
    tfidf_vectors = {}
    if wd_label_docs:
        # Build corpus in tconst_list order
        ordered_tconsts = [t for t in tconst_list if t in wd_label_docs]
        if ordered_tconsts:
            corpus = [" ".join(wd_label_docs.get(t, [])) for t in ordered_tconsts]
            vectorizer = TfidfVectorizer(max_features=50, stop_words="english")
            try:
                tfidf_matrix = vectorizer.fit_transform(corpus)
                tfidf_dim = tfidf_matrix.shape[1]
                for i, t in enumerate(ordered_tconsts):
                    tfidf_vectors[t] = tfidf_matrix[i].toarray().flatten().astype(np.float32)
            except ValueError:
                pass  # empty corpus

    # Combine: binary + tfidf
    total_dim = binary_dim + tfidf_dim
    result = {}
    for t in tconst_list:
        binary_part = binary_vectors.get(t, np.zeros(binary_dim, dtype=np.float32))
        tfidf_part = tfidf_vectors.get(t, np.zeros(tfidf_dim, dtype=np.float32)) if tfidf_dim > 0 else np.array([], dtype=np.float32)
        combined = np.concatenate([binary_part, tfidf_part])
        result[t] = combined

    feature_names = canonical_list + wd_qids + [f"wd_tfidf_{i}" for i in range(tfidf_dim)]
    log.info("Genre vectors: %d titles, %d dimensions (canonical=%d, wikidata_qid=%d, tfidf=%d)",
             len(result), total_dim, len(canonical_list), len(wd_qids), tfidf_dim)
    return result, feature_names


# ── Keyword TF-IDF ──────────────────────────────────────

def _build_keyword_vectors(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], int]:
    """Build TF-IDF keyword vectors for all enriched titles.

    Returns: (tconst→vector mapping, vector_dim)
    """
    rows = conn.execute("""
        SELECT tk.tconst, GROUP_CONCAT(tk.keyword, ' ')
        FROM title_keywords tk
        GROUP BY tk.tconst
    """).fetchall()

    if not rows:
        log.warning("No keywords found; keyword vectors will be empty.")
        return {}, 0

    tconsts = [r[0] for r in rows]
    corpus = [r[1] or "" for r in rows]

    vectorizer = TfidfVectorizer(
        max_features=KEYWORD_TF_IDF_MAX_FEATURES,
        stop_words="english",
        ngram_range=(1, 2),
        min_df=2,
        max_df=0.8,
    )
    try:
        tfidf_matrix = vectorizer.fit_transform(corpus)
    except ValueError:
        log.warning("TF-IDF fitting failed (insufficient keyword data).")
        return {}, 0

    dim = tfidf_matrix.shape[1]
    result = {}
    for i, t in enumerate(tconsts):
        result[t] = tfidf_matrix[i].toarray().flatten().astype(np.float32)

    log.info("Keyword vectors: %d titles, %d dimensions (top-%d features)",
             len(result), dim, KEYWORD_TF_IDF_MAX_FEATURES)

    # Analysis: top keywords
    feature_names = vectorizer.get_feature_names_out()
    idf = vectorizer.idf_
    top_idx = np.argsort(idf)[:20]
    log.info("Top-20 most common keywords: %s",
             ", ".join(feature_names[i] for i in top_idx))

    return result, dim


# ── Text Embeddings ─────────────────────────────────────

def _build_text_embeddings(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], int]:
    """Build sentence-transformer embeddings from overview + tagline.

    Uses all-MiniLM-L6-v2 (384-dim, ~80 MB model).
    Returns: (tconst→embedding mapping, embedding_dim)
    """
    from sentence_transformers import SentenceTransformer

    rows = conn.execute("""
        SELECT te.tconst, te.overview, te.tagline, t.primaryTitle, t.genres
        FROM title_enrichment te
        JOIN titles t ON t.tconst = te.tconst
        WHERE te.overview IS NOT NULL AND te.overview != ''
    """).fetchall()

    if not rows:
        log.warning("No overviews found; text embeddings will be empty.")
        return {}, 384

    tconsts = [r[0] for r in rows]
    # Build rich text: title + tagline + overview + genres for better embeddings
    texts = []
    for r in rows:
        parts = []
        if r[3]:
            parts.append(r[3])  # primaryTitle
        if r[2]:
            parts.append(r[2])  # tagline
        if r[1]:
            parts.append(r[1])  # overview
        if r[4]:
            parts.append(f"Genres: {r[4]}")
        texts.append(". ".join(parts))

    log.info("Loading sentence-transformer model '%s'...", SENTENCE_MODEL_NAME)
    model = SentenceTransformer(SENTENCE_MODEL_NAME)

    log.info("Encoding %d texts...", len(texts))
    embeddings = model.encode(
        texts,
        batch_size=64,
        show_progress_bar=True,
        normalize_embeddings=True,
    )

    dim = embeddings.shape[1]
    result = {}
    for i, t in enumerate(tconsts):
        result[t] = embeddings[i].astype(np.float32)

    log.info("Text embeddings: %d titles, %d dimensions", len(result), dim)

    # Analysis: check embedding quality (sample cosine similarities)
    if len(result) >= 3:
        sample_keys = list(result.keys())[:3]
        for i in range(len(sample_keys)):
            for j in range(i + 1, len(sample_keys)):
                sim = float(np.dot(result[sample_keys[i]], result[sample_keys[j]]))
                log.info("  Sample similarity %s ↔ %s: %.3f", sample_keys[i], sample_keys[j], sim)

    return result, dim


# ── Metadata Vector ─────────────────────────────────────

def _build_metadata_vectors(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], int]:
    """Build metadata feature vectors

    Features:
      - decade buckets (1900-2020s, 13 dims)
      - runtime buckets (<60, 60-89, 90-119, 120-149, 150-179, 180+, 6 dims)
      - original_language one-hot (top-20 languages, 20 dims)
      - origin_country one-hot (top-20 countries, 20 dims)
      - has_collection flag (1 dim)
      - composite_rating bucket (0-2, 2-4, 4-6, 6-8, 8-10, 5 dims)

    Total: 65 dimensions.
    Returns: (tconst→vector mapping, vector_dim)
    """
    # Same quality pool as genre builder — not all 11M+ titles
    rows = conn.execute("""
        SELECT
            t.tconst, t.startYear, t.runtimeMinutes,
            te.original_language, te.origin_country,
            te.collection_id, te.composite_rating
        FROM titles t
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        WHERE (t.startYear IS NOT NULL OR t.runtimeMinutes IS NOT NULL)
          AND (
            t.isWatched = 1
            OR te.tconst IS NOT NULL
            OR (
              t.titleType IN ('movie', 'tvMovie', 'tvMiniSeries', 'tvSeries')
              AND EXISTS (
                SELECT 1 FROM ratings r
                WHERE r.tconst = t.tconst
                  AND r.averageRating >= 5.0
                  AND r.numVotes >= 500
              )
            )
          )
    """).fetchall()
    log.info("Metadata builder: processing %d titles (quality pool)", len(rows))

    if not rows:
        return {}, 65

    # Determine top languages and countries
    lang_counts: dict[str, int] = {}
    country_counts: dict[str, int] = {}
    for r in rows:
        lang = r[3]
        if lang:
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
        countries_raw = r[4]
        if countries_raw:
            try:
                for c in json.loads(countries_raw):
                    country_counts[c] = country_counts.get(c, 0) + 1
            except (json.JSONDecodeError, TypeError):
                pass

    top_langs = sorted(lang_counts, key=lang_counts.get, reverse=True)[:20]
    top_countries = sorted(country_counts, key=country_counts.get, reverse=True)[:20]
    lang_idx = {l: i for i, l in enumerate(top_langs)}
    country_idx = {c: i for i, c in enumerate(top_countries)}

    DECADE_BINS = list(range(1900, 2030, 10))  # 13 bins
    RUNTIME_BINS = [0, 60, 90, 120, 150, 180, 999]  # 6 bins
    RATING_BINS = [0, 2, 4, 6, 8, 10]  # 5 bins

    dim = len(DECADE_BINS) + (len(RUNTIME_BINS) - 1) + len(top_langs) + len(top_countries) + 1 + (len(RATING_BINS) - 1)

    result = {}
    for r in rows:
        vec = np.zeros(dim, dtype=np.float32)
        offset = 0

        # Decade buckets
        year = r[1]
        if year:
            for i, d in enumerate(DECADE_BINS):
                if year >= d and (i == len(DECADE_BINS) - 1 or year < DECADE_BINS[i + 1]):
                    vec[offset + i] = 1.0
                    break
        offset += len(DECADE_BINS)

        # Runtime buckets
        runtime = r[2]
        if runtime and runtime > 0:
            for i in range(len(RUNTIME_BINS) - 1):
                if RUNTIME_BINS[i] <= runtime < RUNTIME_BINS[i + 1]:
                    vec[offset + i] = 1.0
                    break
        offset += len(RUNTIME_BINS) - 1

        # Language
        lang = r[3]
        if lang and lang in lang_idx:
            vec[offset + lang_idx[lang]] = 1.0
        offset += len(top_langs)

        # Country
        countries_raw = r[4]
        if countries_raw:
            try:
                for c in json.loads(countries_raw):
                    if c in country_idx:
                        vec[offset + country_idx[c]] = 1.0
            except (json.JSONDecodeError, TypeError):
                pass
        offset += len(top_countries)

        # Collection flag
        if r[5]:
            vec[offset] = 1.0
        offset += 1

        # Rating bucket
        rating = r[6]
        if rating is not None:
            for i in range(len(RATING_BINS) - 1):
                if RATING_BINS[i] <= rating < RATING_BINS[i + 1]:
                    vec[offset + i] = 1.0
                    break
        offset += len(RATING_BINS) - 1

        result[r[0]] = vec

    log.info("Metadata vectors: %d titles, %d dimensions", len(result), dim)
    log.info("  Top languages: %s", ", ".join(f"{l}({lang_counts[l]})" for l in top_langs[:10]))
    log.info("  Top countries: %s", ", ".join(f"{c}({country_counts[c]})" for c in top_countries[:10]))

    return result, dim


# ── Person Set ──────────────────────────────────────────

def _build_person_sets(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Extract top-5 principals per title (ordered by importance).

    Scoped to the same quality pool as genre/metadata builders.
    Returns: tconst → list of nconsts
    """
    rows = conn.execute("""
        SELECT p.tconst, p.nconst
        FROM principals p
        JOIN titles t ON t.tconst = p.tconst
        WHERE p.ordering <= 5
          AND (
            t.isWatched = 1
            OR EXISTS (SELECT 1 FROM title_enrichment te WHERE te.tconst = t.tconst)
            OR (
              t.titleType IN ('movie', 'tvMovie', 'tvMiniSeries', 'tvSeries')
              AND EXISTS (
                SELECT 1 FROM ratings r
                WHERE r.tconst = t.tconst
                  AND r.averageRating >= 5.0
                  AND r.numVotes >= 500
              )
            )
          )
        ORDER BY p.tconst, p.ordering
    """).fetchall()

    result: dict[str, list[str]] = {}
    for r in rows:
        t = r[0]
        if t not in result:
            result[t] = []
        if len(result[t]) < 5:
            result[t].append(r[1])

    log.info("Person sets: %d titles", len(result))
    return result


# ── Data Quality Analysis ───────────────────────────────

def analyze_data_quality(conn: sqlite3.Connection):
    """Run data quality checks and report statistics."""
    log.info("=" * 60)
    log.info("DATA QUALITY ANALYSIS")
    log.info("=" * 60)

    # Count enriched titles
    enriched = conn.execute("SELECT COUNT(*) FROM title_enrichment").fetchone()[0]
    watched = conn.execute("SELECT COUNT(*) FROM titles WHERE isWatched = 1").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0]

    log.info("Title coverage:")
    log.info("  Total titles in DB: %s", f"{total:,}")
    log.info("  Watched titles: %s", f"{watched:,}")
    log.info("  Enriched titles: %s", f"{enriched:,}")
    log.info("  Coverage (enriched/watched): %.1f%%",
             (enriched / watched * 100) if watched > 0 else 0)

    # Enrichment completeness
    overview_count = conn.execute(
        "SELECT COUNT(*) FROM title_enrichment WHERE overview IS NOT NULL AND overview != ''"
    ).fetchone()[0]
    keywords_titles = conn.execute(
        "SELECT COUNT(DISTINCT tconst) FROM title_keywords"
    ).fetchone()[0]
    wd_genres_titles = conn.execute(
        "SELECT COUNT(DISTINCT tconst) FROM title_wikidata_genres"
    ).fetchone()[0] if _table_exists(conn, "title_wikidata_genres") else 0

    log.info("\nEnrichment completeness (of %d enriched):", enriched)
    log.info("  With overview: %d (%.1f%%)", overview_count,
             (overview_count / enriched * 100) if enriched > 0 else 0)
    log.info("  With keywords: %d (%.1f%%)", keywords_titles,
             (keywords_titles / enriched * 100) if enriched > 0 else 0)
    log.info("  With Wikidata genres: %d (%.1f%%)", wd_genres_titles,
             (wd_genres_titles / enriched * 100) if enriched > 0 else 0)

    # Keyword statistics
    total_kws = conn.execute("SELECT COUNT(*) FROM title_keywords").fetchone()[0]
    unique_kws = conn.execute("SELECT COUNT(DISTINCT keyword) FROM title_keywords").fetchone()[0]
    log.info("\nKeyword statistics:")
    log.info("  Total keyword assignments: %s", f"{total_kws:,}")
    log.info("  Unique keywords: %s", f"{unique_kws:,}")
    if keywords_titles > 0:
        log.info("  Avg keywords per title: %.1f", total_kws / keywords_titles)

    # Genre distribution
    log.info("\nIMDb genre distribution (top 10):")
    genre_rows = conn.execute("""
        SELECT value AS genre, COUNT(*) AS cnt
        FROM titles, json_each('["' || REPLACE(genres, ',', '","') || '"]')
        WHERE isWatched = 1 AND genres IS NOT NULL AND genres != ''
        GROUP BY value ORDER BY cnt DESC LIMIT 10
    """).fetchall()
    for r in genre_rows:
        log.info("  %s: %d", r[0], r[1])

    # Feature coverage
    if _table_exists(conn, "title_features"):
        feat_count = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        log.info("\nFeature table:")
        log.info("  Titles with features: %d", feat_count)

        # Check completeness of individual vectors
        for col in ["genre_vector", "keyword_vector", "text_embedding", "metadata_vector", "person_set"]:
            non_null = conn.execute(
                f"SELECT COUNT(*) FROM title_features WHERE {col} IS NOT NULL"
            ).fetchone()[0]
            log.info("  %s: %d (%.1f%%)", col, non_null,
                     (non_null / feat_count * 100) if feat_count > 0 else 0)

    log.info("=" * 60)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()[0] > 0


# ── Main build pipeline ────────────────────────────────

def build_all_features(conn: sqlite3.Connection, force: bool = False):
    """Build all feature vectors and store them in title_features.

    If force=False, only processes titles not already in title_features.
    """
    _ensure_schema(conn)

    if force:
        log.info("Force mode: clearing all existing features...")
        conn.execute("DELETE FROM title_features")
        conn.commit()

    existing = set()
    if not force:
        existing = {r[0] for r in conn.execute("SELECT tconst FROM title_features").fetchall()}
        if existing:
            log.info("Skipping %d titles already in title_features (use --force to rebuild).", len(existing))

    t0 = time.time()

    # ── 1. Genre vectors ──
    log.info("─" * 50)
    log.info("Building genre vectors...")
    genre_vectors, genre_names = _build_genre_vectors(conn)

    # ── 2. Keyword TF-IDF ──
    log.info("─" * 50)
    log.info("Building keyword TF-IDF vectors...")
    keyword_vectors, kw_dim = _build_keyword_vectors(conn)

    # ── 3. Text embeddings ──
    log.info("─" * 50)
    log.info("Building text embeddings...")
    text_embeddings, text_dim = _build_text_embeddings(conn)

    # ── 4. Metadata vectors ──
    log.info("─" * 50)
    log.info("Building metadata vectors...")
    metadata_vectors, meta_dim = _build_metadata_vectors(conn)

    # ── 5. Person sets ──
    log.info("─" * 50)
    log.info("Building person sets...")
    person_sets = _build_person_sets(conn)

    # ── Merge and store ──
    log.info("─" * 50)
    log.info("Storing feature vectors...")

    # Collect all tconsts with at least one feature
    all_tconsts = set()
    all_tconsts.update(genre_vectors.keys())
    all_tconsts.update(keyword_vectors.keys())
    all_tconsts.update(text_embeddings.keys())
    all_tconsts.update(metadata_vectors.keys())
    all_tconsts.update(person_sets.keys())

    if not force:
        all_tconsts -= existing

    if not all_tconsts:
        log.info("No new features to store.")
        return

    # Determine default zero vectors
    genre_dim = len(genre_names) if genre_names else 0
    zero_genre = np.zeros(genre_dim, dtype=np.float32) if genre_dim > 0 else None
    zero_kw = np.zeros(kw_dim, dtype=np.float32) if kw_dim > 0 else None
    zero_text = np.zeros(text_dim, dtype=np.float32) if text_dim > 0 else None
    zero_meta = np.zeros(meta_dim, dtype=np.float32) if meta_dim > 0 else None

    now = datetime.now(timezone.utc).isoformat()
    batch = []
    for t in all_tconsts:
        gv = genre_vectors.get(t)
        kv = keyword_vectors.get(t)
        te = text_embeddings.get(t)
        mv = metadata_vectors.get(t)
        ps = person_sets.get(t)

        batch.append((
            t,
            _to_blob(gv) if gv is not None else (_to_blob(zero_genre) if zero_genre is not None else None),
            _to_blob(kv) if kv is not None else (_to_blob(zero_kw) if zero_kw is not None else None),
            _to_blob(te) if te is not None else (_to_blob(zero_text) if zero_text is not None else None),
            _to_blob(mv) if mv is not None else (_to_blob(zero_meta) if zero_meta is not None else None),
            json.dumps(ps) if ps else None,
            now,
        ))

    conn.executemany("""
        INSERT OR REPLACE INTO title_features
            (tconst, genre_vector, keyword_vector, text_embedding, metadata_vector, person_set, built_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, batch)
    conn.commit()

    elapsed = time.time() - t0
    log.info("Stored features for %d titles in %.1fs", len(batch), elapsed)

    # Post-build validation
    _validate_features(conn, genre_dim, kw_dim, text_dim, meta_dim)


def _validate_features(conn: sqlite3.Connection, genre_dim: int, kw_dim: int,
                        text_dim: int, meta_dim: int):
    """Validate stored features for consistency."""
    log.info("─" * 50)
    log.info("VALIDATION")

    count = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
    log.info("Total features stored: %d", count)

    # Sample check: verify vector dimensions
    sample = conn.execute(
        "SELECT tconst, genre_vector, keyword_vector, text_embedding, metadata_vector FROM title_features LIMIT 5"
    ).fetchall()

    issues = 0
    for r in sample:
        tconst = r[0]
        for col_name, blob, expected_dim in [
            ("genre_vector", r[1], genre_dim),
            ("keyword_vector", r[2], kw_dim),
            ("text_embedding", r[3], text_dim),
            ("metadata_vector", r[4], meta_dim),
        ]:
            if blob is None and expected_dim > 0:
                continue  # NULL is OK if no data available
            if blob is not None:
                actual_dim = len(blob) // 4  # float32 = 4 bytes
                if actual_dim != expected_dim and expected_dim > 0:
                    log.warning("  MISMATCH %s.%s: expected dim=%d, got=%d",
                                tconst, col_name, expected_dim, actual_dim)
                    issues += 1

    if issues == 0:
        log.info("All sampled vectors pass dimension checks ✓")
    else:
        log.warning("%d dimension mismatches detected!", issues)

    # Coverage report
    for col in ["genre_vector", "keyword_vector", "text_embedding", "metadata_vector", "person_set"]:
        non_null = conn.execute(
            f"SELECT COUNT(*) FROM title_features WHERE {col} IS NOT NULL"
        ).fetchone()[0]
        pct = (non_null / count * 100) if count > 0 else 0
        status = "✓" if pct >= 50 else "⚠"
        log.info("  %s %s coverage: %d/%d (%.1f%%)", status, col, non_null, count, pct)


def print_stats(conn: sqlite3.Connection):
    """Print feature coverage statistics."""
    _ensure_schema(conn)
    count = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
    if count == 0:
        log.info("No features built yet. Run: python 06_build_features.py")
        return

    log.info("Feature table: %d titles", count)
    for col in ["genre_vector", "keyword_vector", "text_embedding", "metadata_vector", "person_set"]:
        non_null = conn.execute(
            f"SELECT COUNT(*) FROM title_features WHERE {col} IS NOT NULL"
        ).fetchone()[0]
        log.info("  %s: %d/%d (%.1f%%)", col, non_null, count,
                 (non_null / count * 100) if count > 0 else 0)

    latest = conn.execute("SELECT MAX(built_at) FROM title_features").fetchone()[0]
    log.info("  Last built: %s", latest)


# ── CLI ─────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Build ML feature vectors for the recommendation engine."
    )
    parser.add_argument("--force", action="store_true",
                        help="Rebuild all features (ignore existing)")
    parser.add_argument("--stats", action="store_true",
                        help="Show feature coverage statistics")
    parser.add_argument("--analyze", action="store_true",
                        help="Run data quality analysis")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")

    try:
        if args.stats:
            print_stats(conn)
        elif args.analyze:
            analyze_data_quality(conn)
        else:
            build_all_features(conn, force=args.force)
    finally:
        conn.close()


if __name__ == "__main__":
    main()

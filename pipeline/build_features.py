#!/usr/bin/env python3
"""
build_features.py – Offline feature-extraction pipeline for the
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
    python pipeline/build_features.py                # build all (fails
                                                       # closed unless the
                                                       # active store's
                                                       # manifest is
                                                       # COMPLETE and
                                                       # contract-matching
                                                       # — see
                                                       # pipeline/feature_manifest.py)
    python pipeline/build_features.py --force         # RETIRED (R4-2A):
                                                       # always raises —
                                                       # see FeatureStoreCompatibilityError
    python pipeline/build_features.py --stats        # report coverage
    python pipeline/build_features.py --analyze      # data-quality analysis
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import (
    AWARD_CEREMONY_NAMES,
    DB_PATH,
    GENRE_ALIAS,
    IMDB_GENRES,
    KEYWORD_TF_IDF_MAX_FEATURES,
    METADATA_DECADE_BINS,
    METADATA_RATING_BINS,
    METADATA_RUNTIME_BINS,
    MOOD_KEYWORD_GROUPS,
    SENTENCE_MODEL_NAME,
    SENTENCE_MODEL_REVISION,
    TEXT_NORMALIZE_EMBEDDINGS,
)
from db_migrations import apply_migrations
from pipeline.feature_contract import build_current_contract_manifest
from pipeline.feature_manifest import (
    FeatureStoreCompatibilityError,
    check_build_compatibility,
)
from pipeline.quality_pool import QUALITY_POOL_WHERE

# ── Logging ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ── Helpers ──────────────────────────────────────────────

def _ensure_schema(conn: sqlite3.Connection):
    """Create the title_features table if it doesn't exist, and apply any
    pending migrations (mood_vector/quality_vector/nn_embedding/watch2vec
    columns, feature_metadata, etc.) so this script is self-sufficient even
    if server.py has never been started on this database."""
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
    apply_migrations(conn)


def _to_blob(arr: np.ndarray) -> bytes:
    """Serialize a numpy array to bytes."""
    return arr.astype(np.float32).tobytes()


def _from_blob(blob: bytes | None, dim: int) -> np.ndarray | None:
    """Deserialize a numpy array from bytes."""
    if blob is None:
        return None
    return np.frombuffer(blob, dtype=np.float32).reshape(-1)[:dim]


# ── Feature metadata persistence (TF-IDF vocab, index maps, ...) ──
#
# Column index `i` in a stored vector must mean the same term/QID/component
# on every run, or cosine similarity silently compares unrelated dimensions
# between titles vectorized on different runs. These helpers persist the
# fitted vocabulary/index mapping in `feature_metadata` so incremental runs
# reuse it instead of refitting against whatever the corpus looks like today.

def _load_feature_metadata(conn: sqlite3.Connection, key: str):
    """Load a JSON-serialized value from feature_metadata, or None if absent."""
    try:
        row = conn.execute(
            "SELECT value FROM feature_metadata WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return None


def _save_feature_metadata(conn: sqlite3.Connection, key: str, value) -> None:
    """Persist a JSON-serializable value to feature_metadata (upsert)."""
    conn.execute(
        "INSERT OR REPLACE INTO feature_metadata (key, value) VALUES (?, ?)",
        (key, json.dumps(value)),
    )
    conn.commit()


def _get_or_fit_tfidf(
    conn: sqlite3.Connection,
    metadata_key: str,
    corpus: list[str],
    *,
    force: bool,
    fit_kwargs: dict,
    reuse_kwargs: dict,
):
    """Fit a TfidfVectorizer, reusing a persisted vocabulary across runs.

    On the first run (or --force), fits normally and persists
    `vectorizer.vocabulary_` under `metadata_key`. On later incremental
    runs, reuses that vocabulary (via TfidfVectorizer(vocabulary=...)) so
    column indices stay stable — new terms outside the persisted vocabulary
    are simply not counted until the next --force rebuild refits it.

    Returns (matrix, vectorizer), or (None, None) if fitting fails.
    """
    persisted_vocab = None if force else _load_feature_metadata(conn, metadata_key)

    if persisted_vocab is not None:
        vectorizer = TfidfVectorizer(vocabulary=persisted_vocab, **reuse_kwargs)
    else:
        vectorizer = TfidfVectorizer(**fit_kwargs)

    try:
        matrix = vectorizer.fit_transform(corpus)
    except ValueError:
        return None, None

    if persisted_vocab is None:
        vocab = {term: int(idx) for term, idx in vectorizer.vocabulary_.items()}
        _save_feature_metadata(conn, metadata_key, vocab)

    return matrix, vectorizer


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


def _build_genre_vectors(
    conn: sqlite3.Connection, force: bool = False,
    *,
    contract=None,
) -> tuple[dict[str, np.ndarray], list[str]]:
    """Build multi-resolution genre vectors for all enriched titles.

    Resolution layers:
      1. Canonical binary vector (from IMDb genres via GENRE_ALIAS)
      2. Wikidata QID binary features (sub-genre granularity)
      3. Wikidata genre label TF-IDF (captures semantic similarity)

    `contract` (R4-2B.2, a `pipeline.feature_contract.GenreEncoderContract`
    from a DISCOVER-FRESH call): when supplied, canonical/QID/TF-IDF
    vocabularies come ONLY from the frozen contract — no
    feature_metadata read, no persistence, no coordinate refit or
    append. This is the path a future shadow build (R4-2C) uses so its
    coordinates are governed by exactly one authority (the contract),
    not independently re-derived here. Default (`contract=None`)
    preserves the exact legacy behavior (persisted-index reuse,
    fit-and-save-if-absent) unchanged for every existing caller,
    including build_all_features's own gate-protected call below.

    Returns: (tconst→vector mapping, feature_names list)
    """
    if contract is not None:
        canonical_list = list(contract.canonical_vocab)
        canonical_idx = {g: i for i, g in enumerate(canonical_list)}
        wd_qids = list(contract.wd_qid_vocab)
        wd_qid_idx = {q: len(canonical_list) + i for i, q in enumerate(wd_qids)}
        binary_dim = len(canonical_list) + len(wd_qids)
    else:
        canonical_list = _build_canonical_genre_list(conn)
        canonical_idx = {g: i for i, g in enumerate(canonical_list)}

        # Collect all Wikidata QIDs present
        wd_qids_seen = []
        try:
            wd_qids_seen = [r[0] for r in conn.execute(
                "SELECT DISTINCT genre_qid FROM title_wikidata_genres ORDER BY genre_qid"
            ).fetchall()]
        except sqlite3.OperationalError:
            pass

        # Reuse the persisted QID → local-index mapping so a QID's column
        # position never shifts between runs; only append genuinely new QIDs.
        persisted_qid_idx = None if force else _load_feature_metadata(conn, "genre_wd_qid_idx")
        if persisted_qid_idx is not None:
            local_qid_idx = persisted_qid_idx
            next_local_idx = max(local_qid_idx.values(), default=-1) + 1
            for q in wd_qids_seen:
                if q not in local_qid_idx:
                    local_qid_idx[q] = next_local_idx
                    next_local_idx += 1
        else:
            local_qid_idx = {q: i for i, q in enumerate(wd_qids_seen)}
        _save_feature_metadata(conn, "genre_wd_qid_idx", local_qid_idx)

        wd_qids = sorted(local_qid_idx, key=lambda q: local_qid_idx[q])
        wd_qid_idx = {q: len(canonical_list) + local_qid_idx[q] for q in wd_qids}

        binary_dim = len(canonical_list) + len(wd_qids)

    # Gather titles from the RECOMMENDATION POOL:
    #   1. All watched / enriched titles (always)
    #   2. Quality unwatched candidates: movies with rating ≥ 5, votes ≥ 500
    # This ~20-50K subset keeps the DB small while providing great recommendations.
    # QUALITY_POOL_WHERE (pipeline/quality_pool.py, R4-2B.2) is the single
    # shared source for this fragment — pipeline/feature_contract.py's
    # read-only discovery functions filter on the byte-identical text, so
    # the two can never independently drift apart from each other.
    rows = conn.execute(f"""
        SELECT t.tconst, t.genres
        FROM titles t
        WHERE t.genres IS NOT NULL AND t.genres != ''
          AND {QUALITY_POOL_WHERE}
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

    # TMDB and Wikidata genres also feed the *canonical* dimensions (not
    # just their own separate QID/TF-IDF layers below) via genre_mapping's
    # source->canonical crosswalk. A source label can map to more than one
    # canonical genre (e.g. Wikidata's "war comedy film" -> War and Comedy).
    tmdb_canonical_map: dict[str, list[str]] = {}
    wd_canonical_map: dict[str, list[str]] = {}
    try:
        for r in conn.execute(
            "SELECT source, source_id, source_label, canonical_name FROM genre_mapping "
            "WHERE source IN ('tmdb', 'wikidata')"
        ).fetchall():
            if r[0] == "tmdb":
                tmdb_canonical_map.setdefault(r[2], []).append(r[3])
            else:
                wd_canonical_map.setdefault(r[1], []).append(r[3])
    except sqlite3.OperationalError:
        pass

    if tmdb_canonical_map:
        try:
            tmdb_rows = conn.execute(
                "SELECT tconst, tmdb_genres FROM title_enrichment WHERE tmdb_genres IS NOT NULL"
            ).fetchall()
            for r in tmdb_rows:
                if r[0] not in binary_vectors or not r[1]:
                    continue
                try:
                    names = json.loads(r[1])
                except (json.JSONDecodeError, TypeError):
                    continue
                for name in names:
                    for canon in tmdb_canonical_map.get(name, []):
                        if canon in canonical_idx:
                            binary_vectors[r[0]][canonical_idx[canon]] = 1.0
        except sqlite3.OperationalError:
            pass

    # Add Wikidata QID features (granular layer) and canonical-layer bits
    # in the same pass, keyed off the same title_wikidata_genres rows.
    if wd_qids or wd_canonical_map:
        try:
            wd_rows = conn.execute(
                "SELECT tconst, genre_qid FROM title_wikidata_genres"
            ).fetchall()
            for r in wd_rows:
                if r[0] not in binary_vectors:
                    continue
                if r[1] in wd_qid_idx:
                    binary_vectors[r[0]][wd_qid_idx[r[1]]] = 1.0
                for canon in wd_canonical_map.get(r[1], []):
                    if canon in canonical_idx:
                        binary_vectors[r[0]][canonical_idx[canon]] = 1.0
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
            if contract is not None:
                # Frozen-contract path: vocabulary comes only from the
                # contract, never fit or persisted here.
                # make_vectorizer() itself fails closed (raises) for an
                # unresolved (SOURCE_ABSENT/NEEDS_FIT) contract rather
                # than silently treating it as 0-width — the same
                # protection keyword/mood get below.
                vectorizer = contract.wd_tfidf.make_vectorizer()
                tfidf_matrix = vectorizer.fit_transform(corpus) if vectorizer is not None else None
            else:
                tfidf_matrix, _ = _get_or_fit_tfidf(
                    conn, "genre_wd_label_tfidf_vocab", corpus, force=force,
                    fit_kwargs=dict(max_features=50, stop_words="english", min_df=3),
                    reuse_kwargs=dict(stop_words="english"),
                )
            if tfidf_matrix is not None:
                tfidf_dim = tfidf_matrix.shape[1]
                for i, t in enumerate(ordered_tconsts):
                    tfidf_vectors[t] = tfidf_matrix[i].toarray().flatten().astype(np.float32)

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

def _build_keyword_vectors(
    conn: sqlite3.Connection, force: bool = False,
    *,
    contract=None,
) -> tuple[dict[str, np.ndarray], int]:
    """Build TF-IDF keyword vectors for all enriched titles.

    `contract` (R4-2B.3, a `pipeline.feature_contract.TfidfDiscoveryResult`
    from a DISCOVER-FRESH `discover_keyword_tfidf_fit()` call): when
    supplied, the vocabulary and transform parameters come ONLY from
    the frozen contract — no feature_metadata read, no fit-and-persist,
    no coordinate refit. FITTED reconstructs (never re-discovers) the
    vectorizer via `contract.make_vectorizer()`; EMPTY/UNFITTABLE
    produce the same "no TF-IDF data" empty result the legacy path
    already returns for those cases; SOURCE_ABSENT/NEEDS_FIT are
    unresolved states a caller must not pass through to this function
    at all (the compatibility gate rejects them before any writer
    runs — see build_all_features). Default (`contract=None`) preserves
    the exact legacy fit-and-persist-if-absent behavior unchanged.

    Returns: (tconst→vector mapping, vector_dim)
    """
    rows = conn.execute("""
        SELECT tk.tconst, GROUP_CONCAT(tk.keyword, '|')
        FROM title_keywords tk
        GROUP BY tk.tconst
    """).fetchall()

    if not rows:
        log.warning("No keywords found; keyword vectors will be empty.")
        return {}, 0

    tconsts = [r[0] for r in rows]
    # Split on '|' and rejoin with spaces — preserves multi-word keywords
    # as individual tokens for TF-IDF (e.g., "science fiction" stays intact)
    corpus = []
    for r in rows:
        raw = r[1] or ""
        keywords = [kw.strip().replace(" ", "_") for kw in raw.split("|") if kw.strip()]
        corpus.append(" ".join(keywords))

    if contract is not None:
        vectorizer = contract.make_vectorizer()
        tfidf_matrix = vectorizer.fit_transform(corpus) if vectorizer is not None else None
    else:
        tfidf_matrix, vectorizer = _get_or_fit_tfidf(
            conn, "keyword_tfidf_vocab", corpus, force=force,
            fit_kwargs=dict(
                max_features=KEYWORD_TF_IDF_MAX_FEATURES,
                stop_words="english",
                ngram_range=(1, 2),
                min_df=2,
                max_df=0.8,
            ),
            reuse_kwargs=dict(stop_words="english", ngram_range=(1, 2)),
        )
    if tfidf_matrix is None:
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
        # Strip trailing periods to avoid ". ." artifacts
        cleaned = [p.rstrip(".").strip() for p in parts if p]
        texts.append(". ".join(cleaned) + "." if cleaned else "")

    log.info(
        "Loading sentence-transformer model '%s' (revision=%s)...",
        SENTENCE_MODEL_NAME, SENTENCE_MODEL_REVISION,
    )
    # R4-2B.2: pinned to an explicit revision (controller-authorized,
    # verified locally cached — no network fetch) rather than the bare
    # model name resolving to whatever `refs/main` currently points at.
    # See config.SENTENCE_MODEL_REVISION for the reproducibility
    # rationale; this does not claim the legacy title_features store
    # (built before this pin existed) used this exact revision.
    model = SentenceTransformer(SENTENCE_MODEL_NAME, revision=SENTENCE_MODEL_REVISION)

    log.info("Encoding %d texts...", len(texts))
    embeddings = model.encode(
        texts,
        batch_size=64,
        show_progress_bar=True,
        normalize_embeddings=TEXT_NORMALIZE_EMBEDDINGS,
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

def _build_metadata_vectors(
    conn: sqlite3.Connection, *, contract=None,
) -> tuple[dict[str, np.ndarray], int]:
    """Build metadata feature vectors

    Features:
      - decade buckets (1900-2020s, 13 dims)
      - runtime buckets (<60, 60-89, 90-119, 120-149, 150-179, 180+, 6 dims)
      - original_language one-hot (top-20 languages by default, live-ranked)
      - origin_country one-hot (top-20 countries by default, live-ranked)
      - has_collection flag (1 dim)
      - composite_rating bucket (0-2, 2-4, 4-6, 6-8, 8-10, 5 dims)

    Total: 65 dimensions by default (fewer if the live pool has fewer
    than 20 distinct languages/countries — R4-2B.1 finding).

    `contract` (R4-2B.2, a
    `pipeline.feature_contract.MetadataEncoderContract` from a
    DISCOVER-FRESH call): when supplied, the language/country
    one-hot vocabularies come ONLY from the frozen contract — no live
    frequency re-ranking. Default (`contract=None`) preserves the exact
    legacy live-rank-every-run behavior unchanged.
    """
    # Same quality pool as genre builder (QUALITY_POOL_WHERE,
    # pipeline/quality_pool.py, R4-2B.2 shared fragment) — not all 11M+
    # titles. The LEFT JOIN below is kept (needed for the SELECTed
    # enrichment columns); QUALITY_POOL_WHERE's own EXISTS-based
    # enrichment-membership test is equivalent to this query's previous
    # `te.tconst IS NOT NULL` shortcut given the same LEFT JOIN — using
    # the byte-identical shared text (rather than the equivalent-but-
    # differently-worded shortcut) is what makes this fragment reusable
    # verbatim by feature_contract.py's read-only discovery functions.
    rows = conn.execute(f"""
        SELECT
            t.tconst, t.startYear, t.runtimeMinutes,
            te.original_language, te.origin_country,
            te.collection_id, te.composite_rating
        FROM titles t
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        WHERE (t.startYear IS NOT NULL OR t.runtimeMinutes IS NOT NULL)
          AND {QUALITY_POOL_WHERE}
    """).fetchall()
    log.info("Metadata builder: processing %d titles (quality pool)", len(rows))

    if not rows:
        return {}, 65

    if contract is not None:
        top_langs = list(contract.languages)
        top_countries = list(contract.countries)
    else:
        # Determine top languages and countries by live frequency rank
        # (R4-2B.1 finding: no persistence, no deterministic tie-break —
        # unchanged here; the frozen-contract path above is the fix).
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

    # R4-2B.2: hoisted to config.py so feature_contract.py's
    # MetadataEncoderContract hashes the byte-identical bin
    # boundaries instead of an independently-typed copy.
    DECADE_BINS = METADATA_DECADE_BINS
    RUNTIME_BINS = METADATA_RUNTIME_BINS
    RATING_BINS = METADATA_RATING_BINS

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
    if contract is not None:
        log.info("  Top languages (frozen contract): %s", ", ".join(top_langs[:10]))
        log.info("  Top countries (frozen contract): %s", ", ".join(top_countries[:10]))
    else:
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


# ── Mood Vector ─────────────────────────────────────────

_MOOD_SUFFIX_RE_CACHE: dict[str, re.Pattern] = {}


def _mood_keyword_matches(keyword: str, text: str) -> bool:
    """True if `keyword` appears in `text` as a whole word, optionally
    followed by a common English inflectional suffix (deaths, murderer,
    hopeful, demonic, ...).

    Plain substring matching (`keyword in text`) used to accept any
    coincidental occurrence — confirmed live on real DDD trigger topics:
    the "funny" keyword "wit" matched inside "without" and "with",
    misclassifying "Does someone leave without saying goodbye" and "Is
    someone abused with a belt" as funny. Also confirmed on real TMDB
    keywords: "love" inside "black gloves", "tension" inside "extension
    ladder". Requiring a leading word boundary plus only a whitelisted
    suffix (not arbitrary trailing letters) rejects those while still
    matching genuine inflected forms.
    """
    pattern = _MOOD_SUFFIX_RE_CACHE.get(keyword)
    if pattern is None:
        pattern = re.compile(
            r"\b" + re.escape(keyword)
            + r"(s|es|ed|er|ers|ing|ic|ist|ism|ful|less|ness|ity|al|ive)?\b"
        )
        _MOOD_SUFFIX_RE_CACHE[keyword] = pattern
    return pattern.search(text) is not None


def _build_mood_vectors(
    conn: sqlite3.Connection, force: bool = False,
    *,
    contract=None,
) -> tuple[dict[str, np.ndarray], int]:
    """Build mood vectors (~204d) from DDD triggers + mood keyword groups.

    Structure: [7 mood group scores | 28 genre×mood cross-terms | 169 mood-keyword TF-IDF]

    `contract` (R4-2B.3, a `pipeline.feature_contract.TfidfDiscoveryResult`
    from a DISCOVER-FRESH `discover_mood_tfidf_fit()` call): governs ONLY
    the TF-IDF tail — the mood-group scores and genre×mood cross-terms
    (MOOD_KEYWORD_GROUPS order, IMDB_GENRES order, matcher semantics)
    are unchanged either way, per the controller's explicit instruction
    not to redesign mood's non-TF-IDF semantics. When supplied, no
    feature_metadata read/write for the TF-IDF vocabulary, no refit.
    Default (`contract=None`) preserves exact legacy behavior.
    """
    mood_groups = list(MOOD_KEYWORD_GROUPS.keys())  # 7 groups
    n_moods = len(mood_groups)
    n_genres = len(IMDB_GENRES)  # 28

    # Map trigger topics to mood groups
    trigger_mood_map: dict[str, str] = {}
    for mood, keywords in MOOD_KEYWORD_GROUPS.items():
        for kw in keywords:
            trigger_mood_map[kw.lower()] = mood

    # Load triggers
    trigger_data: dict[str, dict[str, float]] = {}  # tconst -> {mood: score}
    if _table_exists(conn, "title_triggers"):
        rows = conn.execute(
            "SELECT tconst, topic_name, result FROM title_triggers"
        ).fetchall()
        for r in rows:
            tconst = r["tconst"]
            topic = (r["topic_name"] or "").lower()
            result = r["result"]
            # Find mood group
            matched_mood = None
            for kw, mood in trigger_mood_map.items():
                if _mood_keyword_matches(kw, topic):
                    matched_mood = mood
                    break
            if matched_mood and result == "yes":
                if tconst not in trigger_data:
                    trigger_data[tconst] = {}
                trigger_data[tconst][matched_mood] = trigger_data[tconst].get(matched_mood, 0) + 1.0

    # Load mood keywords from title_keywords
    mood_kw_data: dict[str, list[str]] = {}
    if _table_exists(conn, "title_keywords"):
        rows = conn.execute("SELECT tconst, keyword FROM title_keywords").fetchall()
        for r in rows:
            tconst = r["tconst"]
            kw = (r["keyword"] or "").lower()
            for mood, keywords in MOOD_KEYWORD_GROUPS.items():
                if any(_mood_keyword_matches(mk.lower(), kw) for mk in keywords):
                    if tconst not in mood_kw_data:
                        mood_kw_data[tconst] = []
                    mood_kw_data[tconst].append(kw)

    # Build TF-IDF over mood keywords
    all_tconsts_with_mood = set(trigger_data.keys()) | set(mood_kw_data.keys())
    if not all_tconsts_with_mood:
        log.info("No mood data available (no triggers or mood keywords)")
        return {}, 0

    # Collect keyword texts for TF-IDF
    kw_texts: dict[str, str] = {}
    for t in all_tconsts_with_mood:
        kws = mood_kw_data.get(t, [])
        kw_texts[t] = " ".join(kws) if kws else ""

    # Build TF-IDF
    tconst_list = sorted(all_tconsts_with_mood)
    texts = [kw_texts.get(t, "") for t in tconst_list]

    tfidf_dim = 0
    tfidf_vectors: dict[str, np.ndarray] = {}
    if contract is not None:
        vectorizer = contract.make_vectorizer()
        tfidf_matrix = vectorizer.fit_transform(texts) if vectorizer is not None else None
        if tfidf_matrix is not None:
            tfidf_dim = tfidf_matrix.shape[1]
            for idx, t in enumerate(tconst_list):
                tfidf_vectors[t] = tfidf_matrix[idx].toarray().flatten().astype(np.float32)
    else:
        non_empty = [t for t in texts if t.strip()]
        if len(non_empty) > 5:
            tfidf_matrix, _ = _get_or_fit_tfidf(
                conn, "mood_tfidf_vocab", texts, force=force,
                fit_kwargs=dict(max_features=169, min_df=2),
                reuse_kwargs={},
            )
            if tfidf_matrix is not None:
                tfidf_dim = tfidf_matrix.shape[1]
                for idx, t in enumerate(tconst_list):
                    tfidf_vectors[t] = tfidf_matrix[idx].toarray().flatten().astype(np.float32)

    # Total dimension
    total_dim = n_moods + (n_genres * n_moods) + max(tfidf_dim, 0)
    if total_dim == 0:
        return {}, 0

    # Load genre data for cross-terms
    genre_data: dict[str, set[str]] = {}
    rows = conn.execute("SELECT tconst, genres FROM titles WHERE genres IS NOT NULL").fetchall()
    for r in rows:
        genre_data[r["tconst"]] = {g.strip() for g in r["genres"].split(",") if g.strip()}

    # Assemble vectors
    vectors: dict[str, np.ndarray] = {}
    for t in all_tconsts_with_mood:
        vec = np.zeros(total_dim, dtype=np.float32)

        # Part 1: Mood group scores (7d)
        moods = trigger_data.get(t, {})
        for i, mood in enumerate(mood_groups):
            vec[i] = moods.get(mood, 0.0)

        # Part 2: Genre × mood cross-terms (28 × 7 = 196d)
        title_genres = genre_data.get(t, set())
        offset = n_moods
        for gi, genre in enumerate(IMDB_GENRES):
            if genre in title_genres or GENRE_ALIAS.get(genre, genre) in title_genres:
                for mi, mood in enumerate(mood_groups):
                    if moods.get(mood, 0) > 0:
                        vec[offset + gi * n_moods + mi] = moods[mood]

        # Part 3: TF-IDF (up to 169d)
        tfidf_offset = n_moods + n_genres * n_moods
        if t in tfidf_vectors:
            tfidf_vec = tfidf_vectors[t]
            vec[tfidf_offset:tfidf_offset + len(tfidf_vec)] = tfidf_vec

        # L2 normalize
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec /= norm
        vectors[t] = vec

    log.info("Built mood vectors for %d titles (dim=%d)", len(vectors), total_dim)
    return vectors, total_dim


# ── Quality Vector ───────────────────────────────────────

def _build_quality_vectors(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], int]:
    """Build quality vectors (18d) from multi-source ratings + awards.

    Structure: [composite/10, imdb/10, log(imdb_votes), rt/100, metacritic/100,
                log(tmdb_votes), 5×award_win_flags, 5×nom_flags, has_awards, critical_consensus]
    """
    dim = 18
    vectors: dict[str, np.ndarray] = {}
    ceremony_names = AWARD_CEREMONY_NAMES

    # Load ratings
    rating_rows = conn.execute(
        """SELECT r.tconst, r.averageRating, r.numVotes
           FROM ratings r"""
    ).fetchall()
    ratings: dict[str, tuple[float, int]] = {}
    for r in rating_rows:
        ratings[r["tconst"]] = (r["averageRating"] or 0, r["numVotes"] or 0)

    # Load TMDB data
    tmdb_data: dict[str, tuple[float, int]] = {}
    if _table_exists(conn, "title_enrichment"):
        rows = conn.execute(
            "SELECT tconst, tmdb_vote_average, tmdb_vote_count FROM title_enrichment"
        ).fetchall()
        for r in rows:
            tmdb_data[r["tconst"]] = (r["tmdb_vote_average"] or 0, r["tmdb_vote_count"] or 0)

    # Load composite ratings
    composite: dict[str, float] = {}
    if _table_exists(conn, "title_enrichment"):
        try:
            rows = conn.execute(
                "SELECT tconst, composite_rating FROM title_enrichment WHERE composite_rating IS NOT NULL"
            ).fetchall()
            for r in rows:
                composite[r["tconst"]] = r["composite_rating"]
        except Exception:
            pass

    # Load RT and Metacritic. Wikidata carries Rotten Tomatoes as TWO
    # legitimately different rows per title — "Tomatometer" (a percentage,
    # e.g. "95%") and the separate critic average rating (e.g. "8.8/10").
    # The old code parsed both the same way (strip "%", take the part
    # before "/") and let whichever row the query happened to return last
    # win — silently correct when the percentage row landed last, but
    # confirmed live to leave 29 real titles with the /10 value treated as
    # if it were already a /100 percentage (an ~10x-too-low score) when
    # the average-rating row landed last instead. Preferring the
    # percentage explicitly, and properly rescaling the /10 fallback,
    # fixes both the scale bug and the non-determinism.
    rt_scores: dict[str, float] = {}
    rt_scores_is_percent: dict[str, bool] = {}
    mc_scores: dict[str, float] = {}
    if _table_exists(conn, "title_review_scores"):
        rows = conn.execute("SELECT tconst, source_name, score FROM title_review_scores").fetchall()
        for r in rows:
            src = (r["source_name"] or "").lower()
            raw = str(r["score"] or "")
            is_percent = "%" in raw
            try:
                if is_percent:
                    score_val = float(raw.replace("%", ""))
                elif "/" in raw:
                    num, denom = raw.split("/")
                    score_val = float(num) / float(denom) * 100.0
                else:
                    score_val = float(raw)
            except (ValueError, TypeError, ZeroDivisionError):
                continue
            if "rotten" in src or "tomato" in src:
                t = r["tconst"]
                if is_percent or not rt_scores_is_percent.get(t):
                    rt_scores[t] = score_val
                    rt_scores_is_percent[t] = is_percent
            elif "metacritic" in src:
                mc_scores[r["tconst"]] = score_val

    # Load awards
    award_wins: dict[str, set[str]] = {}
    award_noms: dict[str, set[str]] = {}
    if _table_exists(conn, "title_awards"):
        rows = conn.execute(
            "SELECT tconst, ceremony_label, result FROM title_awards"
        ).fetchall()
        for r in rows:
            t = r["tconst"]
            ceremony = r["ceremony_label"] or ""
            if r["result"] in ("won", "win"):
                award_wins.setdefault(t, set()).add(ceremony)
            elif r["result"] in ("nominated", "nomination"):
                award_noms.setdefault(t, set()).add(ceremony)

    # All tconsts with any data
    all_tconsts = set(ratings.keys()) | set(tmdb_data.keys())
    if not all_tconsts:
        return {}, 0

    import math

    for t in all_tconsts:
        vec = np.zeros(dim, dtype=np.float32)

        # 0: composite_rating / 10
        if t in composite:
            vec[0] = composite[t] / 10.0

        # 1: imdb_rating / 10
        imdb_r, imdb_v = ratings.get(t, (0, 0))
        vec[1] = imdb_r / 10.0

        # 2: log(imdb_votes + 1), normalized by log(1M)
        vec[2] = math.log1p(imdb_v) / math.log1p(1_000_000)

        # 3: rt_score / 100
        if t in rt_scores:
            vec[3] = rt_scores[t] / 100.0

        # 4: metacritic_score / 100
        if t in mc_scores:
            vec[4] = mc_scores[t] / 100.0

        # 5: log(tmdb_votes + 1), normalized
        tmdb_avg, tmdb_v = tmdb_data.get(t, (0, 0))
        vec[5] = math.log1p(tmdb_v) / math.log1p(1_000_000)

        # 6-10: award win flags (top 5 ceremonies)
        wins = award_wins.get(t, set())
        for i, ceremony in enumerate(ceremony_names[:5]):
            if any(ceremony.lower() in w.lower() for w in wins):
                vec[6 + i] = 1.0

        # 11-15: nomination flags (top 5 ceremonies)
        noms = award_noms.get(t, set())
        for i, ceremony in enumerate(ceremony_names[:5]):
            if any(ceremony.lower() in n.lower() for n in noms):
                vec[11 + i] = 1.0

        # 16: has_any_awards
        if wins or noms:
            vec[16] = 1.0

        # 17: critical_consensus (has RT or Metacritic score)
        if t in rt_scores or t in mc_scores:
            vec[17] = 1.0

        vectors[t] = vec

    log.info("Built quality vectors for %d titles (dim=%d)", len(vectors), dim)
    return vectors, dim


# ── Watch2Vec ────────────────────────────────────────────

def _build_watch2vec(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], int]:
    """Build Watch2Vec embeddings (64d) via genre co-occurrence + TruncatedSVD.

    Titles sharing genres get +1.0 per shared genre in a sparse affinity matrix.
    TruncatedSVD reduces to 64 dimensions, then L2 normalizes.
    """
    from scipy.sparse import csr_matrix
    from sklearn.decomposition import TruncatedSVD

    from config import WATCH2VEC_DIM

    dim = WATCH2VEC_DIM

    # Load genres directly from `titles` (same quality pool as the genre
    # builder) rather than joining against title_features — the latter may
    # not yet contain a brand-new title on this very run, which would
    # silently make Watch2Vec a no-op for exactly the titles it's
    # supposed to cover.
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
        LIMIT 20000
    """).fetchall()

    if len(rows) < dim + 10:
        log.warning("Too few titles (%d) for Watch2Vec; skipping.", len(rows))
        return {}, 0

    tconsts = [r["tconst"] for r in rows]
    tconst_idx = {t: i for i, t in enumerate(tconsts)}
    n = len(tconsts)

    # Parse genres
    title_genres: dict[str, set[str]] = {}
    genre_col_idx: dict[str, int] = {}
    for r in rows:
        genres = {g.strip() for g in r["genres"].split(",") if g.strip()}
        title_genres[r["tconst"]] = genres
        for g in genres:
            genre_col_idx.setdefault(g, len(genre_col_idx))

    # Build the co-occurrence (affinity) matrix via a title x genre binary
    # indicator matrix and a single sparse matrix multiply: (indicator @
    # indicator.T)[i, j] is exactly the number of genres shared between
    # titles i and j — the same quantity the old code accumulated with a
    # nested Python loop over every same-genre title pair (O(k^2) per
    # genre — tens of millions of scalar lil_matrix writes for common
    # genres like Drama/Comedy at this pool size, minutes of wall time).
    log.info("Building genre co-occurrence matrix for %d titles...", n)
    row_idx, col_idx = [], []
    for tconst, genres in title_genres.items():
        ti = tconst_idx[tconst]
        for g in genres:
            row_idx.append(ti)
            col_idx.append(genre_col_idx[g])
    indicator = csr_matrix(
        (np.ones(len(row_idx), dtype=np.float32), (row_idx, col_idx)),
        shape=(n, len(genre_col_idx)),
    )
    affinity_csr = (indicator @ indicator.T).tocsr()
    affinity_csr.setdiag(0)
    affinity_csr.eliminate_zeros()

    # TruncatedSVD
    actual_dim = min(dim, n - 1, affinity_csr.shape[1] - 1)
    if actual_dim < 2:
        log.warning("Not enough data for Watch2Vec SVD.")
        return {}, 0

    log.info("Running TruncatedSVD (n_components=%d)...", actual_dim)
    svd = TruncatedSVD(n_components=actual_dim, random_state=42)
    embeddings = svd.fit_transform(affinity_csr)

    # L2 normalize
    norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    embeddings = embeddings / norms

    # Pad to target dim if needed
    if actual_dim < dim:
        padding = np.zeros((n, dim - actual_dim), dtype=np.float32)
        embeddings = np.hstack([embeddings, padding])

    vectors: dict[str, np.ndarray] = {}
    for i, t in enumerate(tconsts):
        vectors[t] = embeddings[i].astype(np.float32)

    log.info("Built Watch2Vec embeddings for %d titles (dim=%d, explained_var=%.3f)",
             len(vectors), dim, svd.explained_variance_ratio_.sum())
    return vectors, dim


# ── Main build pipeline ────────────────────────────────

def build_all_features(conn: sqlite3.Connection, force: bool = False):
    """Build all feature vectors and store them in title_features.

    SAFETY (R4-2A — see docs/CONTROLLER_HANDOFF.md's R4-1/R4-1B forensic
    findings for the full incident): before any writer executes, this
    function requires the active `title_features` store to have a
    persisted, COMPLETE build manifest whose contract fingerprint matches
    what the current builder code would produce right now
    (`pipeline.feature_manifest.check_build_compatibility`). A
    legacy/unmanifested store — including today's live production
    database — always fails this check and raises
    `FeatureStoreCompatibilityError` before `_build_genre_vectors` or any
    other builder, before any `feature_metadata` write, and before any
    `title_features` INSERT/DELETE.

    `force=True` no longer performs a destructive in-place rebuild.
    R4-1 found the previous `DELETE FROM title_features` ran
    unconditionally, before any safety check — that behavior is retired
    outright, not merely gated. A full versioned/shadow build (R4-2C) is
    the only supported way to replace an incompatible active store.
    """
    _ensure_schema(conn)

    if force:
        raise FeatureStoreCompatibilityError(
            "--force no longer performs a destructive in-place rebuild of "
            "the active title_features store. The previous behavior ran "
            "`DELETE FROM title_features` unconditionally, before any "
            "compatibility check — the R4-1 forensic diagnostic found "
            "this unsafe. A full versioned/shadow build (R4-2C) is "
            "required to safely replace an active store; that machinery "
            "is not wired to production execution yet."
        )

    requested = build_current_contract_manifest(conn)
    check_build_compatibility(conn, requested)

    existing = {r[0] for r in conn.execute("SELECT tconst FROM title_features").fetchall()}
    if existing:
        log.info("Skipping %d titles already in title_features.", len(existing))

    t0 = time.time()

    # ── 1. Genre vectors ──
    log.info("─" * 50)
    log.info("Building genre vectors...")
    genre_vectors, genre_names = _build_genre_vectors(conn, force=force)

    # ── 2. Keyword TF-IDF ──
    log.info("─" * 50)
    log.info("Building keyword TF-IDF vectors...")
    keyword_vectors, kw_dim = _build_keyword_vectors(conn, force=force)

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

    # ── 6. Mood vectors ──
    log.info("─" * 50)
    log.info("Building mood vectors...")
    mood_vectors, mood_dim = _build_mood_vectors(conn, force=force)

    # ── 7. Quality vectors ──
    log.info("─" * 50)
    log.info("Building quality vectors...")
    quality_vectors, quality_dim = _build_quality_vectors(conn)

    # ── 8. Watch2Vec embeddings ──
    log.info("─" * 50)
    log.info("Building Watch2Vec embeddings...")
    watch2vec_vectors, w2v_dim = _build_watch2vec(conn)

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
    all_tconsts.update(mood_vectors.keys())
    all_tconsts.update(quality_vectors.keys())
    all_tconsts.update(watch2vec_vectors.keys())

    # `force` is always False past the guard above (force=True raises
    # before this point) — every reachable run is incremental, so
    # already-covered tconsts are always excluded.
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
    zero_mood = np.zeros(mood_dim, dtype=np.float32) if mood_dim > 0 else None
    zero_quality = np.zeros(quality_dim, dtype=np.float32) if quality_dim > 0 else None
    zero_w2v = np.zeros(w2v_dim, dtype=np.float32) if w2v_dim > 0 else None

    now = datetime.now(UTC).isoformat()
    batch = []
    for t in all_tconsts:
        gv = genre_vectors.get(t)
        kv = keyword_vectors.get(t)
        te = text_embeddings.get(t)
        mv = metadata_vectors.get(t)
        ps = person_sets.get(t)
        mo = mood_vectors.get(t)
        qu = quality_vectors.get(t)
        wv = watch2vec_vectors.get(t)

        batch.append((
            t,
            _to_blob(gv) if gv is not None else (_to_blob(zero_genre) if zero_genre is not None else None),
            _to_blob(kv) if kv is not None else (_to_blob(zero_kw) if zero_kw is not None else None),
            _to_blob(te) if te is not None else (_to_blob(zero_text) if zero_text is not None else None),
            _to_blob(mv) if mv is not None else (_to_blob(zero_meta) if zero_meta is not None else None),
            json.dumps(ps) if ps else None,
            _to_blob(mo) if mo is not None else (_to_blob(zero_mood) if zero_mood is not None else None),
            _to_blob(qu) if qu is not None else (_to_blob(zero_quality) if zero_quality is not None else None),
            _to_blob(wv) if wv is not None else (_to_blob(zero_w2v) if zero_w2v is not None else None),
            now,
        ))

    conn.executemany("""
        INSERT OR REPLACE INTO title_features
            (tconst, genre_vector, keyword_vector, text_embedding, metadata_vector,
             person_set, mood_vector, quality_vector, watch2vec, built_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        log.info("No features built yet. Run: python pipeline/build_features.py")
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
                        help="RETIRED (R4-2A): no longer rebuilds features "
                             "destructively. Always raises "
                             "FeatureStoreCompatibilityError. A full "
                             "versioned/shadow build (R4-2C) is required "
                             "to replace an active store.")
    parser.add_argument("--stats", action="store_true",
                        help="Show feature coverage statistics")
    parser.add_argument("--analyze", action="store_true",
                        help="Run data quality analysis")
    parser.add_argument("--skip-autoencoder", action="store_true",
                        help="Skip autoencoder training (requires PyTorch)")
    parser.add_argument("--skip-clusters", action="store_true",
                        help="Skip taste cluster rebuild after features")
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

            # Optional: autoencoder embeddings
            if not args.skip_autoencoder:
                try:
                    from features.autoencoder import build_nn_embeddings

                    nn_vectors, nn_dim = build_nn_embeddings(conn)
                    if nn_vectors:
                        log.info("Storing %d autoencoder embeddings...", len(nn_vectors))
                        batch = [
                            (_to_blob(v), t) for t, v in nn_vectors.items()
                        ]
                        conn.executemany(
                            "UPDATE title_features SET nn_embedding = ? WHERE tconst = ?",
                            batch,
                        )
                        conn.commit()
                        log.info("Autoencoder embeddings stored.")
                except Exception:
                    log.exception("Autoencoder training failed (non-fatal).")

            # Taste clusters — rebuilt on every run (unless skipped) so
            # cluster assignments never go stale relative to the
            # title_features just written above. K-Means on the watched
            # set (typically hundreds/thousands of titles, capped at an
            # 8-way K sweep) is cheap enough to not need a manual flag.
            if not args.skip_clusters:
                try:
                    from features.taste_clusters import build_taste_clusters

                    build_taste_clusters(conn)
                except Exception:
                    log.exception("Taste cluster building failed (non-fatal).")
    finally:
        conn.close()


if __name__ == "__main__":
    from db_lifecycle import DatabaseBusyError, shared_database_access

    try:
        with shared_database_access(DB_PATH):
            main()
    except DatabaseBusyError as e:
        log.error(str(e))
        sys.exit(1)

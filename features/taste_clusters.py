"""Taste cluster builder using K-Means on watched titles.

Concatenates genre(200d) + keyword(100d) + mood(204d) + quality(18d) = 522d
per watched title. Selects optimal K via Silhouette score sweep in [3, 8].
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime

import numpy as np
from sklearn.cluster import KMeans
from sklearn.metrics import silhouette_score
from sklearn.preprocessing import normalize

log = logging.getLogger(__name__)

GENRE_DIM = 200
KEYWORD_DIM = 100  # truncated from full keyword dim
MOOD_DIM = 204
QUALITY_DIM = 18
TOTAL_DIM = GENRE_DIM + KEYWORD_DIM + MOOD_DIM + QUALITY_DIM  # 522


def _from_blob(blob: bytes | None, expected_dim: int) -> np.ndarray:
    """Deserialize BLOB to float32 array, pad/truncate to expected_dim."""
    if blob is None:
        return np.zeros(expected_dim, dtype=np.float32)
    arr = np.frombuffer(blob, dtype=np.float32).copy()
    if len(arr) >= expected_dim:
        return arr[:expected_dim]
    padded = np.zeros(expected_dim, dtype=np.float32)
    padded[: len(arr)] = arr
    return padded


def _load_watched_feature_matrix(
    conn: sqlite3.Connection,
) -> tuple[list[str], np.ndarray]:
    """Load concatenated feature vectors for all watched titles."""
    rows = conn.execute("""
        SELECT tf.tconst, tf.genre_vector, tf.keyword_vector,
               tf.mood_vector, tf.quality_vector
        FROM title_features tf
        JOIN titles t ON t.tconst = tf.tconst
        WHERE t.isWatched = 1
          AND tf.genre_vector IS NOT NULL
    """).fetchall()

    if not rows:
        return [], np.array([])

    tconsts = []
    data = []
    for r in rows:
        gv = _from_blob(r["genre_vector"], GENRE_DIM)
        kv = _from_blob(r["keyword_vector"], KEYWORD_DIM)
        mv = _from_blob(r["mood_vector"], MOOD_DIM)
        qv = _from_blob(r["quality_vector"], QUALITY_DIM)
        data.append(np.concatenate([gv, kv, mv, qv]))
        tconsts.append(r["tconst"])

    return tconsts, np.array(data, dtype=np.float32)


def build_taste_clusters(conn: sqlite3.Connection) -> int:
    """Build taste clusters via K-Means with Silhouette-optimal K.

    Returns the number of clusters created.
    """
    tconsts, data = _load_watched_feature_matrix(conn)

    if len(tconsts) < 10:
        log.warning("Too few watched titles (%d) for clustering; need ≥ 10.", len(tconsts))
        return 0

    # L2 normalize
    data = normalize(data, norm="l2")

    # Sweep K
    max_k = min(8, max(3, int(len(tconsts) ** 0.5 / 2)))
    min_k = 3
    if max_k < min_k:
        max_k = min_k

    log.info("Sweeping K ∈ [%d, %d] on %d watched titles (dim=%d)...",
             min_k, max_k, len(tconsts), data.shape[1])

    best_k = min_k
    best_score = -1.0
    best_model = None

    for k in range(min_k, max_k + 1):
        if k >= len(tconsts):
            break
        km = KMeans(n_clusters=k, random_state=42, n_init=10)
        labels = km.fit_predict(data)
        score = silhouette_score(data, labels)
        log.info("  K=%d → Silhouette=%.4f", k, score)
        if score > best_score:
            best_score = score
            best_k = k
            best_model = km

    if best_model is None:
        log.warning("Could not find valid clustering.")
        return 0

    log.info("Selected K=%d (Silhouette=%.4f)", best_k, best_score)

    # Clear old data
    conn.execute("DELETE FROM user_taste_clusters")
    conn.execute("DELETE FROM user_taste_assignments")

    # Store centroids
    now = datetime.now(UTC).isoformat()
    labels = best_model.labels_
    centroids = best_model.cluster_centers_

    for i in range(best_k):
        centroid_blob = centroids[i].astype(np.float32).tobytes()
        conn.execute(
            "INSERT INTO user_taste_clusters (cluster_id, label, centroid, built_at) VALUES (?, ?, ?, ?)",
            (i, f"Cluster {i + 1}", centroid_blob, now),
        )

    # Store assignments with distances
    distances = best_model.transform(data)  # (n_titles, k)
    batch = []
    for idx, t in enumerate(tconsts):
        cluster_id = int(labels[idx])
        distance = float(distances[idx, cluster_id])
        batch.append((t, cluster_id, distance))

    conn.executemany(
        "INSERT INTO user_taste_assignments (tconst, cluster_id, distance) VALUES (?, ?, ?)",
        batch,
    )
    conn.commit()

    # Log cluster sizes
    for i in range(best_k):
        size = sum(1 for lbl in labels if lbl == i)
        log.info("  Cluster %d: %d titles", i + 1, size)

    log.info("Taste clusters built: %d clusters for %d titles.", best_k, len(tconsts))
    return best_k


# ── Staleness (R4-2A) ────────────────────────────────────
#
# Pure read-only helper — does NOT mutate user_taste_clusters/
# user_taste_assignments, and is not called from build_taste_clusters()
# above. R4-1B found the live clusters already incompatible with the
# live feature contract (hardcoded 200/100/204 component dims vs. actual
# stored 28/500/372) with no mechanism to detect that automatically; this
# gives a future cutover (R4-2D) a way to ask the question explicitly,
# without changing any current runtime behavior in R4-2A.

def is_taste_cluster_stale(
    conn: sqlite3.Connection, active_feature_fingerprint: str | None
) -> bool:
    """True if the stored cluster centroids were computed against a
    different (or unknown) feature-build contract than
    `active_feature_fingerprint`.

    Both of the following are treated as STALE, not silently valid:
      - no active feature build exists yet (`active_feature_fingerprint`
        is None — legacy/unmanifested feature store);
      - clusters exist but have no recorded dependency fingerprint at all
        (`feature_build_fingerprint IS NULL` — e.g. every cluster built
        before the R4-2A migration, including the live 2026-08-09 ones).

    A brand-new store with no clusters yet is not "stale" in the sense
    this function checks — it simply has nothing to compare, so callers
    should treat "no clusters" as its own case, not call this function.
    """
    if active_feature_fingerprint is None:
        return True
    try:
        rows = conn.execute(
            "SELECT DISTINCT feature_build_fingerprint FROM user_taste_clusters"
        ).fetchall()
    except sqlite3.OperationalError:
        # Column doesn't exist yet (pre-R4-2A schema) — no recorded
        # dependency is knowable, so treat as stale rather than assume.
        return True
    if not rows:
        return True
    fingerprints = {r[0] for r in rows}
    return fingerprints != {active_feature_fingerprint}

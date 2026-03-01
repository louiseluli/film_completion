"""Tests for feature builders (taste clusters)."""

from __future__ import annotations

import numpy as np
import pytest

from features.taste_clusters import build_taste_clusters


class TestTasteClusters:
    def test_returns_zero_with_few_titles(self, in_memory_db):
        """Should return 0 clusters when fewer than 10 watched titles."""
        # Default fixture has only 2 watched titles
        k = build_taste_clusters(in_memory_db)
        assert k == 0

    def test_builds_clusters_with_enough_titles(self, in_memory_db):
        """With ≥10 watched titles, should build clusters and store them."""
        # Insert additional watched titles with features
        for i in range(10, 25):
            tconst = f"tt{i:07d}"
            in_memory_db.execute(
                "INSERT INTO titles VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (tconst, f"Title {i}", f"Title {i}", "movie", 0, 2000 + i, None, 100, "Drama", 1),
            )
            in_memory_db.execute(
                "INSERT INTO ratings VALUES (?,?,?)",
                (tconst, 7.0, 10000),
            )
            # Feature vectors
            rng = np.random.RandomState(i)
            cols = {
                "genre_vector": 200, "keyword_vector": 500, "text_embedding": 384,
                "metadata_vector": 65, "mood_vector": 204, "quality_vector": 18,
                "nn_embedding": 128, "watch2vec": 64,
            }
            blobs = {}
            for col, dim in cols.items():
                vec = rng.randn(dim).astype(np.float32)
                vec /= np.linalg.norm(vec) + 1e-9
                blobs[col] = vec.tobytes()
            in_memory_db.execute(
                """INSERT INTO title_features
                   (tconst, genre_vector, keyword_vector, text_embedding,
                    metadata_vector, person_set, built_at,
                    mood_vector, quality_vector, nn_embedding, watch2vec)
                   VALUES (?,?,?,?,?,?,datetime('now'),?,?,?,?)""",
                (
                    tconst,
                    blobs["genre_vector"],
                    blobs["keyword_vector"],
                    blobs["text_embedding"],
                    blobs["metadata_vector"],
                    '["nm0000099"]',
                    blobs["mood_vector"],
                    blobs["quality_vector"],
                    blobs["nn_embedding"],
                    blobs["watch2vec"],
                ),
            )
        in_memory_db.commit()

        k = build_taste_clusters(in_memory_db)
        assert k >= 2  # Should find optimal k ≥ 2

        # Verify clusters are stored
        clusters = in_memory_db.execute(
            "SELECT COUNT(*) FROM user_taste_clusters"
        ).fetchone()[0]
        assert clusters == k

        # Verify assignments are stored
        assignments = in_memory_db.execute(
            "SELECT COUNT(*) FROM user_taste_assignments"
        ).fetchone()[0]
        assert assignments > 0

    def test_assignments_reference_valid_clusters(self, in_memory_db):
        """Each assignment's cluster_id should exist in user_taste_clusters."""
        # Same setup as above
        for i in range(10, 25):
            tconst = f"tt{i:07d}"
            in_memory_db.execute(
                "INSERT OR IGNORE INTO titles VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (tconst, f"Title {i}", f"Title {i}", "movie", 0, 2000 + i, None, 100, "Drama", 1),
            )
            in_memory_db.execute(
                "INSERT OR IGNORE INTO ratings VALUES (?,?,?)",
                (tconst, 7.0, 10000),
            )
            rng = np.random.RandomState(i)
            cols = {
                "genre_vector": 200, "keyword_vector": 500, "text_embedding": 384,
                "metadata_vector": 65, "mood_vector": 204, "quality_vector": 18,
                "nn_embedding": 128, "watch2vec": 64,
            }
            blobs = {}
            for col, dim in cols.items():
                vec = rng.randn(dim).astype(np.float32)
                vec /= np.linalg.norm(vec) + 1e-9
                blobs[col] = vec.tobytes()
            in_memory_db.execute(
                """INSERT OR IGNORE INTO title_features
                   (tconst, genre_vector, keyword_vector, text_embedding,
                    metadata_vector, person_set, built_at,
                    mood_vector, quality_vector, nn_embedding, watch2vec)
                   VALUES (?,?,?,?,?,?,datetime('now'),?,?,?,?)""",
                (
                    tconst,
                    blobs["genre_vector"],
                    blobs["keyword_vector"],
                    blobs["text_embedding"],
                    blobs["metadata_vector"],
                    '["nm0000099"]',
                    blobs["mood_vector"],
                    blobs["quality_vector"],
                    blobs["nn_embedding"],
                    blobs["watch2vec"],
                ),
            )
        in_memory_db.commit()

        build_taste_clusters(in_memory_db)

        cluster_ids = {
            row[0] for row in
            in_memory_db.execute("SELECT cluster_id FROM user_taste_clusters").fetchall()
        }
        assigned_ids = {
            row[0] for row in
            in_memory_db.execute("SELECT DISTINCT cluster_id FROM user_taste_assignments").fetchall()
        }
        assert assigned_ids.issubset(cluster_ids)

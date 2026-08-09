"""Tests for the 06_build_features.py Watch2Vec builder.

Regression coverage for: _build_watch2vec used to join `titles` against
`title_features` for its input pool. Since title_features is exactly the
table this builder's own output gets written into (and gets wiped first on
--force, or simply doesn't contain brand-new titles yet), that join was
silently returning zero rows — Watch2Vec never actually persisted a real
vector for anyone. It should now source titles directly from `titles`,
independent of title_features' current contents.
"""

from __future__ import annotations

import sqlite3

import numpy as np
import pytest

import pipeline.build_features as build_features
from config import WATCH2VEC_DIM

GENRES = ["Action", "Drama", "Comedy", "Horror", "Sci-Fi"]
# _build_watch2vec requires at least WATCH2VEC_DIM + 10 qualifying titles.
N_TITLES = WATCH2VEC_DIM + 20


@pytest.fixture()
def watch2vec_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY,
            titleType TEXT,
            genres TEXT,
            isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY
        );
        CREATE TABLE ratings (
            tconst TEXT PRIMARY KEY,
            averageRating REAL,
            numVotes INTEGER
        );
        -- Deliberately empty: proves the builder no longer depends on
        -- title_features already containing these titles.
        CREATE TABLE title_features (
            tconst TEXT PRIMARY KEY
        );
    """)
    for i in range(N_TITLES):
        tconst = f"tt{i:07d}"
        genres = f"{GENRES[i % len(GENRES)]},{GENRES[(i + 1) % len(GENRES)]}"
        conn.execute(
            "INSERT INTO titles (tconst, titleType, genres, isWatched) VALUES (?, 'movie', ?, 1)",
            (tconst, genres),
        )
    conn.commit()
    yield conn
    conn.close()


class TestBuildWatch2Vec:
    def test_returns_vectors_when_title_features_is_empty(self, watch2vec_db):
        """The historical bug: title_features has zero rows for this pool
        (e.g. right after --force clears it), yet Watch2Vec should still
        compute real vectors from `titles` directly."""
        count = watch2vec_db.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        assert count == 0, "test setup sanity check"

        vectors, dim = build_features._build_watch2vec(watch2vec_db)

        assert dim > 0, "Watch2Vec silently no-opped instead of computing real vectors"
        assert len(vectors) == N_TITLES
        sample_vec = next(iter(vectors.values()))
        assert sample_vec.shape == (dim,)
        assert not (sample_vec == 0).all(), "vector is degenerate all-zero"

    def test_too_few_titles_returns_empty(self, watch2vec_db):
        watch2vec_db.execute("DELETE FROM titles WHERE tconst > 'tt0000010'")
        watch2vec_db.commit()

        vectors, dim = build_features._build_watch2vec(watch2vec_db)

        assert vectors == {}
        assert dim == 0


class TestWatch2VecCoOccurrenceCorrectness:
    """Regression coverage for the O(k^2) nested-loop -> single sparse
    matrix-multiply rewrite of the genre co-occurrence matrix
    (indicator @ indicator.T). Verified offline to produce a byte-identical
    matrix to the old nested-loop implementation on synthetic data; this
    test instead checks the *behavioral* property that actually matters —
    titles sharing more genres end up closer in the resulting embedding
    space than titles sharing none — so a transposed-axis, wrong-diagonal,
    or off-by-one regression in the rewrite would be caught here even
    without comparing against the old implementation directly."""

    @pytest.fixture()
    def clustered_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, titleType TEXT, genres TEXT,
                isWatched INTEGER DEFAULT 0
            );
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_features (tconst TEXT PRIMARY KEY);
        """)
        # Two disjoint genre clusters, each larger than WATCH2VEC_DIM so a
        # real SVD is computed rather than falling back to zero-padding.
        n_per_cluster = WATCH2VEC_DIM + 10
        for i in range(n_per_cluster):
            conn.execute(
                "INSERT INTO titles (tconst, titleType, genres, isWatched) "
                "VALUES (?, 'movie', 'Action,Drama', 1)",
                (f"ttA{i:06d}",),
            )
        for i in range(n_per_cluster):
            conn.execute(
                "INSERT INTO titles (tconst, titleType, genres, isWatched) "
                "VALUES (?, 'movie', 'Horror,Sci-Fi', 1)",
                (f"ttB{i:06d}",),
            )
        conn.commit()
        yield conn
        conn.close()

    def test_same_genre_titles_are_closer_than_different_genre_titles(self, clustered_db):
        vectors, dim = build_features._build_watch2vec(clustered_db)
        assert dim > 0

        def cosine(a, b):
            return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))

        a_tconsts = [t for t in vectors if t.startswith("ttA")]
        b_tconsts = [t for t in vectors if t.startswith("ttB")]
        assert len(a_tconsts) > 5 and len(b_tconsts) > 5

        within_a = cosine(vectors[a_tconsts[0]], vectors[a_tconsts[1]])
        within_b = cosine(vectors[b_tconsts[0]], vectors[b_tconsts[1]])
        across = cosine(vectors[a_tconsts[0]], vectors[b_tconsts[0]])

        assert within_a > across, "same-genre titles should be more similar than cross-genre"
        assert within_b > across, "same-genre titles should be more similar than cross-genre"

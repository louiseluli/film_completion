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

import importlib
import sqlite3

import pytest

from config import WATCH2VEC_DIM

build_features = importlib.import_module("06_build_features")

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

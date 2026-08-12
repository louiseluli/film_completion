"""Shared fixtures for Film Completion tests."""

from __future__ import annotations

import json
import sqlite3

import numpy as np
import pytest


def _rand_blob(dim: int, *, seed: int = 0) -> bytes:
    """Create a deterministic random float32 blob vector."""
    rng = np.random.RandomState(seed)
    vec = rng.randn(dim).astype(np.float32)
    vec /= np.linalg.norm(vec) + 1e-9  # L2-normalise
    return vec.tobytes()


SAMPLE_TITLES = [
    ("tt0000001", "Alpha Movie", "Alpha Movie", "movie", 0, 2000, None, 120, "Action,Drama", 1),
    ("tt0000002", "Beta Movie", "Beta Movie", "movie", 0, 2005, None, 90, "Comedy,Romance", 1),
    ("tt0000003", "Gamma Movie", "Gamma Movie", "movie", 0, 2010, None, 110, "Horror,Thriller", 0),
    ("tt0000004", "Delta Movie", "Delta Movie", "movie", 0, 2015, None, 95, "Action,Sci-Fi", 0),
    ("tt0000005", "Epsilon Movie", "Epsilon Movie", "movie", 0, 2020, None, 130, "Drama,Romance", 0),
]

SAMPLE_RATINGS = [
    ("tt0000001", 7.5, 15000),
    ("tt0000002", 6.8, 8000),
    ("tt0000003", 8.1, 25000),
    ("tt0000004", 7.0, 12000),
    ("tt0000005", 6.5, 5000),
]


@pytest.fixture()
def in_memory_db() -> sqlite3.Connection:
    """Create an in-memory SQLite database with schema + sample data.

    Contains 5 titles (2 watched, 3 unwatched), ratings, and feature
    vectors of matching dimensions.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")

    # ── Schema ──
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY,
            primaryTitle TEXT,
            originalTitle TEXT,
            titleType TEXT,
            isAdult INTEGER,
            startYear INTEGER,
            endYear INTEGER,
            runtimeMinutes INTEGER,
            genres TEXT,
            isWatched INTEGER DEFAULT 0
        );

        CREATE TABLE ratings (
            tconst TEXT PRIMARY KEY,
            averageRating REAL,
            numVotes INTEGER
        );

        CREATE TABLE title_features (
            tconst          TEXT PRIMARY KEY,
            genre_vector    BLOB,
            keyword_vector  BLOB,
            text_embedding  BLOB,
            metadata_vector BLOB,
            person_set      TEXT,
            built_at        TEXT,
            mood_vector     BLOB,
            quality_vector  BLOB,
            nn_embedding    BLOB,
            watch2vec       BLOB
        );

        CREATE TABLE title_keywords (
            tconst      TEXT NOT NULL,
            keyword_id  INTEGER NOT NULL,
            keyword     TEXT NOT NULL,
            PRIMARY KEY (tconst, keyword_id)
        );

        CREATE TABLE user_taste_clusters (
            cluster_id INTEGER PRIMARY KEY,
            label TEXT,
            centroid BLOB,
            built_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE user_taste_assignments (
            tconst TEXT PRIMARY KEY,
            cluster_id INTEGER NOT NULL,
            distance REAL,
            FOREIGN KEY (cluster_id) REFERENCES user_taste_clusters(cluster_id)
        );

        CREATE TABLE user_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            tag TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(tconst, tag)
        );

        CREATE TABLE user_notes (
            tconst TEXT PRIMARY KEY,
            note TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY,
            tmdb_id INTEGER,
            imdb_rating REAL,
            tmdb_rating REAL,
            tmdb_vote_average REAL,
            tmdb_vote_count INTEGER,
            rt_rating REAL,
            metacritic_rating REAL,
            composite_rating REAL,
            original_language TEXT,
            origin_country TEXT,
            collection_id INTEGER,
            tagline TEXT,
            overview TEXT,
            poster_path TEXT,
            backdrop_path TEXT
        );

        CREATE TABLE title_awards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            award_qid TEXT,
            award_label TEXT,
            result TEXT,
            ceremony_qid TEXT,
            ceremony_label TEXT,
            year TEXT
        );

        CREATE TABLE principals (
            tconst TEXT NOT NULL,
            ordering INTEGER,
            nconst TEXT NOT NULL,
            category TEXT,
            job TEXT,
            characters TEXT,
            PRIMARY KEY (tconst, ordering)
        );

        CREATE TABLE title_supplemental_credits (
            tconst TEXT NOT NULL, nconst TEXT NOT NULL, category TEXT, job TEXT,
            characters TEXT, source TEXT, source_title_id TEXT,
            source_credit_id TEXT, source_order INTEGER
        );

        -- Mirrors db_migrations.py's v6 effective_principals view exactly
        -- (canonical IMDb rows always win; supplemental rows only fill a
        -- gap the canonical table doesn't already cover).
        CREATE VIEW effective_principals AS
        SELECT p.tconst, p.nconst, p.ordering, p.category, p.job, p.characters,
               'imdb' AS credit_source, NULL AS source_title_id,
               NULL AS source_credit_id, NULL AS source_order
        FROM principals p
        UNION ALL
        SELECT sc.tconst, sc.nconst, NULL AS ordering, sc.category, sc.job, sc.characters,
               sc.source AS credit_source, sc.source_title_id, sc.source_credit_id, sc.source_order
        FROM title_supplemental_credits sc
        WHERE NOT EXISTS (
            SELECT 1 FROM principals p2
            WHERE p2.tconst = sc.tconst AND p2.nconst = sc.nconst AND p2.category = sc.category
        );

        CREATE TABLE title_genres (
            tconst TEXT NOT NULL,
            genre  TEXT NOT NULL,
            PRIMARY KEY (tconst, genre)
        );
        CREATE INDEX idx_title_genres_genre ON title_genres(genre);
        -- Mirrors pipeline/build_database.py's _INDEX_SQL: recommender.py's
        -- director-recommendation queries use INDEXED BY on these by name
        -- as a deliberate, measured query-planner override (see comments
        -- in _get_director_recommendations) — without the named index
        -- actually existing, those queries fail outright rather than just
        -- running unoptimized.
        CREATE INDEX idx_principals_tc  ON principals(tconst);
        CREATE INDEX idx_principals_nc  ON principals(nconst);
        CREATE INDEX idx_principals_cat ON principals(category);
        CREATE INDEX idx_ratings_votes_rating ON ratings(numVotes, averageRating);

        CREATE TABLE persons (
            nconst TEXT PRIMARY KEY,
            primaryName TEXT,
            birthYear INTEGER,
            deathYear INTEGER,
            primaryProfession TEXT,
            knownForTitles TEXT
        );

        CREATE TABLE schema_version (
            version INTEGER PRIMARY KEY,
            applied_at TEXT
        );
        INSERT INTO schema_version (version, applied_at) VALUES (2, datetime('now'));
    """)

    # ── Sample data ──
    conn.executemany(
        "INSERT INTO titles VALUES (?,?,?,?,?,?,?,?,?,?)",
        SAMPLE_TITLES,
    )
    conn.executemany(
        "INSERT INTO ratings VALUES (?,?,?)",
        SAMPLE_RATINGS,
    )
    conn.executemany(
        "INSERT INTO title_genres VALUES (?,?)",
        [(t[0], g) for t in SAMPLE_TITLES for g in t[8].split(",")],
    )

    # Feature vectors — deterministic per title
    dims = {
        "genre_vector": 200,
        "keyword_vector": 500,
        "text_embedding": 384,
        "metadata_vector": 65,
        "mood_vector": 204,
        "quality_vector": 18,
        "nn_embedding": 128,
        "watch2vec": 64,
    }
    for i, (tconst, *_) in enumerate(SAMPLE_TITLES):
        blobs = {col: _rand_blob(dim, seed=i * 100 + j) for j, (col, dim) in enumerate(dims.items())}
        person_set = json.dumps([f"nm{i:07d}", f"nm{i + 10:07d}"])
        conn.execute(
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
                person_set,
                blobs["mood_vector"],
                blobs["quality_vector"],
                blobs["nn_embedding"],
                blobs["watch2vec"],
            ),
        )

    # Some keywords
    conn.executemany(
        "INSERT INTO title_keywords VALUES (?,?,?)",
        [
            ("tt0000001", 1, "violence"),
            ("tt0000001", 2, "hero"),
            ("tt0000003", 1, "ghost"),
            ("tt0000003", 2, "fear"),
            ("tt0000005", 1, "romance"),
        ],
    )

    conn.commit()
    yield conn
    conn.close()

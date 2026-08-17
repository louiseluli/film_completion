"""Tests for pipeline/catalog.py — the full Film Completion movie
enrichment universe (movie + tvMovie), deliberately independent of
rating/vote/genre/watched/recommendation-reachability filters, and
deliberately separate from pipeline.semantic_enrich's TargetSnapshot."""

from __future__ import annotations

import sqlite3

import pytest

from pipeline.catalog import (
    CATALOG_SNAPSHOT_HISTORY,
    FILM_TITLE_TYPES,
    CatalogIdentityMismatchError,
    CatalogSnapshot,
    MovieCatalog,
    UnknownCatalogSnapshotError,
    build_catalog_snapshot,
    discover_full_movie_catalog,
    get_catalog_snapshot,
    verify_catalog_identity,
)


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, titleType TEXT, genres TEXT,
            startYear INTEGER, isWatched INTEGER DEFAULT 0
        );
        CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
        CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
    """)
    yield conn
    conn.close()


class TestFullMovieCatalogMembership:
    """A fixture with every combination of titleType/watched/rating/
    votes/genre — membership must depend ONLY on titleType."""

    def _seed(self, conn, tconst, title_type, *, watched=0, rating=None, votes=None, genre=None):
        conn.execute(
            "INSERT INTO titles (tconst, titleType, isWatched) VALUES (?, ?, ?)",
            (tconst, title_type, watched),
        )
        if rating is not None or votes is not None:
            conn.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
                (tconst, rating, votes),
            )
        if genre is not None:
            conn.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, ?)", (tconst, genre))

    def test_only_movie_and_tvmovie_included_regardless_of_other_fields(self, db):
        # Included: movie/tvMovie in every combination of watched/rating/votes/genre.
        self._seed(db, "tt_m1", "movie", watched=1, rating=9.0, votes=100000, genre="Drama")
        self._seed(db, "tt_m2", "movie", watched=0, rating=None, votes=None, genre=None)
        self._seed(db, "tt_m3", "movie", watched=0, rating=1.0, votes=1)
        self._seed(db, "tt_tvm1", "tvMovie", watched=1, rating=None, votes=None)
        self._seed(db, "tt_tvm2", "tvMovie", watched=0, rating=0.5, votes=2)
        # Excluded: every other titleType, even with high rating/votes/watched.
        self._seed(db, "tt_series", "tvSeries", watched=1, rating=9.9, votes=999999, genre="Drama")
        self._seed(db, "tt_episode", "tvEpisode", watched=1, rating=9.9, votes=999999)
        self._seed(db, "tt_short", "short", watched=1, rating=9.9, votes=999999)
        self._seed(db, "tt_video", "video", watched=0)
        self._seed(db, "tt_videogame", "videoGame", watched=0)
        db.commit()

        catalog = discover_full_movie_catalog(db)
        assert set(catalog.tconsts) == {"tt_m1", "tt_m2", "tt_m3", "tt_tvm1", "tt_tvm2"}
        assert catalog.count == 5
        assert catalog.movie_count == 3
        assert catalog.tvmovie_count == 2

    def test_unwatched_no_rating_no_votes_no_genre_still_included(self, db):
        self._seed(db, "tt_bare", "movie")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        assert "tt_bare" in catalog.tconsts

    def test_deterministic_tconst_asc_order(self, db):
        for t in ("tt_c", "tt_a", "tt_b"):
            self._seed(db, t, "movie")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        assert catalog.tconsts == ("tt_a", "tt_b", "tt_c")

    def test_empty_catalog(self, db):
        catalog = discover_full_movie_catalog(db)
        assert catalog.count == 0
        assert catalog.movie_count == 0
        assert catalog.tvmovie_count == 0
        assert catalog.tconsts == ()


class TestMovieCatalogMatches:
    def test_matching_snapshot_passes(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        snapshot = build_catalog_snapshot(catalog, "test@1")
        assert catalog.matches(snapshot) is True

    def test_count_mismatch_fails(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        snapshot = build_catalog_snapshot(catalog, "test@1")
        bad_snapshot = CatalogSnapshot(
            version="test@1", count=snapshot.count + 1, movie_count=snapshot.movie_count,
            tvmovie_count=snapshot.tvmovie_count, sha256=snapshot.sha256, title_types=FILM_TITLE_TYPES,
        )
        assert catalog.matches(bad_snapshot) is False

    def test_movie_tvmovie_split_mismatch_fails(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt2', 'movie')")
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt3', 'tvMovie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        snapshot = build_catalog_snapshot(catalog, "test@1")
        swapped = CatalogSnapshot(
            version="test@1", count=snapshot.count,
            movie_count=snapshot.tvmovie_count, tvmovie_count=snapshot.movie_count,
            sha256=snapshot.sha256, title_types=FILM_TITLE_TYPES,
        )
        assert catalog.matches(swapped) is False

    def test_sha_mismatch_fails(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        snapshot = build_catalog_snapshot(catalog, "test@1")
        bad = CatalogSnapshot(
            version="test@1", count=snapshot.count, movie_count=snapshot.movie_count,
            tvmovie_count=snapshot.tvmovie_count, sha256="not-the-real-hash", title_types=FILM_TITLE_TYPES,
        )
        assert catalog.matches(bad) is False

    def test_stable_ordering_produces_stable_sha(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt_z', 'movie')")
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt_a', 'movie')")
        db.commit()
        c1 = discover_full_movie_catalog(db)
        c2 = discover_full_movie_catalog(db)
        assert c1.sha256 == c2.sha256


class TestVerifyCatalogIdentity:
    def test_matching_does_not_raise(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        snapshot = build_catalog_snapshot(catalog, "test@1")
        verify_catalog_identity(catalog, snapshot)  # must not raise

    def test_mismatch_raises(self, db):
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        other = CatalogSnapshot(
            version="other", count=999, movie_count=999, tvmovie_count=0,
            sha256="deadbeef", title_types=FILM_TITLE_TYPES,
        )
        with pytest.raises(CatalogIdentityMismatchError):
            verify_catalog_identity(catalog, other)


class TestCatalogSnapshotRegistry:
    def test_history_starts_empty(self):
        # No snapshot is hardcoded in this batch — see catalog.py module docstring.
        assert CATALOG_SNAPSHOT_HISTORY == ()

    def test_unknown_version_fails_clearly(self):
        with pytest.raises(UnknownCatalogSnapshotError, match="unknown catalog snapshot version"):
            get_catalog_snapshot("does-not-exist@1")

    def test_registered_snapshot_lookup_works(self, monkeypatch, db):
        import pipeline.catalog as catalog_module
        db.execute("INSERT INTO titles (tconst, titleType) VALUES ('tt1', 'movie')")
        db.commit()
        catalog = discover_full_movie_catalog(db)
        snap = build_catalog_snapshot(catalog, "test-registered@1")
        monkeypatch.setattr(catalog_module, "CATALOG_SNAPSHOT_HISTORY", (snap,))
        found = get_catalog_snapshot("test-registered@1")
        assert found == snap


class TestCatalogSnapshotNotInterchangeableWithTargetSnapshot:
    def test_catalog_snapshot_is_a_distinct_type(self):
        from pipeline.semantic_enrich import TargetSnapshot
        assert CatalogSnapshot is not TargetSnapshot
        assert not issubclass(CatalogSnapshot, TargetSnapshot)
        assert not issubclass(TargetSnapshot, CatalogSnapshot)

    def test_catalog_module_does_not_import_target_snapshot(self):
        import pipeline.catalog as catalog_module
        assert not hasattr(catalog_module, "TargetSnapshot")

    def test_semantic_enrich_module_does_not_import_catalog_snapshot(self):
        import pipeline.semantic_enrich as se_module
        assert not hasattr(se_module, "CatalogSnapshot")

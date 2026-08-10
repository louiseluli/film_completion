"""Tests for pipeline/genre_facets.py — the one authoritative module for
genre provenance semantics (Part 2 Repair R3-2B).

Regression coverage for the confirmed live defect (R3-2A audit):
pipeline/enrich.py's enrich_title() used to merge TMDB genres into
titles.genres (IMDb-canonical storage) — 883/2,380 enriched titles had
non-IMDb genres sitting directly in the canonical column. These tests
verify the replacement architecture: titles.genres stays IMDb-only,
title_enrichment.tmdb_genres/title_wikidata_genres stay source-native,
and title_genres becomes the derived, rebuildable effective-facet layer
that recombines all three without ever contaminating canonical storage.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

import pipeline.genre_facets as gf


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);
        CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
        CREATE TABLE title_wikidata_genres (
            tconst TEXT, genre_qid TEXT, genre_label TEXT
        );
        CREATE TABLE genre_mapping (
            canonical_name TEXT NOT NULL, source TEXT NOT NULL,
            source_id TEXT NOT NULL, source_label TEXT NOT NULL,
            PRIMARY KEY (source, source_id, canonical_name)
        );
    """)
    c.commit()
    return c


class TestNormalizeGenre:
    def test_imdb_alias_normalizes(self):
        assert gf.normalize_genre("Sci-Fi") == "Science Fiction"

    def test_unmapped_passes_through(self):
        assert gf.normalize_genre("Drama") == "Drama"


class TestImdbFacetsPreserveCanonicalSpelling:
    def test_sci_fi_normalizes_to_effective_without_touching_titles_genres(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi,Comedy')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert effective == ["Science Fiction", "Comedy"]

        # titles.genres itself must remain untouched — get_effective_genres
        # is read-only.
        row = conn.execute("SELECT genres FROM titles WHERE tconst='tt1'").fetchone()
        assert row["genres"] == "Sci-Fi,Comedy"


class TestTmdbFacetsMergeAndDedupe:
    def test_tmdb_science_fiction_dedupes_with_imdb_sci_fi(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Science Fiction"]),),
        )
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert effective == ["Science Fiction"]  # not duplicated

    def test_tmdb_only_genre_appears_in_effective_set(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Action')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Action", "War"]),),
        )
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert effective == ["Action", "War"]

    def test_tmdb_genre_via_explicit_crosswalk_preferred_over_alias(self, conn):
        """When genre_mapping has an explicit tmdb crosswalk entry, it
        takes precedence over a raw GENRE_ALIAS lookup."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Sci-Fi & Fantasy"]),),
        )
        conn.execute(
            "INSERT INTO genre_mapping VALUES ('Science Fiction', 'tmdb', '10765a', 'Sci-Fi & Fantasy')"
        )
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert "Science Fiction" in effective

    def test_unrecognized_tmdb_genre_not_in_vocabulary_is_dropped(self, conn):
        """A TMDB genre name with no crosswalk entry and no GENRE_ALIAS
        mapping, that also isn't already a recognized application genre,
        must not be silently invented as a new facet."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Totally Made Up Genre"]),),
        )
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert "Totally Made Up Genre" not in effective
        assert effective == ["Drama"]


class TestWikidataFacetsRequireExplicitMapping:
    def test_mapped_wikidata_qid_appears(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q200092', 'horror film')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Horror', 'wikidata', 'Q200092', 'horror film')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert "Horror" in effective

    def test_unmapped_wikidata_qid_does_not_appear(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q93196', 'Bollywood')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert effective == ["Drama"]
        assert "Bollywood" not in effective


class TestDeterministicOrdering:
    def test_imdb_first_tmdb_second_wikidata_third(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama,Crime')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["War", "Crime"]),),  # Crime already present, War new
        )
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q1', 'x')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q2', 'y')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Zebra', 'wikidata', 'Q1', 'x')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Apple', 'wikidata', 'Q2', 'y')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        # IMDb source order preserved, TMDB addition after, WD tail
        # sorted alphabetically by canonical name (Apple before Zebra).
        assert effective == ["Drama", "Crime", "War", "Apple", "Zebra"]

    def test_wikidata_tail_deterministic_across_repeated_calls(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q9', 'z')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q8', 'a')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Zeta', 'wikidata', 'Q9', 'z')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Alpha', 'wikidata', 'Q8', 'a')")
        conn.commit()

        first = gf.get_effective_genres(conn, "tt1")
        second = gf.get_effective_genres(conn, "tt1")
        assert first == second == ["Drama", "Alpha", "Zeta"]


class TestSyncTitleGenresForTitle:
    def test_persists_effective_facets(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi')")
        conn.execute("CREATE TABLE title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.commit()

        gf.sync_title_genres_for_title(conn, "tt1")

        rows = [r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'")]
        assert rows == ["Science Fiction"]

    def test_idempotent(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Action,Drama')")
        conn.execute("CREATE TABLE title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.commit()

        gf.sync_title_genres_for_title(conn, "tt1")
        first = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))
        gf.sync_title_genres_for_title(conn, "tt1")
        second = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))

        assert first == second == ["Action", "Drama"]
        count = conn.execute("SELECT COUNT(*) FROM title_genres WHERE tconst='tt1'").fetchone()[0]
        assert count == 2, "must not duplicate rows on repeated sync"

    def test_reflects_removed_genre_on_resync(self, conn):
        """If titles.genres changes (e.g. a canonical repair), a resync
        must drop facets that no longer apply, not just add new ones."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Action,War')")
        conn.execute("CREATE TABLE title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.commit()
        gf.sync_title_genres_for_title(conn, "tt1")
        assert conn.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst='tt1' AND genre='War'"
        ).fetchone()[0] == 1

        conn.execute("UPDATE titles SET genres='Action' WHERE tconst='tt1'")
        gf.sync_title_genres_for_title(conn, "tt1")

        rows = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))
        assert rows == ["Action"]

    def test_does_not_mutate_source_tables(self, conn):
        """Only title_genres is written; titles/title_enrichment/
        title_wikidata_genres/genre_mapping are read-only inputs."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)", (json.dumps(["War"]),)
        )
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q1', 'x')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Comedy', 'wikidata', 'Q1', 'x')")
        conn.execute("CREATE TABLE title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.commit()

        before_titles = conn.execute("SELECT * FROM titles").fetchall()
        before_te = conn.execute("SELECT * FROM title_enrichment").fetchall()
        before_wd = conn.execute("SELECT * FROM title_wikidata_genres").fetchall()
        before_gm = conn.execute("SELECT * FROM genre_mapping").fetchall()

        gf.sync_title_genres_for_title(conn, "tt1")

        assert conn.execute("SELECT * FROM titles").fetchall() == before_titles
        assert conn.execute("SELECT * FROM title_enrichment").fetchall() == before_te
        assert conn.execute("SELECT * FROM title_wikidata_genres").fetchall() == before_wd
        assert conn.execute("SELECT * FROM genre_mapping").fetchall() == before_gm

    def test_creates_title_genres_table_if_missing(self, conn):
        """Defensive table creation (mirrors migration v3's exact DDL) —
        needed so this works before any migration has run, and so the
        genre repair script's transaction doesn't depend on ordering
        against populate_genre_mapping()."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.commit()
        # No title_genres table created — must not raise.
        gf.sync_title_genres_for_title(conn, "tt1")
        rows = [r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'")]
        assert rows == ["Drama"]


class TestRebuildTitleGenres:
    def test_full_rebuild_from_imdb_only_title(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama,Crime')")
        conn.commit()
        n = gf.rebuild_title_genres(conn)
        assert n == 2
        rows = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres"))
        assert rows == ["Crime", "Drama"]

    def test_full_rebuild_applies_alias_normalization(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi,Film-Noir')")
        conn.commit()
        gf.rebuild_title_genres(conn)
        rows = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))
        assert rows == ["Film Noir", "Science Fiction"]

    def test_full_rebuild_includes_tmdb_and_wikidata(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)", (json.dumps(["War"]),)
        )
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q1', 'x')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Comedy', 'wikidata', 'Q1', 'x')")
        conn.commit()

        gf.rebuild_title_genres(conn)
        rows = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))
        assert rows == ["Comedy", "Drama", "War"]

    def test_full_rebuild_deduplicates(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Science Fiction"]),),
        )
        conn.commit()
        gf.rebuild_title_genres(conn)
        count = conn.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst='tt1'"
        ).fetchone()[0]
        assert count == 1

    def test_unmapped_wikidata_excluded_from_rebuild(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q93196', 'Bollywood')")
        conn.commit()
        gf.rebuild_title_genres(conn)
        rows = [r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'")]
        assert rows == ["Drama"]

    def test_existing_stale_rows_removed(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("CREATE TABLE title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.execute("INSERT INTO title_genres VALUES ('tt1', 'StaleGenreNoLongerValid')")
        conn.commit()

        gf.rebuild_title_genres(conn)

        rows = [r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'")]
        assert rows == ["Drama"]

    def test_second_rebuild_produces_identical_result(self, conn):
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Sci-Fi,Comedy')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)", (json.dumps(["War"]),)
        )
        conn.commit()

        n1 = gf.rebuild_title_genres(conn)
        first = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))
        n2 = gf.rebuild_title_genres(conn)
        second = sorted(r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'"))

        assert n1 == n2
        assert first == second == ["Comedy", "Science Fiction", "War"]

    def test_creates_table_when_missing(self, conn):
        # No title_genres table pre-created at all.
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.commit()
        n = gf.rebuild_title_genres(conn)
        assert n == 1

    def test_tolerates_missing_provider_tables(self, conn):
        """A first-ever build has titles but not yet title_enrichment/
        title_wikidata_genres (pipeline/enrich.py's ensure_schema() has
        never run) — must not raise."""
        bare = sqlite3.connect(":memory:")
        bare.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
        bare.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        bare.commit()
        n = gf.rebuild_title_genres(bare)
        assert n == 1


class TestFirstEverBuildIndexContract:
    def test_ensure_creates_both_pk_and_genre_index(self):
        """R3-2B controller gate section 9: rebuild_title_genres() (used
        by a first-ever pipeline/build_database.py build, before any
        migration has run) must create BOTH the PK/autoindex on
        (tconst, genre) AND idx_title_genres_genre — Discover's filter
        depends on the latter specifically."""
        bare = sqlite3.connect(":memory:")
        bare.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
        bare.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        bare.commit()

        gf.rebuild_title_genres(bare)

        indexes = {r[1] for r in bare.execute("PRAGMA index_list(title_genres)")}
        assert "idx_title_genres_genre" in indexes
        assert any("autoindex" in name for name in indexes), (
            "expected a PK-backed autoindex on (tconst, genre)"
        )

    def test_idempotent_defensive_schema_setup(self):
        """Calling the defensive table/index creation twice must not
        raise (CREATE ... IF NOT EXISTS everywhere)."""
        bare = sqlite3.connect(":memory:")
        bare.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
        bare.commit()
        gf.rebuild_title_genres(bare)  # must not raise
        gf.rebuild_title_genres(bare)  # must not raise
        indexes = {r[1] for r in bare.execute("PRAGMA index_list(title_genres)")}
        assert "idx_title_genres_genre" in indexes


class TestCompoundProviderMappings:
    """R3-2B controller gate section 1/7: genre_mapping's PK is
    (source, source_id, canonical_name) — a deliberate multimap. One
    provider concept (a TMDB source_label, a Wikidata QID) can map to
    MORE than one canonical application facet, and ALL of them must be
    emitted, not silently collapsed to one by a plain dict(). Confirmed
    live: 3 TMDB source_labels and 56 Wikidata QIDs currently do this in
    production."""

    def test_generic_crosswalk_key_with_two_rows_returns_both(self, conn):
        """(A) Exercises the multimap itself directly, not just two
        different provider keys."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Combo Label"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Action', 'tmdb', '999', 'Combo Label')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Adventure', 'tmdb', '999', 'Combo Label')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert "Action" in effective
        assert "Adventure" in effective

    def test_tmdb_action_and_adventure_compound_label(self, conn):
        """(B) Matches the real live TMDB mapping exactly (source_id
        10759, label "Action & Adventure")."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Action & Adventure"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Action', 'tmdb', '10759', 'Action & Adventure')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Adventure', 'tmdb', '10759', 'Action & Adventure')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert {"Action", "Adventure"} <= set(effective)

    def test_tmdb_science_fiction_and_fantasy_compound_label(self, conn):
        """(C) Matches the real live TMDB mapping exactly (source_id
        10765, label "Science Fiction & Fantasy")."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Science Fiction & Fantasy"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Science Fiction', 'tmdb', '10765', 'Science Fiction & Fantasy')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Fantasy', 'tmdb', '10765', 'Science Fiction & Fantasy')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert {"Science Fiction", "Fantasy"} <= set(effective)

    def test_wikidata_q4765076_documentary_and_animation(self, conn):
        """(D) Matches the real live Wikidata mapping exactly."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q4765076', 'animated documentary')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Documentary', 'wikidata', 'Q4765076', 'animated documentary')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Animation', 'wikidata', 'Q4765076', 'animated documentary')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert {"Documentary", "Animation"} <= set(effective)

    def test_dedup_against_imdb_only_adds_the_new_facet(self, conn):
        """(E) IMDb already has Action; TMDB's "Action & Adventure"
        compound label must add only Adventure, not duplicate Action."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Action')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Action & Adventure"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Action', 'tmdb', '10759', 'Action & Adventure')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Adventure', 'tmdb', '10759', 'Action & Adventure')")
        conn.commit()

        effective = gf.get_effective_genres(conn, "tt1")
        assert effective == ["Action", "Adventure"]
        assert effective.count("Action") == 1

    def test_repeated_calls_return_identical_order(self, conn):
        """(F) Deterministic across repeated calls — no reliance on
        unspecified SQLite row order for the multimap construction."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Science Fiction & Fantasy"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Science Fiction', 'tmdb', '10765', 'Science Fiction & Fantasy')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Fantasy', 'tmdb', '10765', 'Science Fiction & Fantasy')")
        conn.commit()

        results = [gf.get_effective_genres(conn, "tt1") for _ in range(5)]
        assert all(r == results[0] for r in results)

    def test_sync_persists_both_compound_facets(self, conn):
        """(G)"""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Action & Adventure"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Action', 'tmdb', '10759', 'Action & Adventure')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Adventure', 'tmdb', '10759', 'Action & Adventure')")
        conn.execute("CREATE TABLE title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.commit()

        gf.sync_title_genres_for_title(conn, "tt1")

        rows = {r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'")}
        assert {"Action", "Adventure"} <= rows

    def test_full_rebuild_persists_both_compound_facets(self, conn):
        """(H)"""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment VALUES ('tt1', ?)",
            (json.dumps(["Action & Adventure"]),),
        )
        conn.execute("INSERT INTO genre_mapping VALUES ('Action', 'tmdb', '10759', 'Action & Adventure')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Adventure', 'tmdb', '10759', 'Action & Adventure')")
        conn.commit()

        gf.rebuild_title_genres(conn)

        rows = {r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt1'")}
        assert {"Action", "Adventure"} <= rows

    def test_mapped_compound_wikidata_facets_discoverable_through_title_genres(self, conn):
        """(I) End-to-end: compound Wikidata mapping survives a full
        rebuild and is queryable exactly like any other title_genres row
        (the shape Discover's filter depends on)."""
        conn.execute("INSERT INTO titles VALUES ('tt1', 'Drama')")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q4765076', 'animated documentary')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Documentary', 'wikidata', 'Q4765076', 'animated documentary')")
        conn.execute("INSERT INTO genre_mapping VALUES ('Animation', 'wikidata', 'Q4765076', 'animated documentary')")
        conn.commit()

        gf.rebuild_title_genres(conn)

        for genre in ("Documentary", "Animation"):
            row = conn.execute(
                "SELECT 1 FROM title_genres WHERE tconst='tt1' AND genre=?", (genre,)
            ).fetchone()
            assert row is not None, f"{genre} not discoverable via title_genres"

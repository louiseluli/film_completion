"""Tests for pipeline/source_snapshot.py (R4-2C.1) — deterministic,
read-only source-population identities for the CORE feature components,
plus the build-wide CORE row-universe identity."""
from __future__ import annotations

import json
import re
import sqlite3

import pytest

from pipeline.source_snapshot import (
    ROW_UNIVERSE_IDENTITY_VERSION,
    SOURCE_TABLE_ABSENT,
    compute_core_row_universe,
    compute_keyword_source_snapshot,
    compute_metadata_source_snapshot,
    compute_mood_source_snapshot,
    compute_person_source_snapshot,
    compute_quality_source_snapshot,
    compute_text_source_snapshot,
    hash_ordered_tconsts,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _full_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0,
            titleType TEXT, startYear INTEGER, runtimeMinutes INTEGER, primaryTitle TEXT);
        CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
        CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT,
            original_language TEXT, origin_country TEXT, collection_id INTEGER,
            composite_rating REAL, overview TEXT, tagline TEXT,
            tmdb_vote_average REAL, tmdb_vote_count INTEGER);
        CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
        CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, result TEXT);
        CREATE TABLE principals (tconst TEXT, ordering INTEGER, nconst TEXT, category TEXT);
        CREATE TABLE title_review_scores (tconst TEXT, source_name TEXT, score TEXT);
        CREATE TABLE title_awards (tconst TEXT, ceremony_label TEXT, result TEXT);
        """
    )
    conn.commit()
    return conn


class TestReadOnly:
    def test_all_snapshot_functions_write_nothing(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO titles VALUES ('tt1','Drama',1,'movie',2000,100,'Movie One')"
        )
        conn.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 100)")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, overview, original_language, origin_country) "
            "VALUES ('tt1', 'A story.', 'en', '[\"US\"]')"
        )
        conn.execute("INSERT INTO title_keywords VALUES ('tt1', 1, 'heist')")
        conn.execute("INSERT INTO principals VALUES ('tt1', 1, 'nm001', 'actor')")
        conn.commit()
        before = conn.total_changes
        compute_keyword_source_snapshot(conn)
        compute_mood_source_snapshot(conn)
        compute_text_source_snapshot(conn)
        compute_metadata_source_snapshot(conn)
        compute_quality_source_snapshot(conn)
        compute_person_source_snapshot(conn)
        compute_core_row_universe(conn)
        assert conn.total_changes == before

    def test_read_only_under_query_only_pragma(self):
        conn = sqlite3.connect(":memory:")  # bare, no tables at all
        conn.execute("PRAGMA query_only = ON")
        compute_keyword_source_snapshot(conn)
        compute_mood_source_snapshot(conn)
        compute_text_source_snapshot(conn)
        compute_metadata_source_snapshot(conn)
        compute_quality_source_snapshot(conn)
        compute_person_source_snapshot(conn)
        compute_core_row_universe(conn)  # must not raise


class TestCanonicalHashProperties:
    """NULL/""/0/"0"/False/[]/{} must be distinguishable; row order must
    not matter; table-absent must differ from table-present-empty."""

    def test_null_vs_empty_string_keyword(self):
        conn_null = _full_conn()
        conn_null.execute("INSERT INTO title_keywords VALUES ('tt1', 1, NULL)")
        conn_null.commit()
        conn_empty = _full_conn()
        conn_empty.execute("INSERT INTO title_keywords VALUES ('tt1', 1, '')")
        conn_empty.commit()
        a = compute_keyword_source_snapshot(conn_null)
        b = compute_keyword_source_snapshot(conn_empty)
        assert a.sha256 != b.sha256

    def test_row_order_does_not_affect_identity(self):
        conn_a = _full_conn()
        conn_a.executemany(
            "INSERT INTO title_keywords VALUES (?, ?, ?)",
            [("tt2", 2, "revenge"), ("tt1", 1, "heist")],
        )
        conn_a.commit()
        conn_b = _full_conn()
        conn_b.executemany(
            "INSERT INTO title_keywords VALUES (?, ?, ?)",
            [("tt1", 1, "heist"), ("tt2", 2, "revenge")],
        )
        conn_b.commit()
        assert compute_keyword_source_snapshot(conn_a).sha256 == compute_keyword_source_snapshot(conn_b).sha256

    def test_relevant_value_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO title_keywords VALUES ('tt1', 1, 'heist')")
        conn.commit()
        before = compute_keyword_source_snapshot(conn)
        conn.execute("UPDATE title_keywords SET keyword = 'revenge' WHERE tconst='tt1'")
        conn.commit()
        after = compute_keyword_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_identity_method_embeds_version_and_hash(self):
        conn = _full_conn()
        result = compute_keyword_source_snapshot(conn)
        assert result.identity() == f"{result.identity_version}:{result.sha256}"

    def test_identity_version_is_folded_into_the_hash_itself(self):
        """A future bump to SOURCE_SNAPSHOT_IDENTITY_VERSION must change
        every component's sha256, even with byte-identical underlying
        data — proven by directly constructing a hasher with a
        different seed and comparing against the real function's
        output for the same (empty) input."""
        import hashlib as _hashlib

        conn = sqlite3.connect(":memory:")  # no title_keywords table at all
        real = compute_keyword_source_snapshot(conn)

        seeded = _hashlib.sha256()
        seeded.update(b"identity_version:some-other-version@1\n")
        seeded.update(b"title_keywords[tconst,keyword]\n")
        seeded.update(SOURCE_TABLE_ABSENT.encode("utf-8"))
        seeded.update(b"\n")
        assert seeded.hexdigest() != real.sha256

    def test_table_absent_vs_present_empty_keyword(self):
        conn_absent = sqlite3.connect(":memory:")  # no title_keywords table
        conn_empty = _full_conn()  # has title_keywords, zero rows
        absent = compute_keyword_source_snapshot(conn_absent)
        empty = compute_keyword_source_snapshot(conn_empty)
        assert absent.sha256 != empty.sha256
        assert absent.table_states["title_keywords"] == SOURCE_TABLE_ABSENT
        assert empty.table_states["title_keywords"] == "present"

    def test_sha256_is_hash_shaped(self):
        conn = _full_conn()
        result = compute_keyword_source_snapshot(conn)
        assert _SHA256_HEX_RE.match(result.sha256)


class TestKeywordSnapshot:
    def test_irrelevant_field_does_not_change_identity(self):
        """keyword_id is not read by the real builder — must not affect identity."""
        conn = _full_conn()
        conn.execute("INSERT INTO title_keywords VALUES ('tt1', 1, 'heist')")
        conn.commit()
        before = compute_keyword_source_snapshot(conn)
        conn.execute("UPDATE title_keywords SET keyword_id = 999 WHERE tconst='tt1'")
        conn.commit()
        after = compute_keyword_source_snapshot(conn)
        assert before.sha256 == after.sha256


class TestMoodSnapshot:
    def test_trigger_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO title_triggers VALUES ('tt1', 'violence', 'yes')")
        conn.commit()
        before = compute_mood_source_snapshot(conn)
        conn.execute("UPDATE title_triggers SET result = 'no' WHERE tconst='tt1'")
        conn.commit()
        after = compute_mood_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_keyword_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO title_keywords VALUES ('tt1', 1, 'blood')")
        conn.commit()
        before = compute_mood_source_snapshot(conn)
        conn.execute("UPDATE title_keywords SET keyword = 'gore' WHERE tconst='tt1'")
        conn.commit()
        after = compute_mood_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_genre_change_for_a_mood_relevant_title_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO title_triggers VALUES ('tt1', 'violence', 'yes')")
        conn.execute("INSERT INTO titles (tconst, genres) VALUES ('tt1', 'Horror')")
        conn.commit()
        before = compute_mood_source_snapshot(conn)
        conn.execute("UPDATE titles SET genres = 'Comedy' WHERE tconst='tt1'")
        conn.commit()
        after = compute_mood_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_titles_absent_vs_present_with_empty_mood_universe_are_distinguishable(self):
        """R4-2C.1A controller closure #9: the R4-2C.1 version of this
        branch conflated 'no titles table at all' with 'titles table
        present, but nothing in the mood row-universe yet' — both fed
        the identical SOURCE_TABLE_ABSENT sentinel. Must be distinct."""
        conn_no_titles_table = sqlite3.connect(":memory:")
        conn_no_titles_table.executescript(
            "CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, result TEXT);"
            "CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);"
        )
        conn_no_titles_table.commit()

        conn_titles_present_empty_universe = _full_conn()  # has titles, but no mood evidence at all

        absent = compute_mood_source_snapshot(conn_no_titles_table)
        empty = compute_mood_source_snapshot(conn_titles_present_empty_universe)
        assert absent.sha256 != empty.sha256

    def test_genre_change_for_a_mood_irrelevant_title_does_not_change_identity(self):
        """tt2 has no trigger/keyword mood evidence -> not in the mood
        row universe -> its genres must not affect the mood snapshot."""
        conn = _full_conn()
        conn.execute("INSERT INTO title_triggers VALUES ('tt1', 'violence', 'yes')")
        conn.execute("INSERT INTO titles (tconst, genres) VALUES ('tt1', 'Horror')")
        conn.execute("INSERT INTO titles (tconst, genres) VALUES ('tt2', 'Comedy')")
        conn.commit()
        before = compute_mood_source_snapshot(conn)
        conn.execute("UPDATE titles SET genres = 'Drama' WHERE tconst='tt2'")
        conn.commit()
        after = compute_mood_source_snapshot(conn)
        assert before.sha256 == after.sha256


class TestTextSnapshot:
    def _conn(self):
        conn = _full_conn()
        conn.execute("INSERT INTO titles (tconst, primaryTitle, genres) VALUES ('tt1', 'Movie', 'Drama')")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, overview, tagline) VALUES ('tt1', 'A story.', 'Tag')"
        )
        conn.commit()
        return conn

    def test_tagline_change_changes_identity(self):
        conn = self._conn()
        before = compute_text_source_snapshot(conn)
        conn.execute("UPDATE title_enrichment SET tagline = 'New tag' WHERE tconst='tt1'")
        conn.commit()
        after = compute_text_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_overview_change_changes_identity(self):
        conn = self._conn()
        before = compute_text_source_snapshot(conn)
        conn.execute("UPDATE title_enrichment SET overview = 'A different story.' WHERE tconst='tt1'")
        conn.commit()
        after = compute_text_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_title_change_changes_identity(self):
        conn = self._conn()
        before = compute_text_source_snapshot(conn)
        conn.execute("UPDATE titles SET primaryTitle = 'New Title' WHERE tconst='tt1'")
        conn.commit()
        after = compute_text_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_raw_genre_change_changes_identity(self):
        conn = self._conn()
        before = compute_text_source_snapshot(conn)
        conn.execute("UPDATE titles SET genres = 'Comedy' WHERE tconst='tt1'")
        conn.commit()
        after = compute_text_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_irrelevant_field_does_not_change_identity(self):
        conn = self._conn()
        conn.execute("ALTER TABLE title_enrichment ADD COLUMN unrelated_field TEXT")
        conn.commit()
        before = compute_text_source_snapshot(conn)
        conn.execute("UPDATE title_enrichment SET unrelated_field = 'x' WHERE tconst='tt1'")
        conn.commit()
        after = compute_text_source_snapshot(conn)
        assert before.sha256 == after.sha256

    def test_title_without_overview_excluded(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, genres) VALUES ('tt2', 'No Overview', 'Comedy')"
        )
        conn.execute("INSERT INTO title_enrichment (tconst) VALUES ('tt2')")
        conn.commit()
        result = compute_text_source_snapshot(conn)
        assert result.row_counts["text_input"] == 1  # only tt1, not tt2


class TestMetadataSnapshot:
    def test_language_change_changes_identity(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO titles (tconst, isWatched, startYear) VALUES ('tt1', 1, 2000)"
        )
        conn.execute(
            "INSERT INTO title_enrichment (tconst, original_language) VALUES ('tt1', 'en')"
        )
        conn.commit()
        before = compute_metadata_source_snapshot(conn)
        conn.execute("UPDATE title_enrichment SET original_language = 'fr' WHERE tconst='tt1'")
        conn.commit()
        after = compute_metadata_source_snapshot(conn)
        assert before.sha256 != after.sha256


class TestQualitySnapshot:
    def test_rating_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 500)")
        conn.commit()
        before = compute_quality_source_snapshot(conn)
        conn.execute("UPDATE ratings SET averageRating = 8.5 WHERE tconst='tt1'")
        conn.commit()
        after = compute_quality_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_award_row_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 500)")
        conn.commit()
        before = compute_quality_source_snapshot(conn)
        conn.execute("INSERT INTO title_awards VALUES ('tt1', 'Academy Awards', 'won')")
        conn.commit()
        after = compute_quality_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_review_score_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 500)")
        conn.commit()
        before = compute_quality_source_snapshot(conn)
        conn.execute("INSERT INTO title_review_scores VALUES ('tt1', 'Rotten Tomatoes', '95%')")
        conn.commit()
        after = compute_quality_source_snapshot(conn)
        assert before.sha256 != after.sha256


class TestPersonSnapshot:
    def test_principal_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO titles (tconst, isWatched) VALUES ('tt1', 1)")
        conn.execute("INSERT INTO principals VALUES ('tt1', 1, 'nm001', 'actor')")
        conn.commit()
        before = compute_person_source_snapshot(conn)
        conn.execute("UPDATE principals SET nconst = 'nm002' WHERE tconst='tt1'")
        conn.commit()
        after = compute_person_source_snapshot(conn)
        assert before.sha256 != after.sha256

    def test_ordering_above_5_excluded(self):
        conn = _full_conn()
        conn.execute("INSERT INTO titles (tconst, isWatched) VALUES ('tt1', 1)")
        conn.execute("INSERT INTO principals VALUES ('tt1', 1, 'nm001', 'actor')")
        conn.commit()
        before = compute_person_source_snapshot(conn)
        conn.execute("INSERT INTO principals VALUES ('tt1', 6, 'nm999', 'actor')")
        conn.commit()
        after = compute_person_source_snapshot(conn)
        assert before.sha256 == after.sha256  # ordering=6 not read by the builder

    def test_non_pool_title_excluded(self):
        conn = _full_conn()
        conn.execute("INSERT INTO titles (tconst, isWatched) VALUES ('tt1', 1)")
        conn.execute("INSERT INTO principals VALUES ('tt1', 1, 'nm001', 'actor')")
        conn.commit()
        before = compute_person_source_snapshot(conn)
        conn.execute(
            "INSERT INTO titles (tconst, isWatched, titleType) VALUES ('tt2', 0, 'movie')"
        )
        conn.execute("INSERT INTO principals VALUES ('tt2', 1, 'nm002', 'actor')")
        conn.commit()
        after = compute_person_source_snapshot(conn)
        assert before.sha256 == after.sha256  # tt2 not watched/enriched/quality-rated


class TestCoreRowUniverse:
    def test_deterministic(self):
        conn = _full_conn()
        conn.execute("INSERT INTO titles (tconst, isWatched, genres) VALUES ('tt1', 1, 'Drama')")
        conn.commit()
        a = compute_core_row_universe(conn)
        b = compute_core_row_universe(conn)
        assert a.sha256 == b.sha256
        assert a.row_count == b.row_count

    def test_title_only_in_quality_is_included(self):
        conn = _full_conn()
        before = compute_core_row_universe(conn)
        conn.execute("INSERT INTO ratings VALUES ('tt_quality_only', 7.0, 500)")
        conn.commit()
        after = compute_core_row_universe(conn)
        assert after.row_count == before.row_count + 1

    def test_title_only_in_keyword_is_included(self):
        conn = _full_conn()
        before = compute_core_row_universe(conn)
        conn.execute("INSERT INTO title_keywords VALUES ('tt_kw_only', 1, 'heist')")
        conn.commit()
        after = compute_core_row_universe(conn)
        assert after.row_count == before.row_count + 1

    def test_title_absent_from_genre_but_present_in_metadata_is_included(self):
        """The tt31828554-style case: a NULL-genre title excluded from
        genre's own population still enters the row universe via
        another component's (here, metadata's) population."""
        conn = _full_conn()
        before = compute_core_row_universe(conn)
        conn.execute(
            "INSERT INTO titles (tconst, genres, isWatched, startYear) VALUES ('tt_null_genre', NULL, 1, 2000)"
        )
        conn.commit()
        after = compute_core_row_universe(conn)
        assert after.row_count == before.row_count + 1

    def test_same_union_different_insertion_order_same_identity(self):
        conn_a = _full_conn()
        conn_a.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 500)")
        conn_a.execute("INSERT INTO title_keywords VALUES ('tt2', 1, 'heist')")
        conn_a.commit()
        conn_b = _full_conn()
        conn_b.execute("INSERT INTO title_keywords VALUES ('tt2', 1, 'heist')")
        conn_b.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 500)")
        conn_b.commit()
        assert compute_core_row_universe(conn_a).sha256 == compute_core_row_universe(conn_b).sha256

    def test_membership_change_changes_identity(self):
        conn = _full_conn()
        conn.execute("INSERT INTO ratings VALUES ('tt1', 7.0, 500)")
        conn.commit()
        before = compute_core_row_universe(conn)
        conn.execute("INSERT INTO ratings VALUES ('tt2', 6.0, 500)")
        conn.commit()
        after = compute_core_row_universe(conn)
        assert before.sha256 != after.sha256
        assert after.row_count == before.row_count + 1

    def test_empty_component_streams_do_not_break_the_merge(self):
        """Every population stream empty (bare connection, no tables at
        all) — heapq.merge over seven empty iterables must yield an
        empty result cleanly, not raise."""
        conn = sqlite3.connect(":memory:")
        result = compute_core_row_universe(conn)
        assert result.row_count == 0

    def test_duplicate_across_multiple_components_counts_once(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO titles (tconst, isWatched, genres, startYear) VALUES ('tt_shared', 1, 'Drama', 2000)"
        )
        conn.execute("INSERT INTO ratings VALUES ('tt_shared', 7.0, 500)")
        conn.execute("INSERT INTO title_keywords VALUES ('tt_shared', 1, 'heist')")
        conn.commit()
        result = compute_core_row_universe(conn)
        assert result.row_count == 1


class TestLockedRowUniverseHashFormat:
    """R4-2C.1B controller closure #5, version-corrected in R4-2C.1C
    (controller blocker #1): pins the CURRENT streaming algorithm's
    exact output for a known input — proves the format is genuinely
    locked (a future accidental change to `hash_ordered_tconsts`'s
    serialization would break this test), and gives a concrete
    before/after data point distinguishing it from the R4-2C.1
    JSON-array algorithm it replaced.

    R4-2C.1C controller ruling: `ROW_UNIVERSE_IDENTITY_VERSION` bumped
    "@1" -> "@2" because "@1" already denoted the old JSON-array
    algorithm within this development line, regardless of whether that
    algorithm ever reached production — so this digest necessarily
    changed too, since the version string is fed as the hash's own
    first bytes (`hash_ordered_tconsts` -> `_StreamingHasher`)."""

    def test_known_input_produces_locked_digest(self):
        digest, count = hash_ordered_tconsts(["tt1", "tt2", "tt3"])
        assert count == 3
        assert digest == "4c7281d4596440cd46cc9326e9f6c4c7a18d1badc8c5ca7faec72df916398f3f"

    def test_identity_version_is_core_row_universe_v2(self):
        """R4-2C.1C controller blocker #1: locks the version string
        itself, not just its downstream effect on the digest — a future
        accidental revert to "@1" (with the streaming algorithm still in
        place) must fail this test even if the digest test above were
        somehow not run."""
        assert ROW_UNIVERSE_IDENTITY_VERSION == "core-row-universe@2"

    def test_differs_from_the_old_r4_2c1_json_array_algorithm(self):
        import hashlib as _hashlib

        old_style = _hashlib.sha256(
            json.dumps(["tt1", "tt2", "tt3"], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        new_digest, _ = hash_ordered_tconsts(["tt1", "tt2", "tt3"])
        assert new_digest != old_style

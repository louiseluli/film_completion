"""Tests for pipeline/enrich.py's complete_person_filmography() after
Part 2 Repair R3-1: it must write supplemental filmography credits to
title_supplemental_credits, never to the IMDb-canonical `principals`
table, preserving TMDB's own source-native metadata (movie id, credit
id when present, cast billing order, raw crew job text) instead of
discarding it as the pre-R3-1 code did, and must not commit internally
(the caller owns the transaction).

Regression coverage for the confirmed live defect (Part 2B/R3-1A audit):
this function used to INSERT directly into `principals` — 203 rows
across 201 titles and 11 people were found there with job always NULL,
characters matching TMDB's exact single-element-JSON-list shape, and
ordering = MAX(existing)+1 (TMDB's own order value computed but
discarded).
"""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from db_migrations import apply_migrations


def _movie_credits(*, cast=None, crew=None) -> dict:
    return {"id": 555, "movie_credits": {"cast": cast or [], "crew": crew or []}}


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, genres TEXT);
        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
        CREATE TABLE principals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL, nconst TEXT NOT NULL,
            ordering INTEGER, category TEXT, job TEXT, characters TEXT
        );
        CREATE INDEX idx_principals_nc ON principals(nconst);
        CREATE INDEX idx_principals_tc ON principals(tconst);
    """)
    c.execute("INSERT INTO titles VALUES ('tt0001','Movie One','Drama')")
    c.execute("INSERT INTO titles VALUES ('tt0002','Movie Two','Comedy')")
    c.execute("INSERT INTO persons VALUES ('nm0001','Test Person')")
    c.commit()
    apply_migrations(c)  # creates title_supplemental_credits (v6) + earlier tables
    enrich.ensure_schema(c)  # creates title_enrichment/person_enrichment
    c.execute(
        "INSERT INTO person_enrichment (nconst, tmdb_id) VALUES ('nm0001', 555)"
    )
    c.execute(
        "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0001', 9001)"
    )
    c.commit()
    return c


def _patched(conn):
    return mock.patch.object(
        enrich, "tmdb_movie_external_ids",
        side_effect=lambda mid: {"imdb_id": "tt0002"} if mid == 9002 else None,
    )


class TestWritesSupplementalNotPrincipals:
    def test_no_insert_into_principals(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 0}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")

        assert conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0] == 0

    def test_new_row_goes_into_supplemental_table(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 0}]
        )):
            added = enrich.complete_person_filmography(conn, "nm0001")

        assert added == 1
        rows = conn.execute("SELECT * FROM title_supplemental_credits").fetchall()
        assert len(rows) == 1
        assert rows[0]["tconst"] == "tt0001"
        assert rows[0]["nconst"] == "nm0001"

    def test_principals_row_count_unchanged_when_titles_preexist(self, conn):
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category) "
            "VALUES ('tt0003','nm9999',1,'actor')"
        )
        conn.commit()
        before = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]

        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 0}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")

        after = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        assert after == before


class TestSourceNativeMetadata:
    def test_source_is_tmdb(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 0}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT source FROM title_supplemental_credits").fetchone()
        assert row["source"] == "tmdb"

    def test_source_title_id_captured(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 0}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT source_title_id FROM title_supplemental_credits").fetchone()
        assert row["source_title_id"] == "9001"

    def test_source_credit_id_captured_when_present(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 0, "credit_id": "abc123"}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT source_credit_id FROM title_supplemental_credits").fetchone()
        assert row["source_credit_id"] == "abc123"

    def test_source_order_captured_for_cast(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero", "order": 3}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT source_order FROM title_supplemental_credits").fetchone()
        assert row["source_order"] == 3

    def test_crew_raw_job_preserved_despite_category_normalization(self, conn):
        with _patched(conn), mock.patch.object(
            enrich, "tmdb_person_detail", return_value=_movie_credits(
                crew=[{"id": 9002, "job": "Executive Producer", "credit_id": "xyz"}]
            )
        ):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute(
            "SELECT category, job FROM title_supplemental_credits WHERE tconst='tt0002'"
        ).fetchone()
        assert row["category"] == "producer"  # normalized, unchanged behavior
        assert row["job"] == "Executive Producer"  # raw TMDB text preserved

    def test_category_mapping_unchanged_from_current_behavior(self, conn):
        with _patched(conn), mock.patch.object(
            enrich, "tmdb_person_detail", return_value=_movie_credits(
                crew=[{"id": 9002, "job": "Director"}]
            )
        ):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute(
            "SELECT category FROM title_supplemental_credits WHERE tconst='tt0002'"
        ).fetchone()
        assert row["category"] == "director"

    def test_characters_representation_unchanged(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero"}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT characters FROM title_supplemental_credits").fetchone()
        assert row["characters"] == '["Hero"]'

    def test_recorded_at_populated(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero"}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT recorded_at FROM title_supplemental_credits").fetchone()
        assert row["recorded_at"]  # non-empty

    def test_origin_correct(self, conn):
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero"}]
        )):
            enrich.complete_person_filmography(conn, "nm0001")
        row = conn.execute("SELECT origin FROM title_supplemental_credits").fetchone()
        assert row["origin"] == "person_filmography_completion"


class TestDuplicatePrevention:
    def test_existing_canonical_person_title_prevents_supplemental_insertion(self, conn):
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category) "
            "VALUES ('tt0001','nm0001',1,'actor')"
        )
        conn.commit()

        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero"}]
        )):
            added = enrich.complete_person_filmography(conn, "nm0001")

        assert added == 0
        assert conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0] == 0

    def test_existing_supplemental_person_title_prevents_duplicate_insertion(self, conn):
        conn.execute("""
            INSERT INTO title_supplemental_credits
            (tconst,nconst,category,job,characters,source,source_title_id,
             source_credit_id,source_order,origin,recorded_at)
            VALUES ('tt0001','nm0001','actor',NULL,'["Old"]','tmdb','9001',
                    NULL,NULL,'person_filmography_completion','2020-01-01')
        """)
        conn.commit()

        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero"}]
        )):
            added = enrich.complete_person_filmography(conn, "nm0001")

        assert added == 0
        assert conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0] == 1


class TestDoesNotCommit:
    def test_function_itself_does_not_commit(self, conn):
        """Uses a real rollback, not a mock of conn.commit — proves the
        row is genuinely uncommitted, not merely that commit() wasn't
        called."""
        with mock.patch.object(enrich, "tmdb_person_detail", return_value=_movie_credits(
            cast=[{"id": 9001, "character": "Hero"}]
        )):
            added = enrich.complete_person_filmography(conn, "nm0001")

        assert added == 1
        # Visible within the same connection/transaction before rollback.
        assert conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0] == 1

        conn.rollback()

        assert conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0] == 0

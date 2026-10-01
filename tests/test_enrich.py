"""Tests for the pipeline/enrich.py force-refresh data-loss fix.

Regression coverage for: a --force re-enrichment used to unconditionally
overwrite an existing title_enrichment/person_enrichment row with an
almost-empty record whenever the TMDB re-fetch failed (rate limit, outage,
delisted title, ...), silently destroying previously-good data. It should
now keep the existing row instead.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

import pipeline.enrich as enrich
from config import ENRICHMENT_STALE_DAYS


def _tmdb_find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _tmdb_detail(tmdb_id: int) -> dict:
    return {
        "id": tmdb_id,
        "overview": "A thrilling story about a hero.",
        "tagline": "Nothing is as it seems.",
        "poster_path": "/poster.jpg",
        "backdrop_path": "/backdrop.jpg",
        "belongs_to_collection": None,
        "budget": 1_000_000,
        "revenue": 5_000_000,
        "spoken_languages": [{"iso_639_1": "en", "english_name": "English"}],
        "genres": [{"name": "Action"}],
        "origin_country": ["US"],
        "original_language": "en",
        "vote_average": 7.5,
        "vote_count": 1234,
        "popularity": 42.0,
        "external_ids": {"wikidata_id": "Q12345"},
        "keywords": {"keywords": [{"id": 1, "name": "hero"}]},
        "images": {"backdrops": [], "posters": [], "logos": []},
        "recommendations": {"results": []},
    }


def _tmdb_person_detail(tmdb_id: int) -> dict:
    return {
        "id": tmdb_id,
        "profile_path": "/profile.jpg",
        "biography": "A celebrated filmmaker.",
        "birthday": "1970-01-01",
        "deathday": None,
        "gender": 2,
        "also_known_as": ["Alias"],
        "place_of_birth": "Nowhere",
        "homepage": None,
        "images": {"profiles": []},
    }


@pytest.fixture()
def enrich_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    # Tables owned by pipeline/build_database.py that enrich.py reads from.
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY,
            primaryTitle TEXT,
            genres TEXT,
            startYear INTEGER
        );
        CREATE TABLE title_akas (
            titleId TEXT,
            language TEXT
        );
        CREATE TABLE persons (
            nconst TEXT PRIMARY KEY,
            primaryName TEXT
        );
        CREATE TABLE title_genres (
            tconst TEXT NOT NULL,
            genre  TEXT NOT NULL,
            PRIMARY KEY (tconst, genre)
        );
    """)
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
        ("tt0000001", "Alpha Movie", "Action,Drama"),
    )
    conn.execute(
        "INSERT INTO persons (nconst, primaryName) VALUES (?, ?)",
        ("nm0000001", "Some Director"),
    )
    conn.commit()

    enrich.ensure_schema(conn)
    yield conn
    conn.close()


class TestEnrichTitleForceOverwriteGuard:
    def test_successful_enrich_stores_tmdb_data(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        assert result is not None
        assert result["tmdb_id"] == 999
        assert result["overview"] == "A thrilling story about a hero."
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["overview"] == "A thrilling story about a hero."
        assert row["poster_path"] == "/poster.jpg"

    def test_force_refetch_failure_keeps_existing_data(self, enrich_db):
        """A --force re-run whose TMDB /find call fails (source failure)
        must not blank out good data — and, per the Batch 3B-F1 fix, must
        no longer stamp enriched_at either. The old contract fabricated a
        'success' return here; the corrected contract returns None
        (source failure) while leaving the existing row untouched."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")
        original_row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())

        # Re-run with --force, but this time TMDB's /find call fails
        # outright (rate limit, outage, transport error, ...).
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None) as m_find,
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is None, "source failure must report failure, not a fabricated success"
        m_ddd.assert_not_called()
        row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())
        assert row == original_row, "a source failure must leave the existing row byte-for-byte unchanged"
        assert row["tmdb_id"] == 999, "Existing tmdb_id was wiped by a failed re-fetch"
        assert row["overview"] == "A thrilling story about a hero.", (
            "Existing overview was wiped by a failed re-fetch"
        )
        assert row["poster_path"] == "/poster.jpg"
        assert row["enriched_at"] == original_row["enriched_at"], "no fake freshness on a failed refresh"

    def test_find_source_failure_with_no_existing_row_creates_nothing(self, enrich_db):
        """A brand-new title whose /find call fails outright (source
        failure — not a genuine no-match) must get NO title_enrichment
        row at all: there's nothing to preserve, and nothing to fabricate
        either. Renamed/corrected from the old
        'stores_blank_record'-on-None test, which conflated a /find
        source failure with a genuine no-match (see
        test_genuine_no_match_with_no_existing_row_stores_durable_cache
        for the actual no-match case)."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is None
        m_ddd.assert_not_called()
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is None
        assert enrich_db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0] == 0

    def test_genuine_no_match_with_no_existing_row_stores_durable_cache(self, enrich_db):
        """A genuinely successful /find response with zero movie_results
        IS a legitimate durable identity/no-match cache — but it is NOT
        full enrichment, so enriched_at must stay NULL, never `now`. And
        (Batch 3B-F1.1) it must be a minimal row — real SQL NULL, not
        fabricated ""/"[]" TMDB metadata implying an empty-but-real
        response for a movie that doesn't exist on TMDB at all."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] is None
        assert result["overview"] is None
        assert result["enriched_at"] is None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] is None
        assert row["enriched_at"] is None
        for col in (
            "overview", "tagline", "poster_path", "backdrop_path",
            "spoken_languages", "tmdb_genres", "origin_country",
            "original_language", "tmdb_vote_average", "tmdb_vote_count",
            "tmdb_popularity", "wikidata_id",
        ):
            assert row[col] is None, f"{col} should be real SQL NULL, not fabricated empty metadata"

    def test_tv_result_is_refused_not_silently_mismapped_through_movie_detail(self, enrich_db):
        """The same movie_results-only bug fixed in resolve_title_tmdb_
        identity existed here independently: this path's whole detail-
        extraction block (collection, budget, revenue, release_dates
        certifications) is movie-shaped, so a TV match must never reach
        tmdb_movie_detail (a different, unrelated id namespace -- it
        could coincidentally return a real, WRONG movie). No write is
        made; TV detail support here is scoped future work."""
        with mock.patch.object(
            enrich, "tmdb_find_by_imdb",
            return_value={"movie_results": [], "tv_results": [{"id": 4321}]},
        ), mock.patch.object(enrich, "tmdb_movie_detail", side_effect=AssertionError("must not be called")):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)
        assert result is None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is None


class TestEnrichTitleTmdbCompletionSemantics:
    """Batch 3B-F1: regression coverage for the `enriched_at` completion-
    semantics fix. Production hit exactly this bug 18 times — a
    title_enrichment row with enriched_at set but tmdb_id NULL, which
    pipeline.data_hygiene.find_tmdb_contradictions correctly treats as
    DIRTY. These tests prove the historical bug can no longer be
    reproduced through enrich_title(), and that legitimate preserved/
    cached states remain exactly what the contract says they should be."""

    def test_detail_source_failure_with_no_existing_row_creates_nothing(self, enrich_db):
        """/find matches, but the detail fetch itself fails: not full
        enrichment (no enriched_at), and per this batch's instructions
        not even an identity-cache write — that's resolve_title_tmdb_identity's
        job, not this legacy path's."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is None
        m_ddd.assert_not_called()
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is None
        assert enrich_db.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0] == 0

    def test_semantic_only_existing_row_preserved_on_detail_failure(self, enrich_db):
        """Existing row: real tmdb_id, enriched_at NULL (semantic-only),
        semantic fields populated. A forced detail-fetch failure must
        preserve it exactly — tmdb_id, semantic fields, and the NULL
        enriched_at all untouched."""
        enrich_db.execute(
            """INSERT INTO title_enrichment
               (tconst, tmdb_id, overview, tmdb_genres, enriched_at)
               VALUES (?, 555, 'Semantic overview.', '["Action"]', NULL)""",
            ("tt0000001",),
        )
        enrich_db.commit()
        original_row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(555)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is None
        m_ddd.assert_not_called()
        row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())
        assert row == original_row
        assert row["tmdb_id"] == 555
        assert row["overview"] == "Semantic overview."
        assert row["enriched_at"] is None

    def test_full_existing_row_preserved_on_refresh_failure(self, enrich_db):
        """Existing row: real tmdb_id, enriched_at = an old timestamp,
        full fields + child rows present. A forced /find failure must
        preserve the row AND its children exactly — no fake freshness."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")
        old_timestamp = "2020-01-01T00:00:00+00:00"
        enrich_db.execute(
            "UPDATE title_enrichment SET enriched_at = ? WHERE tconst = ?",
            (old_timestamp, "tt0000001"),
        )
        enrich_db.commit()
        original_row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())
        original_keywords = [
            dict(r) for r in enrich_db.execute(
                "SELECT * FROM title_keywords WHERE tconst = ? ORDER BY keyword_id", ("tt0000001",)
            ).fetchall()
        ]

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is None
        m_ddd.assert_not_called()
        row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())
        assert row == original_row
        assert row["enriched_at"] == old_timestamp, "no fake freshness on a failed refresh"
        keywords = [
            dict(r) for r in enrich_db.execute(
                "SELECT * FROM title_keywords WHERE tconst = ? ORDER BY keyword_id", ("tt0000001",)
            ).fetchall()
        ]
        assert keywords == original_keywords

    def test_full_existing_row_preserved_on_fresh_no_match(self, enrich_db):
        """Existing row: real tmdb_id, full data. A forced refresh whose
        /find call SUCCEEDS but now reports no match must not downgrade
        the good existing row — preserved exactly, tmdb_id and
        enriched_at both untouched."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")
        original_row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] == 999
        m_ddd.assert_not_called()
        row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())
        assert row == original_row, "a later /find disagreement must never downgrade good cached data"
        assert row["tmdb_id"] == 999
        assert row["enriched_at"] == original_row["enriched_at"]

    def test_successful_full_detail_unchanged(self, enrich_db):
        """The success path itself must not regress: real detail success
        still sets tmdb_id/enriched_at and writes every child table."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        assert result["tmdb_id"] == 999
        assert result["enriched_at"] is not None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["enriched_at"] is not None
        kw = enrich_db.execute(
            "SELECT COUNT(*) FROM title_keywords WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert kw == 1

    def test_hygiene_detector_still_catches_a_manually_constructed_bad_row(self, enrich_db):
        """We are repairing the producer (enrich_title) and, separately,
        the historical rows — not normalizing the bad state as
        acceptable. find_tmdb_contradictions must still flag it."""
        import pipeline.data_hygiene as dh

        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, NULL, '2020-01-01T00:00:00+00:00')",
            ("tt0000001",),
        )
        enrich_db.commit()
        out = dh.find_tmdb_contradictions(enrich_db, ["tt0000001"])
        assert len(out) == 1
        assert out[0].source == "tmdb_full_detail"
        assert "tmdb_id is NULL" in out[0].description

    def test_hygiene_detector_accepts_a_valid_durable_no_match_as_clean(self, enrich_db):
        """The other half of the same proof: a legitimate durable
        no-match (tmdb_id NULL, enriched_at also NULL) must NOT be
        flagged — only the tmdb_id-NULL/enriched_at-NOT-NULL combination
        is a contradiction."""
        import pipeline.data_hygiene as dh

        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, NULL, NULL)",
            ("tt0000001",),
        )
        enrich_db.commit()
        assert dh.find_tmdb_contradictions(enrich_db, ["tt0000001"]) == []


class TestEnrichTitleDurableNoMatchCache:
    """Batch 3B-F1.1: closing the cache-contract gap F1 left open — a
    durable TMDB no-match (tmdb_id NULL, enriched_at NULL) must actually
    prevent repeat /find calls on ordinary enrich_title(force=False)
    runs, or "durable cache" was just a description, not a behavior.
    Load-bearing at 892,060-title scale: every no-match title must be
    query-once, not query-every-pass."""

    def test_second_ordinary_call_makes_zero_find_calls(self, enrich_db):
        # Call 1: first-ever genuine no-match creates the durable cache.
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result1 = enrich.enrich_title(enrich_db, "tt0000001")
        assert result1["tmdb_id"] is None
        assert result1["enriched_at"] is None

        # Call 2: ordinary force=False call must not touch TMDB at all.
        with mock.patch.object(enrich, "tmdb_find_by_imdb") as m_find:
            result2 = enrich.enrich_title(enrich_db, "tt0000001")

        m_find.assert_not_called()
        assert result2["tmdb_id"] is None
        assert result2["enriched_at"] is None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] is None
        assert row["enriched_at"] is None

    def test_resolve_title_tmdb_identity_agrees_with_the_same_cache(self, enrich_db):
        """Both writers/readers of title_enrichment must agree on what a
        durable no-match means — resolve_title_tmdb_identity (the
        dedicated bulk identity resolver) must read enrich_title's cache
        as CACHED_NO_MATCH with zero HTTP, not attempt a fresh lookup."""
        from pipeline.enrich import TMDB_IDENTITY_CACHED_NO_MATCH, resolve_title_tmdb_identity

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb") as m_find:
            result = resolve_title_tmdb_identity(enrich_db, "tt0000001")

        m_find.assert_not_called()
        assert result.outcome == TMDB_IDENTITY_CACHED_NO_MATCH

    def test_force_recheck_of_no_match_that_now_matches(self, enrich_db):
        """force=True bypasses the durable no-match cache. If the
        re-check now finds a real movie, normal full-detail success
        behavior takes over completely."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)) as m_find,
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        m_find.assert_called_once()
        assert result["tmdb_id"] == 999
        assert result["enriched_at"] is not None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["enriched_at"] is not None

    def test_force_recheck_source_failure_preserves_no_match_cache(self, enrich_db):
        """force=True re-checking a durable no-match, but TMDB is
        temporarily down: the durable state must survive exactly as-is,
        never erased merely because the source is unavailable right now."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")
        original_row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None) as m_find,
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        m_find.assert_called_once()
        m_ddd.assert_not_called()
        assert result is None
        row = dict(enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone())
        assert row == original_row
        assert row["tmdb_id"] is None
        assert row["enriched_at"] is None

    def test_preserves_independently_owned_columns_on_reconfirmed_no_match(self, enrich_db):
        """title_enrichment is a shared row — composite_rating (and any
        other non-TMDB derived column) must survive a force-reconfirmed
        no-match untouched, not get nulled out by a wholesale
        INSERT OR REPLACE."""
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at, composite_rating) "
            "VALUES (?, NULL, NULL, 7.4)",
            ("tt0000001",),
        )
        enrich_db.commit()

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None) as m_ddd,
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=True)

        m_ddd.assert_not_called()
        assert result["tmdb_id"] is None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["composite_rating"] == 7.4
        assert row["tmdb_id"] is None
        assert row["enriched_at"] is None


class TestEnrichPersonForceOverwriteGuard:
    def test_force_refetch_failure_keeps_existing_data(self, enrich_db):
        with mock.patch.object(
            enrich, "tmdb_find_by_imdb", return_value={"person_results": [{"id": 555}]},
        ), mock.patch.object(enrich, "tmdb_person_detail", return_value=_tmdb_person_detail(555)):
            enrich.enrich_person(enrich_db, "nm0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = enrich.enrich_person(enrich_db, "nm0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] == 555
        assert result["biography"] == "A celebrated filmmaker."
        row = enrich_db.execute(
            "SELECT * FROM person_enrichment WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 555, "Existing tmdb_id was wiped by a failed re-fetch"
        assert row["biography"] == "A celebrated filmmaker."


class TestEnrichTitleNullTopicCategory:
    """Regression coverage for the Batch 11 production crash, fixed
    consistently in this function's own inline DDD block too (order
    Batch 11A sec 7): TopicCategory explicitly null (not merely absent)
    crashed item.get('TopicCategory', {}).get('name', '')."""

    def test_null_topiccategory_does_not_crash_enrich_title(self, enrich_db):
        ddd_data = {"topicItemStats": [{
            "TopicId": 1, "yesSum": 3, "noSum": 0,
            "TopicCategory": None, "doesName": "Someone dies", "slug": "someone-dies", "comment": "",
        }]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=ddd_data),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")  # must not raise

        assert result is not None
        row = enrich_db.execute("SELECT category, result FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["category"] == ""
        assert row["result"] == "yes"


class TestDddFindByImdbYearDisambiguation:
    """Regression coverage for: the fallback (no exact imdbId match) used to
    return the *first* "Movie" search result unconditionally, risking a
    trigger-warning mismatch for any title/remake name collision (e.g.
    multiple films named "It"). It should now prefer a result whose
    releaseYear matches ours."""

    SEARCH_RESULTS = {
        "items": [
            {"id": 1, "imdbId": "tt_other_1990", "itemType": {"name": "Movie"}, "releaseYear": "1990"},
            {"id": 2, "imdbId": "tt_other_2017", "itemType": {"name": "Movie"}, "releaseYear": "2017"},
        ]
    }

    def test_picks_matching_release_year_over_first_result(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt9999999", "It", release_year=2017)

        assert result == {"id": 2}

    def test_no_result_matches_year_returns_none(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt9999999", "It", release_year=2005)

        assert result is None

    def test_falls_back_to_first_movie_when_year_unknown(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt9999999", "It", release_year=None)

        assert result == {"id": 1}

    def test_exact_imdb_id_match_wins_regardless_of_year(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value=self.SEARCH_RESULTS),
            mock.patch.object(enrich, "ddd_media", side_effect=lambda media_id: {"id": media_id}),
        ):
            result = enrich.ddd_find_by_imdb("tt_other_1990", "It", release_year=2017)

        assert result == {"id": 1}


class TestIsStale:
    def test_none_is_stale(self):
        assert enrich._is_stale(None) is True

    def test_empty_string_is_stale(self):
        assert enrich._is_stale("") is True

    def test_unparseable_string_is_stale(self):
        assert enrich._is_stale("not-a-date") is True

    def test_recent_timestamp_is_not_stale(self):
        recent = datetime.now(timezone.utc).isoformat()
        assert enrich._is_stale(recent) is False

    def test_old_timestamp_is_stale(self):
        old = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 1)
        ).isoformat()
        assert enrich._is_stale(old) is True


class TestStalenessTriggersReEnrichment:
    """Regression coverage for: enrich_title/enrich_person used to skip any
    title/person with an existing row, forever — TMDB rating, popularity,
    and vote-count data stayed frozen at whatever it was on first
    enrichment even on routine incremental re-runs. A row older than
    ENRICHMENT_STALE_DAYS should now be re-fetched without needing
    --force."""

    def test_fresh_existing_row_is_skipped_without_force(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb") as mock_find:
            enrich.enrich_title(enrich_db, "tt0000001")
            mock_find.assert_not_called()

    def test_stale_existing_row_triggers_refetch_without_force(self, enrich_db):
        stale_at = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 1)
        ).isoformat()
        enrich_db.execute(
            """INSERT INTO title_enrichment (tconst, tmdb_id, overview, enriched_at)
               VALUES (?, ?, ?, ?)""",
            ("tt0000001", 111, "Old overview.", stale_at),
        )
        enrich_db.commit()

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)) as mock_find,
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        mock_find.assert_called_once()
        assert result["tmdb_id"] == 999
        assert result["overview"] == "A thrilling story about a hero."

    def test_stale_row_refetch_failure_keeps_existing_data(self, enrich_db):
        """Same data-preservation guarantee as --force: a stale row whose
        re-fetch fails (source failure) must not be blanked out either —
        and, per the Batch 3B-F1 fix, must not have enriched_at bumped
        either. The function reports the failure (returns None); the
        stored row is what must be checked for preservation."""
        stale_at = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 1)
        ).isoformat()
        enrich_db.execute(
            """INSERT INTO title_enrichment (tconst, tmdb_id, overview, enriched_at)
               VALUES (?, ?, ?, ?)""",
            ("tt0000001", 111, "Old overview.", stale_at),
        )
        enrich_db.commit()

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001")

        assert result is None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 111
        assert row["overview"] == "Old overview."
        assert row["enriched_at"] == stale_at, "no fake freshness on a failed refresh"


class TestCollectAllMoviesQualityPoolFilter:
    """Regression coverage for: --all-movies had no quality filter at all —
    it would eventually enrich every movie/tvMovie title in the DB (892K on
    the real dataset, ~15 days of API calls), the overwhelming majority of
    which fall outside the same rating/vote "quality pool" the feature
    builders and recommender candidate queries already restrict themselves
    to, and can therefore never actually surface as a recommendation."""

    @pytest.fixture()
    def movies_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, startYear INTEGER);
            CREATE TABLE ratings (
                tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER
            );
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, enriched_at TEXT);
        """)
        rows = [
            ("tt_high_quality", "movie", 7.5, 10000, 1985),
            ("tt_low_votes", "movie", 8.0, 10, 1990),
            ("tt_low_rating", "movie", 3.0, 5000, 1995),
            ("tt_no_rating", "movie", None, None, 2000),
            ("tt_tv_series", "tvSeries", 8.0, 10000, 1985),  # excluded titleType
            ("tt_no_year", "movie", 6.0, 100, None),  # below the quality-pool vote bar
        ]
        for tconst, title_type, rating, votes, year in rows:
            conn.execute(
                "INSERT INTO titles (tconst, titleType, startYear) VALUES (?, ?, ?)",
                (tconst, title_type, year),
            )
            if rating is not None:
                conn.execute(
                    "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
                    (tconst, rating, votes),
                )
        conn.commit()
        yield conn
        conn.close()

    def test_no_filter_returns_all_movie_type_titles(self, movies_db):
        result = enrich._collect_all_movies(movies_db, batch_size=0)
        assert set(result) == {
            "tt_high_quality", "tt_low_votes", "tt_low_rating", "tt_no_rating", "tt_no_year",
        }

    def test_quality_pool_filter_excludes_low_quality_titles(self, movies_db):
        result = enrich._collect_all_movies(
            movies_db, batch_size=0, min_votes=500, min_rating=5.0,
        )
        assert result == ["tt_high_quality"]

    def test_already_enriched_titles_are_excluded(self, movies_db):
        movies_db.execute(
            "INSERT INTO title_enrichment (tconst, enriched_at) VALUES (?, ?)",
            ("tt_high_quality", "2026-01-01T00:00:00+00:00"),
        )
        movies_db.commit()
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_votes=500, min_rating=5.0)
        assert result == []

    def test_semantic_only_row_enriched_at_null_is_not_excluded(self, movies_db):
        """R4-2C.3A.3B final correction: a title_enrichment row created by
        enrich_title_semantic (semantic-only coverage, enriched_at=NULL —
        see enrich_title_semantic's docstring) must not be mistaken for a
        fully-enriched title. Row presence alone stopped being a valid
        completion signal the moment semantic-only rows started existing;
        only enriched_at IS NOT NULL still means "fully enriched." Without
        this, _collect_all_movies (and every other title_enrichment-based
        collector) would silently and permanently skip every title the
        semantic-only pass had already touched."""
        movies_db.execute(
            "INSERT INTO title_enrichment (tconst, enriched_at) VALUES (?, NULL)",
            ("tt_high_quality",),
        )
        movies_db.commit()
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_votes=500, min_rating=5.0)
        assert result == ["tt_high_quality"]


class TestSemanticRowsDoNotSuppressFullEnrichment:
    """R4-2C.3A.3B FINAL CORRECTION §5-8: the normal full-enrichment batch
    collectors (_collect_titles, _collect_expand_titles, _collect_all_movies,
    _run_auto's watched-titles step) all decide "already enriched" via
    _already_enriched(conn, "title_enrichment", "tconst") — plain row
    presence. That was safe only because, before enrich_title_semantic
    existed, a title_enrichment row could only be created by a full
    enrich_title() run, which always sets enriched_at. Semantic-only
    enrichment (R4-2C.3A.3B) now also creates title_enrichment rows, with
    enriched_at deliberately left NULL (see enrich_title_semantic's
    docstring) — so row presence alone can no longer mean "fully enriched."

    This class proves the fix (title_enrichment collectors now require
    enriched_at IS NOT NULL) against the real _collect_all_movies collector
    for all four cases the correction specified:
      A. no title_enrichment row at all               -> eligible
      B. row present, enriched_at NULL (semantic-only) -> eligible
      C. row present, enriched_at fresh (full)         -> not eligible
      D. row present, enriched_at stale (full, old)    -> not eligible
         without --force (collectors have never done TTL-based batch
         reinclusion — args.force is the only existing mechanism to
         reprocess an already-enriched title in bulk; this test locks in
         that unchanged behavior, not a new one)."""

    @pytest.fixture()
    def collector_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, startYear INTEGER);
            CREATE TABLE ratings (
                tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER
            );
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, enriched_at TEXT);
        """)
        for tconst in ("tt_no_row", "tt_semantic_only", "tt_fresh_full", "tt_stale_full"):
            conn.execute(
                "INSERT INTO titles (tconst, titleType, startYear) VALUES (?, 'movie', 2000)",
                (tconst,),
            )
            conn.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, 7.0, 1000)",
                (tconst,),
            )
        # A: tt_no_row gets no title_enrichment row at all.
        # B: semantic-only row — enriched_at NULL.
        conn.execute(
            "INSERT INTO title_enrichment (tconst, enriched_at) VALUES (?, NULL)",
            ("tt_semantic_only",),
        )
        # C: fresh full row.
        conn.execute(
            "INSERT INTO title_enrichment (tconst, enriched_at) VALUES (?, ?)",
            ("tt_fresh_full", datetime.now(timezone.utc).isoformat()),
        )
        # D: stale full row (well past ENRICHMENT_STALE_DAYS).
        stale_at = (
            datetime.now(timezone.utc) - timedelta(days=ENRICHMENT_STALE_DAYS + 365)
        ).isoformat()
        conn.execute(
            "INSERT INTO title_enrichment (tconst, enriched_at) VALUES (?, ?)",
            ("tt_stale_full", stale_at),
        )
        conn.commit()
        yield conn
        conn.close()

    def test_no_row_is_eligible(self, collector_db):
        result = enrich._collect_all_movies(collector_db, batch_size=0)
        assert "tt_no_row" in result

    def test_semantic_only_null_enriched_at_is_eligible(self, collector_db):
        result = enrich._collect_all_movies(collector_db, batch_size=0)
        assert "tt_semantic_only" in result

    def test_fresh_full_row_is_not_eligible(self, collector_db):
        result = enrich._collect_all_movies(collector_db, batch_size=0)
        assert "tt_fresh_full" not in result

    def test_stale_full_row_is_not_eligible_without_force(self, collector_db):
        """Unchanged, pre-existing behavior: batch collectors have never
        used enriched_at staleness to auto-reinclude a title — only
        args.force does. This is not a regression introduced by this fix,
        just a boundary this fix must not accidentally change."""
        result = enrich._collect_all_movies(collector_db, batch_size=0)
        assert "tt_stale_full" not in result

    def test_underlying_already_enriched_helper_directly(self, collector_db):
        """Same four cases, verified directly against the shared helper
        every title_enrichment collector delegates to."""
        already = enrich._already_enriched(
            collector_db, "title_enrichment", "tconst", require_col="enriched_at"
        )
        assert "tt_no_row" not in already
        assert "tt_semantic_only" not in already
        assert "tt_fresh_full" in already
        assert "tt_stale_full" in already

    def test_require_col_omitted_preserves_old_pure_presence_behavior(self, collector_db):
        """require_col is opt-in — callers that never had a semantic-only
        concept (e.g. person_enrichment) must see exactly the old
        row-presence behavior, unchanged."""
        already = enrich._already_enriched(collector_db, "title_enrichment", "tconst")
        assert already == {"tt_semantic_only", "tt_fresh_full", "tt_stale_full"}


class TestShowStatusFullEnrichmentSemantics:
    """R4-2C.3A.3B FINAL CLOSURE §1-3, §6: the status dashboard's
    headline "Titles enriched" count (and the phase counts that share
    its definition of "already enriched") must not count semantic-only
    title_enrichment rows (enriched_at NULL) as fully enriched — the
    same enriched_at-based distinction the batch collectors already
    enforce (TestSemanticRowsDoNotSuppressFullEnrichment above).
    _show_status prints rather than returns structured values; this
    captures stdout rather than extracting a helper, per the
    correction's "do not redesign the dashboard" instruction."""

    @pytest.fixture()
    def status_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, titleType TEXT, isWatched INTEGER DEFAULT 0
            );
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (
                tconst TEXT PRIMARY KEY, tmdb_id INTEGER, wikidata_id TEXT,
                composite_rating REAL, enriched_at TEXT
            );
            CREATE TABLE person_enrichment (nconst TEXT PRIMARY KEY);
            CREATE TABLE persons (nconst TEXT PRIMARY KEY);
            CREATE TABLE principals (tconst TEXT, nconst TEXT, category TEXT);
            CREATE TABLE title_recommendations (tconst TEXT, rec_tconst TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE title_awards (tconst TEXT, result TEXT);
            CREATE TABLE title_review_scores (tconst TEXT, source TEXT, score REAL);
            CREATE TABLE genre_mapping (source_genre TEXT, canonical_genre TEXT);
        """)
        # A: no title_enrichment row at all.
        conn.execute("INSERT INTO titles (tconst, titleType, isWatched) VALUES ('tt_a', 'movie', 1)")
        # B: semantic-only row — enriched_at NULL.
        conn.execute("INSERT INTO titles (tconst, titleType, isWatched) VALUES ('tt_b', 'movie', 1)")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES ('tt_b', 1, NULL)"
        )
        # C: full row — enriched_at non-NULL.
        conn.execute("INSERT INTO titles (tconst, titleType, isWatched) VALUES ('tt_c', 'movie', 1)")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) "
            "VALUES ('tt_c', 2, '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
        yield conn
        conn.close()

    def test_headline_count_excludes_semantic_only_rows(self, status_db, capsys):
        enrich._show_status(status_db)
        out = capsys.readouterr().out
        match = re.search(r"Titles enriched:\s*([\d,]+)", out)
        assert match is not None, "status output missing the 'Titles enriched' line"
        assert int(match.group(1).replace(",", "")) == 1, (
            "only tt_c (enriched_at NOT NULL) should count as fully enriched — "
            "tt_a (no row) and tt_b (semantic-only, enriched_at NULL) must not"
        )

    def test_phase1_watched_remaining_treats_semantic_only_as_not_yet_enriched(
        self, status_db, capsys
    ):
        enrich._show_status(status_db)
        out = capsys.readouterr().out
        match = re.search(r"P1\s+Watched titles\s+([\d,]+)", out)
        assert match is not None, "status output missing the P1 watched-titles line"
        assert int(match.group(1).replace(",", "")) == 2, (
            "tt_a (no row) and tt_b (semantic-only) are both still watched-and-"
            "not-fully-enriched; only tt_c should be excluded from P1's remaining count"
        )


class TestRunAutoWatchedStepSemanticOnlyEligibility:
    """R4-2C.3A.3B FINAL REGRESSION: a direct proof against the real
    `_run_auto` Step 1 path — not just `_already_enriched` in isolation —
    that a semantic-only watched title (title_enrichment row present,
    enriched_at NULL) is still sent to full enrich_title(), the same
    live-scheduling bug the collector audit found and fixed at this call
    site (previously the only one of the four still using plain row
    presence). Network/enrichment execution is mocked; later --auto
    phases (expand loop, all-movies sweep, genre mapping, composite
    ratings) are mocked to no-ops so this test observes only Step 1."""

    @pytest.fixture()
    def auto_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, titleType TEXT, isWatched INTEGER DEFAULT 0
            );
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (
                tconst TEXT PRIMARY KEY, tmdb_id INTEGER, wikidata_id TEXT, enriched_at TEXT
            );
            CREATE TABLE person_enrichment (nconst TEXT PRIMARY KEY);
            CREATE TABLE persons (nconst TEXT PRIMARY KEY);
            CREATE TABLE principals (tconst TEXT, nconst TEXT, category TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
        """)
        # A: watched film, no title_enrichment row at all.
        conn.execute("INSERT INTO titles (tconst, titleType, isWatched) VALUES ('tt_a', 'movie', 1)")
        # B: watched film, semantic-only row — tmdb_id present, enriched_at NULL.
        conn.execute("INSERT INTO titles (tconst, titleType, isWatched) VALUES ('tt_b', 'movie', 1)")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES ('tt_b', 1, NULL)"
        )
        # C: watched film, full row — enriched_at non-NULL.
        conn.execute("INSERT INTO titles (tconst, titleType, isWatched) VALUES ('tt_c', 'movie', 1)")
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) "
            "VALUES ('tt_c', 2, '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
        yield conn
        conn.close()

    def test_step1_sends_unenriched_and_semantic_only_but_not_full(self, auto_db):
        called_with: list[str] = []

        def fake_enrich_title(conn, tconst, force=False):
            called_with.append(tconst)
            return {"tconst": tconst}  # truthy "success", no real writes/network

        with (
            mock.patch.object(enrich, "enrich_title", side_effect=fake_enrich_title),
            mock.patch.object(enrich, "_run_expand_loop", return_value=None),
            mock.patch.object(enrich, "_collect_all_movies", return_value=[]),
            mock.patch.object(enrich, "populate_genre_mapping", return_value=None),
            mock.patch.object(enrich, "compute_composite_ratings", return_value=None),
        ):
            enrich._run_auto(auto_db, batch_size=0, force=False)

        assert "tt_a" in called_with, "A: no title_enrichment row must be sent to full enrichment"
        assert "tt_b" in called_with, (
            "B: semantic-only row (enriched_at NULL) must still be sent to full "
            "enrichment — the exact regression this test locks in"
        )
        assert "tt_c" not in called_with, (
            "C: already fully enriched (enriched_at set) must not be re-sent without --force"
        )


class TestCollectAllMoviesYearRangeBatching:
    """Regression coverage for the year-range batching (--min-year/--max-year)
    used to run full "all movies" enrichment in decade-sized chunks instead
    of one multi-week unscoped run."""

    @pytest.fixture()
    def movies_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, startYear INTEGER);
            CREATE TABLE ratings (
                tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER
            );
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, enriched_at TEXT);
        """)
        for tconst, year in [
            ("tt_1975", 1975), ("tt_1985", 1985), ("tt_1995", 1995),
            ("tt_2005", 2005), ("tt_no_year", None),
        ]:
            conn.execute(
                "INSERT INTO titles (tconst, titleType, startYear) VALUES (?, 'movie', ?)",
                (tconst, year),
            )
        conn.commit()
        yield conn
        conn.close()

    def test_year_range_scopes_to_decade(self, movies_db):
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_year=1980, max_year=1989)
        assert result == ["tt_1985"]

    def test_no_year_bound_includes_null_year_titles(self, movies_db):
        # After all decade batches run, a final unscoped call should still
        # pick up NULL-startYear titles that no year-bounded batch can reach.
        result = enrich._collect_all_movies(movies_db, batch_size=0)
        assert set(result) == {"tt_1975", "tt_1985", "tt_1995", "tt_2005", "tt_no_year"}

    def test_min_year_only_is_open_ended(self, movies_db):
        result = enrich._collect_all_movies(movies_db, batch_size=0, min_year=2000)
        assert result == ["tt_2005"]


class TestDddNetworkResilience:
    """Regression coverage for: ddd_search/ddd_media had no retry on
    network errors or 429s at all (unlike the TMDB equivalent), so a
    transient DDD network blip mid-enrich_title raised uncaught, discarding
    an otherwise-successful TMDB fetch for that title. At the scale of a
    multi-day, 60K+ title bulk enrichment run, transient blips are
    inevitable and shouldn't waste completed TMDB work."""

    def test_network_error_retries_then_succeeds(self):
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"items": []}
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=[enrich.requests.exceptions.ConnectionError("boom"), ok_response],
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.ddd_search("Some Title")

        assert result == {"items": []}

    def test_network_error_exhausts_retries_without_raising(self):
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=enrich.requests.exceptions.ConnectionError("boom"),
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.ddd_search("Some Title")  # must not raise

        assert result is None

    def test_429_backs_off_and_retries(self):
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "1"})
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"id": 1}
        with (
            mock.patch.object(enrich.requests, "get", side_effect=[rate_limited, ok_response]),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.ddd_media(123)

        assert result == {"id": 1}


class TestWikidataNetworkResilience:
    """Regression coverage for: wikidata_get_entity/wikidata_get_labels had
    no retry at all (unlike TMDB/DDD) — a single 429 permanently gave up
    on that title for the run. Confirmed live: this happened within the
    first ~7 requests of a real Wikidata enrichment batch, silently
    leaving award/genre/review-score data missing."""

    def test_network_error_retries_then_succeeds(self):
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"entities": {"Q1": {"labels": {}}}}
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=[enrich.requests.exceptions.ConnectionError("boom"), ok_response],
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.wikidata_get_entity("Q1")

        assert result == {"labels": {}}

    def test_network_error_exhausts_retries_without_raising(self):
        with (
            mock.patch.object(
                enrich.requests, "get",
                side_effect=enrich.requests.exceptions.ConnectionError("boom"),
            ),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.wikidata_get_entity("Q1")  # must not raise

        assert result is None

    def test_429_backs_off_and_retries(self):
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "1"})
        ok_response = mock.Mock(status_code=200)
        ok_response.json.return_value = {"entities": {"Q1": {"labels": {}}}}
        with (
            mock.patch.object(enrich.requests, "get", side_effect=[rate_limited, ok_response]),
            mock.patch.object(enrich.time, "sleep"),
            mock.patch.object(enrich, "_throttle"),
        ):
            result = enrich.wikidata_get_entity("Q1")

        assert result == {"labels": {}}


class TestRateLimitBackoffRecovery:
    """Batch 5.1: a single 429 sets an elevated per-service `_backoff`
    that the OLD implementation decayed by only 0.05s per successful
    request afterward. Live-observed in Batch 5: one early Wikidata 429
    (Retry-After=49) kept every subsequent request paying most of that
    same ~50s tax for ~19 hours despite every one of them succeeding
    (893s/title vs a healthy ~1-3s/title) — decaying from 50 to near-0
    at -0.05/success needs roughly 1,000 successful requests. Fix: a
    successful (non-429) response clears that service's elevated
    backoff immediately; a 429 still honors the provider's Retry-After
    exactly as before, including a second consecutive 429."""

    @pytest.fixture(autouse=True)
    def _isolate_backoff_state(self):
        # _backoff/_last_request are module-level dicts shared across the
        # whole test session -- save/reset/restore around every test here
        # so this class can't leak rate-limit state into other tests.
        saved_backoff = dict(enrich._backoff)
        saved_last_request = dict(enrich._last_request)
        for service in enrich._backoff:
            enrich._backoff[service] = 0.0
            enrich._last_request[service] = 0.0
        yield
        enrich._backoff.clear()
        enrich._backoff.update(saved_backoff)
        enrich._last_request.clear()
        enrich._last_request.update(saved_last_request)

    def test_successful_request_after_429_clears_elevated_backoff(self):
        """The exact Batch 5 reproduction, in miniature."""
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "49"})
        ok = mock.Mock(status_code=200)

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(rate_limited, service="wikidata") is True
        assert enrich._backoff["wikidata"] == 50.0  # retry_after + 1, unchanged behavior

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(ok, service="wikidata") is False
        assert enrich._backoff["wikidata"] == 0.0

    def test_throttle_returns_to_base_pacing_after_recovery(self):
        """Not just the internal counter -- _throttle's own delay
        calculation must reflect the cleared backoff, so the next real
        request is paced at the ordinary base delay, not the stale
        elevated one."""
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "49"})
        ok = mock.Mock(status_code=200)
        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(rate_limited, service="wikidata")
            enrich._handle_rate_limit(ok, service="wikidata")

        enrich._last_request["wikidata"] = 0.0  # force _throttle to consider itself "due"
        with mock.patch.object(enrich.time, "sleep") as mock_sleep:
            enrich._throttle("wikidata")
        # only ever sleeps up to base-delay-scale, never anywhere near the
        # old 50s backoff
        assert mock_sleep.call_args is None or mock_sleep.call_args[0][0] < 5

    def test_repeated_429_then_success_only_clears_after_the_success(self):
        first = mock.Mock(status_code=429, headers={"Retry-After": "10"})
        second = mock.Mock(status_code=429, headers={"Retry-After": "20"})
        ok = mock.Mock(status_code=200)

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(first, service="tmdb") is True
        assert enrich._backoff["tmdb"] == 11.0

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(second, service="tmdb") is True
        # a second 429 must still be respected -- backoff grows (or at
        # least does not get cleared) rather than being reset by a failure
        assert enrich._backoff["tmdb"] == 21.0

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(ok, service="tmdb") is False
        assert enrich._backoff["tmdb"] == 0.0

    def test_429_then_500_preserves_elevated_backoff(self):
        """Batch 5.1.1: every caller invokes _handle_rate_limit BEFORE its
        own status_code != 200 check, so it can see a non-429 error
        response, not just a genuine success. A 500 proves nothing about
        the rate-limit having lifted -- backoff must NOT clear."""
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "10"})
        server_error = mock.Mock(status_code=500, headers={})

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(rate_limited, service="tmdb") is True
        assert enrich._backoff["tmdb"] == 11.0

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(server_error, service="tmdb") is False
        assert enrich._backoff["tmdb"] == 11.0  # unchanged, not cleared

    def test_429_then_503_preserves_elevated_backoff(self):
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "10"})
        unavailable = mock.Mock(status_code=503, headers={})

        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(rate_limited, service="ddd")
        assert enrich._backoff["ddd"] == 11.0

        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(unavailable, service="ddd") is False
        assert enrich._backoff["ddd"] == 11.0

    def test_429_then_500_then_success_clears_only_on_the_real_success(self):
        """The full accepted state transition in one sequence: elevated,
        preserved through a server error, cleared only once a genuine
        2xx is observed."""
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "10"})
        server_error = mock.Mock(status_code=500, headers={})
        ok = mock.Mock(status_code=200)

        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(rate_limited, service="wikidata")
        assert enrich._backoff["wikidata"] == 11.0

        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(server_error, service="wikidata")
        assert enrich._backoff["wikidata"] == 11.0

        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(ok, service="wikidata")
        assert enrich._backoff["wikidata"] == 0.0

    def test_large_retry_after_does_not_persist_for_hundreds_of_future_requests(self):
        """Direct reproduction of the Batch 5 failure mode: a large
        Retry-After must be honored once, but must NOT keep imposing a
        comparable delay on every request for a long time afterward."""
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "3600"})
        ok = mock.Mock(status_code=200)
        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(rate_limited, service="ddd")
        assert enrich._backoff["ddd"] == 3601.0

        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(ok, service="ddd")
        assert enrich._backoff["ddd"] == 0.0

    def test_service_isolation_429_on_one_service_does_not_affect_others(self):
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "30"})
        with mock.patch.object(enrich.time, "sleep"):
            enrich._handle_rate_limit(rate_limited, service="ddd")
        assert enrich._backoff["ddd"] == 31.0
        assert enrich._backoff["tmdb"] == 0.0
        assert enrich._backoff["wikidata"] == 0.0

    def test_missing_retry_after_uses_existing_fallback(self):
        rate_limited = mock.Mock(status_code=429, headers={})
        with mock.patch.object(enrich.time, "sleep"):
            assert enrich._handle_rate_limit(rate_limited, service="tmdb") is True
        assert enrich._backoff["tmdb"] == 6.0  # existing fallback of 5 + 1

    def test_malformed_retry_after_does_not_raise(self):
        """Retry-After MAY legitimately be an HTTP-date per RFC 9110, not
        just delay-seconds -- a bare int() cast on that (or any garbage
        header value) must not crash enrichment. Falls back to the
        existing sensible default rather than raising."""
        rate_limited = mock.Mock(status_code=429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        with mock.patch.object(enrich.time, "sleep"):
            result = enrich._handle_rate_limit(rate_limited, service="tmdb")  # must not raise
        assert result is True
        assert enrich._backoff["tmdb"] == 6.0  # falls back to the existing default of 5 + 1


class TestMergeLanguages:
    """Regression coverage for: _merge_languages used to also merge in
    title_akas.language codes as if they were "spoken in the film"
    languages. That column actually records what language an *alternate
    title variant* is registered under (e.g. a Hindi-market title listing
    for an English-dialogue film) — a completely different concept.
    Confirmed on real data: this made The Godfather (English/Italian/Latin
    dialogue) show ~29 "spoken languages" including Hindi, Croatian,
    Uzbek, and Kazakh, sourced entirely from its international title-
    variant AKAs. Fixed by dropping the AKA-language merge entirely."""

    def test_only_reflects_tmdb_spoken_languages(self):
        tmdb_languages = [
            {"iso_639_1": "en", "english_name": "English"},
            {"iso_639_1": "it", "english_name": "Italian"},
        ]
        result = json.loads(enrich._merge_languages(tmdb_languages))
        assert result == [
            {"iso": "en", "name": "English"},
            {"iso": "it", "name": "Italian"},
        ]

    def test_deduplicates_by_iso_code(self):
        tmdb_languages = [
            {"iso_639_1": "en", "english_name": "English"},
            {"iso_639_1": "en", "english_name": "English"},
        ]
        result = json.loads(enrich._merge_languages(tmdb_languages))
        assert len(result) == 1

    def test_empty_input_returns_empty_list(self):
        assert json.loads(enrich._merge_languages([])) == []

    def test_signature_no_longer_accepts_akas_language_list(self):
        # A single-argument call (TMDB languages only) must work — the old
        # two-argument (aka_langs, tmdb_languages) signature is gone.
        import inspect
        sig = inspect.signature(enrich._merge_languages)
        assert len(sig.parameters) == 1


class TestRecommendationTconstResolution:
    """Regression coverage for: title_recommendations.recommended_tconst was
    hardcoded to None ("we don't have IMDb IDs for recs without extra API
    calls"), even when the recommended film was already sitting in our own
    title_enrichment table under the same tmdb_id. Resolving it via a local
    join costs nothing and doesn't require any extra network call."""

    def test_resolves_recommendation_already_in_our_catalog(self, enrich_db):
        # tt0000002 is already enriched under tmdb_id 555.
        enrich_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
            ("tt0000002", "Beta Movie", "Drama"),
        )
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(555)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(555)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000002")

        detail = _tmdb_detail(999)
        detail["recommendations"] = {"results": [
            {"id": 555, "title": "Beta Movie", "vote_average": 7.0, "vote_count": 100},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        row = enrich_db.execute(
            "SELECT recommended_tconst FROM title_recommendations "
            "WHERE tconst = ? AND recommended_tmdb_id = 555",
            ("tt0000001",),
        ).fetchone()
        assert row["recommended_tconst"] == "tt0000002"

    def test_recommendation_outside_our_catalog_stays_null(self, enrich_db):
        detail = _tmdb_detail(999)
        detail["recommendations"] = {"results": [
            {"id": 777777, "title": "Unknown Movie", "vote_average": 5.0, "vote_count": 10},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        row = enrich_db.execute(
            "SELECT recommended_tconst FROM title_recommendations "
            "WHERE tconst = ? AND recommended_tmdb_id = 777777",
            ("tt0000001",),
        ).fetchone()
        assert row["recommended_tconst"] is None


def _wd_qid_claim(value_qid: str, qualifiers: dict[str, str] | None = None) -> dict:
    """Build a synthetic Wikidata claim with a QID mainsnak value and
    optional QID-valued qualifiers, matching the real shape returned by
    wikidata_get_entity (verified against the live Q44578/Titanic entity)."""
    claim = {"mainsnak": {"datatype": "wikibase-item", "datavalue": {"value": {"id": value_qid}}}}
    if qualifiers:
        claim["qualifiers"] = {
            prop: [{"datavalue": {"type": "wikibase-entityid", "value": {"id": qid}}}]
            for prop, qid in qualifiers.items()
        }
    return claim


class TestWikidataAssessmentIngestion:
    """Regression coverage for: P5021 (assessment — Bechdel test, Vito Russo
    test, Mako Mori test, etc.) was fetched from Wikidata alongside P136/
    P166/P1411/P444 but never stored anywhere. Verified against the real
    Q44578 (Titanic) entity: mainsnak is the test's QID, qualifier P9259
    holds the pass/fail result QID, qualifier P1013 optionally holds a
    methodology note QID."""

    def _entity(self):
        return {
            "claims": {
                "P5021": [
                    _wd_qid_claim("Q4165246", {"P9259": "Q105773168", "P1013": "Q93591279"}),
                    _wd_qid_claim("Q65043726", {"P9259": "Q30895441"}),  # no P1013
                ]
            }
        }

    def test_stores_test_result_and_criterion(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        labels = {
            "Q4165246": "Bechdel test", "Q105773168": "passes", "Q93591279": "criterion note",
            "Q65043726": "Vito Russo test", "Q30895441": "fails",
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=labels),
        ):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        rows = {
            r["test_label"]: r
            for r in enrich_db.execute(
                "SELECT * FROM title_wikidata_assessments WHERE tconst = ?", ("tt0000001",)
            )
        }
        assert rows["Bechdel test"]["result_label"] == "passes"
        assert rows["Bechdel test"]["criterion_label"] == "criterion note"
        assert rows["Vito Russo test"]["result_label"] == "fails"
        assert rows["Vito Russo test"]["criterion_qid"] is None

    def test_no_p5021_claims_leaves_table_empty(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        count = enrich_db.execute(
            "SELECT COUNT(*) FROM title_wikidata_assessments WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert count == 0


class TestWikidataThematicTagIngestion:
    """Regression coverage for: P921 (main subject) and P180 (depicts) were
    identified as potential keyword signals but never ingested. Both
    properties are flat QID lists (verified against the live Titanic
    entity) so they're merged into one table tagged by source, since they
    overlap heavily (e.g. Titanic's P921 and P180 both list "sinking of
    the RMS Titanic")."""

    def _entity(self):
        return {
            "claims": {
                "P921": [_wd_qid_claim("Q25173"), _wd_qid_claim("Q1130615")],
                "P180": [_wd_qid_claim("Q1130615")],  # overlaps with P921
            }
        }

    def test_stores_both_properties_with_distinct_source_tags(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        labels = {"Q25173": "distinction", "Q1130615": "shipwrecking"}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=labels),
        ):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        rows = list(enrich_db.execute(
            "SELECT theme_qid, theme_label, source FROM title_wikidata_themes "
            "WHERE tconst = ? ORDER BY theme_qid, source",
            ("tt0000001",),
        ))
        assert len(rows) == 3  # Q25173/main_subject, Q1130615/main_subject, Q1130615/depicts
        sources_for_shared_qid = {r["source"] for r in rows if r["theme_qid"] == "Q1130615"}
        assert sources_for_shared_qid == {"main_subject", "depicts"}


class TestWikidataDuplicateAwardQidNoLongerCrashes:
    """Regression coverage for: title_awards has UNIQUE(tconst, award_qid,
    result), but the P166/P1411 ingestion used a plain INSERT. Confirmed
    live: Titanic's real Wikidata entity (Q44578) has the same award_qid
    (Q1320315) listed twice under P166, which raised
    sqlite3.IntegrityError and killed the entire enrich_title_wikidata
    transaction for that title (rolled back by _batch_enrich, logged as a
    silent per-title failure)."""

    def test_duplicate_won_award_qid_does_not_raise(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q44578"),
        )
        entity = {
            "claims": {
                "P166": [_wd_qid_claim("Q1320315"), _wd_qid_claim("Q1320315")],
            }
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q1320315": "Some Award"}),
        ):
            result = enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)  # must not raise

        assert result is True
        rows = list(enrich_db.execute(
            "SELECT * FROM title_awards WHERE tconst = ? AND award_qid = ?",
            ("tt0000001", "Q1320315"),
        ))
        assert len(rows) == 1


def _wd_review_claim(score: str, *, reviewer_qid: str | None = None, determination_qid: str | None = None) -> dict:
    """Build a synthetic P444 (review score) claim, matching the real
    shape (string mainsnak value; P447 reviewer/source and P459
    determination as optional QID-valued qualifiers)."""
    claim = {"mainsnak": {"datavalue": {"type": "string", "value": score}}}
    qualifiers = {}
    if reviewer_qid is not None:
        qualifiers["P447"] = [{"datavalue": {"type": "wikibase-entityid", "value": {"id": reviewer_qid}}}]
    if determination_qid is not None:
        qualifiers["P459"] = [{"datavalue": {"type": "wikibase-entityid", "value": {"id": determination_qid}}}]
    if qualifiers:
        claim["qualifiers"] = qualifiers
    return claim


class TestWikidataReviewScoreMissingSourceAttribution:
    """Batch 6.1: reproduces and fixes the Batch 6 production crash. A
    P444 (review score) claim with no usable P447 (reviewer/source)
    qualifier used to be inserted with source_qid=None, violating
    title_review_scores' NOT NULL constraint and killing the entire
    enrich_title_wikidata transaction uncaught -- confirmed live on
    tt1872163 / Q111802830. title_review_scores is a source-attributed
    table by design (source_qid is part of its UNIQUE key, and every
    reader -- server.py, build_features.py, feature_lab.py,
    source_snapshot.py -- keys off source_name/score, none reads
    source_qid directly, but none expects an unattributed row either).
    An unattributed P444 claim is now skipped with a warning rather than
    fabricating a source, while the rest of the title's enrichment
    (other review scores, genres, awards, themes, assessments) proceeds
    normally."""

    def test_missing_p447_no_longer_raises(self, enrich_db):
        """The exact crash reproduction: before the fix, this raised
        sqlite3.IntegrityError and killed the whole title."""
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q111802830"),
        )
        entity = {"claims": {"P444": [_wd_review_claim("80%")]}}  # no P447
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            result = enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)  # must not raise

        assert result is True
        rows = list(enrich_db.execute("SELECT * FROM title_review_scores WHERE tconst = ?", ("tt0000001",)))
        assert rows == []

    def test_mixed_attributed_and_unattributed_claims(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q1"),
        )
        entity = {"claims": {"P444": [
            _wd_review_claim("80%", reviewer_qid="Q105584"),  # Rotten Tomatoes -- attributed
            _wd_review_claim("70%"),  # no P447 -- skipped
        ]}}
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            result = enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        assert result is True
        rows = list(enrich_db.execute("SELECT * FROM title_review_scores WHERE tconst = ?", ("tt0000001",)))
        assert len(rows) == 1
        assert rows[0]["source_qid"] == "Q105584"
        assert rows[0]["score"] == "80%"

    def test_all_claims_unattributed_stores_zero_rows_without_failing(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q1"),
        )
        entity = {"claims": {"P444": [_wd_review_claim("80%"), _wd_review_claim("6.5/10")]}}
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            result = enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        assert result is True  # title enrichment itself still succeeds
        rows = list(enrich_db.execute("SELECT * FROM title_review_scores WHERE tconst = ?", ("tt0000001",)))
        assert rows == []

    def test_valid_p447_row_shape_unchanged(self, enrich_db):
        """No regression to the normal, fully-attributed case."""
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q1"),
        )
        entity = {"claims": {"P444": [
            _wd_review_claim("7.1/10", reviewer_qid="Q106280693", determination_qid="Q106280701"),
        ]}}
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        row = enrich_db.execute("SELECT * FROM title_review_scores WHERE tconst = ?", ("tt0000001",)).fetchone()
        assert row["source_qid"] == "Q106280693"
        assert row["score"] == "7.1/10"
        assert row["determination_qid"] == "Q106280701"
        assert row["score_normalized"] == 71.0

    def test_novalue_and_empty_qualifier_shapes_do_not_crash(self, enrich_db):
        """_wd_parse_qualifier already returns None for a qualifier with
        no usable datavalue (novalue/somevalue snaktype) or an empty
        qualifier list -- both must be treated identically to a wholly
        absent P447, not crash."""
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q1"),
        )
        novalue_claim = _wd_review_claim("50%")
        novalue_claim["qualifiers"] = {"P447": [{"snaktype": "novalue"}]}  # no "datavalue" key at all
        empty_qualifiers_claim = _wd_review_claim("60%")
        empty_qualifiers_claim["qualifiers"] = {}
        entity = {"claims": {"P444": [novalue_claim, empty_qualifiers_claim]}}
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            result = enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)  # must not raise

        assert result is True
        rows = list(enrich_db.execute("SELECT * FROM title_review_scores WHERE tconst = ?", ("tt0000001",)))
        assert rows == []

    def test_multiple_valid_distinct_sources_all_persist(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q1"),
        )
        entity = {"claims": {"P444": [
            _wd_review_claim("80%", reviewer_qid="Q105584"),
            _wd_review_claim("7.1/10", reviewer_qid="Q106280693"),
        ]}}
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        rows = list(enrich_db.execute("SELECT source_qid FROM title_review_scores WHERE tconst = ?", ("tt0000001",)))
        assert {r["source_qid"] for r in rows} == {"Q105584", "Q106280693"}

    def test_real_db_failure_still_rolls_back_and_reraises(self, enrich_db):
        """The missing-P447 guard must not become a broad exception
        swallower -- a genuine, unrelated SQLite failure elsewhere in
        the same title's transaction still rolls back and re-raises."""
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, ?)",
            ("tt0000001", "Q1"),
        )
        enrich_db.execute("""
            CREATE TRIGGER trg_fail_review_insert BEFORE INSERT ON title_review_scores
            BEGIN
                SELECT RAISE(ABORT, 'simulated write failure');
            END
        """)
        entity = {"claims": {"P444": [_wd_review_claim("80%", reviewer_qid="Q105584")]}}
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=entity):
            with pytest.raises(sqlite3.IntegrityError):
                enrich.enrich_title_wikidata(enrich_db, "tt0000001", force=True)

        # attempt state must not be falsely recorded as complete
        from pipeline.wikidata_full_attempts import full_attempt_state
        state = full_attempt_state(enrich_db, "tt0000001")
        assert state == "not_attempted"


class TestTmdbVideosAndCertifications:
    """Regression coverage for: append_to_response already fetched `videos`
    on every single title enrichment call (zero extra API cost), but
    nothing ever read it — trailer/clip data was silently discarded on
    every run. release_dates (content certifications) wasn't fetched at
    all, despite being addable to the same append_to_response call for
    free and being data IMDb doesn't have at all."""

    def test_stores_official_trailer(self, enrich_db):
        detail = _tmdb_detail(999)
        detail["videos"] = {"results": [
            {"key": "abc123", "site": "YouTube", "type": "Trailer",
             "name": "Official Trailer", "official": True, "size": 1080},
            {"key": "", "site": "YouTube", "type": "Clip", "name": "no key, skip"},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        rows = list(enrich_db.execute(
            "SELECT * FROM title_videos WHERE tconst = ?", ("tt0000001",)
        ))
        assert len(rows) == 1
        assert rows[0]["video_key"] == "abc123"
        assert rows[0]["official"] == 1

    def test_stores_one_certification_per_country(self, enrich_db):
        detail = _tmdb_detail(999)
        detail["release_dates"] = {"results": [
            {"iso_3166_1": "US", "release_dates": [
                {"certification": "", "type": 1},
                {"certification": "PG-13", "type": 3},
            ]},
            {"iso_3166_1": "GB", "release_dates": [{"certification": "12A", "type": 3}]},
        ]}
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=detail),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        certs = {
            r["country"]: r["certification"]
            for r in enrich_db.execute(
                "SELECT country, certification FROM title_certifications WHERE tconst = ?",
                ("tt0000001",),
            )
        }
        assert certs == {"US": "PG-13", "GB": "12A"}


def _wd_mono_claim(text: str, lang: str) -> dict:
    return {"mainsnak": {"datavalue": {"type": "monolingualtext", "value": {"text": text, "language": lang}}}}


def _wd_string_claim(value: str) -> dict:
    return {"mainsnak": {"datavalue": {"type": "string", "value": value}}}


def _wd_time_claim(iso_time: str) -> dict:
    return {"mainsnak": {"datavalue": {"type": "time", "value": {"time": iso_time}}}}


class TestEnrichPersonWikidata:
    """Regression coverage for: person-level Wikidata enrichment (P21
    gender, P27 citizenship, P1559 native name, P1477 birth name, P1449
    nickname, P106 occupation, P22/P25/P3373/P451/P26/P40/P3342 relations,
    P166/P1411 awards, P570/P1196/P509 death details, P800/P1050/P1303
    niche facts) was entirely absent — only movies got Wikidata enrichment.
    Verified against real entities (Kate Winslet Q202765, Toshiro Mifune
    Q37001, Diane Keaton Q102642) across 12 people spanning 5 continents."""

    def _entity(self):
        return {
            "claims": {
                "P21": [_wd_qid_claim("Q6581072")],
                "P27": [_wd_qid_claim("Q145"), _wd_qid_claim("Q30")],  # dual citizenship
                "P1559": [_wd_mono_claim("三船 敏郎", "ja")],
                "P1477": [_wd_mono_claim("Birth Name Example", "en")],
                "P1449": [_wd_mono_claim("世界のミフネ", "ja"), _wd_mono_claim("The Wolf", "en")],
                "P552": [_wd_qid_claim("Q789447")],
                "P18": [_wd_string_claim("Example.jpg")],
                "P109": [_wd_string_claim("Signature.png")],
                "P742": [_wd_string_claim("Pseudonym Example")],
                "P1814": [_wd_string_claim("みふね としろう")],
                "P1801": [_wd_string_claim("Plaque.jpg")],
                "P1442": [_wd_string_claim("Grave.jpg")],
                "P570": [_wd_time_claim("+2015-07-10T00:00:00Z")],
                "P1196": [_wd_qid_claim("Q3739104")],
                "P509": [_wd_qid_claim("Q12192")],
                "P22": [_wd_qid_claim("Q1000001")],
                "P26": [_wd_qid_claim("Q1000002")],
                "P106": [_wd_qid_claim("Q10800557"), _wd_qid_claim("Q2526255")],
                "P166": [_wd_qid_claim("Q103360")],
                "P1411": [_wd_qid_claim("Q103618")],
                "P800": [_wd_qid_claim("Q179673")],
                "P1050": [_wd_qid_claim("Q12206")],
                "P1303": [_wd_qid_claim("Q6607")],
            }
        }

    def _labels(self):
        return {
            "Q6581072": "male", "Q145": "United Kingdom", "Q30": "United States",
            "Q789447": "left-handedness", "Q3739104": "natural causes", "Q12192": "pneumonia",
            "Q1000001": "Some Father", "Q1000002": "Some Spouse",
            "Q10800557": "film actor", "Q2526255": "film director",
            "Q103360": "Academy Award", "Q103618": "Golden Globe Award",
            "Q179673": "Some Notable Film", "Q12206": "influenza", "Q6607": "guitar",
        }

    def test_stores_identity_and_citizenship(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            result = enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        assert result is True
        row = enrich_db.execute(
            "SELECT * FROM person_enrichment WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["wd_gender"] == "male"
        assert row["native_name"] == "三船 敏郎"
        assert row["native_name_lang"] == "ja"
        assert row["birth_name"] == "Birth Name Example"
        assert row["nickname"] == "The Wolf"  # prefers English over Japanese variant
        assert row["handedness"] == "left-handedness"
        assert row["name_in_kana"] == "みふね としろう"
        assert row["wd_image_filename"] == "Example.jpg"

        citizenships = {
            r["country_label"]
            for r in enrich_db.execute(
                "SELECT country_label FROM person_citizenship WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert citizenships == {"United Kingdom", "United States"}

    def test_stores_death_details(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        row = enrich_db.execute(
            "SELECT * FROM person_death_details WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["death_date"] == "2015-07-10"
        assert row["manner_of_death_label"] == "natural causes"
        assert row["cause_of_death_label"] == "pneumonia"

    def test_relations_resolve_related_nconst_when_match_exists(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO persons (nconst, primaryName) VALUES (?, ?)",
            ("nm0000099", "Some Spouse"),
        )
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        rows = {
            r["relation_type"]: (r["related_label"], r["related_nconst"])
            for r in enrich_db.execute(
                "SELECT relation_type, related_label, related_nconst FROM person_relations WHERE nconst = ?",
                ("nm0000001",),
            )
        }
        assert rows["father"] == ("Some Father", None)  # no matching person in our DB
        assert rows["spouse"] == ("Some Spouse", "nm0000099")  # resolved by name match

    def test_stores_occupations_awards_and_niche_facts(self, enrich_db):
        enrich_db.execute(
            "INSERT INTO person_enrichment (nconst, wikidata_id) VALUES (?, ?)",
            ("nm0000001", "Q37001"),
        )
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=self._entity()),
            mock.patch.object(enrich, "wikidata_get_labels", return_value=self._labels()),
        ):
            enrich.enrich_person_wikidata(enrich_db, "nm0000001", force=True)

        occupations = {
            r["occupation_label"]
            for r in enrich_db.execute(
                "SELECT occupation_label FROM person_occupations WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert occupations == {"film actor", "film director"}

        awards = {
            r["result"]: r["award_label"]
            for r in enrich_db.execute(
                "SELECT result, award_label FROM person_awards WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert awards == {"won": "Academy Award", "nominated": "Golden Globe Award"}

        facts = {
            r["fact_type"]: r["value_label"]
            for r in enrich_db.execute(
                "SELECT fact_type, value_label FROM person_wikidata_facts WHERE nconst = ?", ("nm0000001",)
            )
        }
        assert facts == {
            "notable_work": "Some Notable Film",
            "medical_condition": "influenza",
            "instrument": "guitar",
        }


class TestEnrichPersonPreservesWikidataColumnsOnRefresh:
    """Regression coverage for: enrich_person used a blanket INSERT OR
    REPLACE on person_enrichment, which also carries Wikidata-derived
    columns (wd_gender, native_name, death details' sibling columns, ...)
    written separately by enrich_person_wikidata. Because those columns
    weren't in enrich_person's own INSERT column list, a later TMDB-only
    re-enrichment would silently null them all out via SQLite's REPLACE
    semantics (delete-then-insert). Fixed with an explicit upsert that only
    touches enrich_person's own columns."""

    def test_tmdb_reenrichment_does_not_wipe_wikidata_columns(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"person_results": [{"id": 42}]}),
            mock.patch.object(enrich, "tmdb_person_detail", return_value=_tmdb_person_detail(42)),
        ):
            enrich.enrich_person(enrich_db, "nm0000001")

        # Simulate enrich_person_wikidata having already run and set WD columns.
        enrich_db.execute(
            "UPDATE person_enrichment SET wd_gender = ?, native_name = ? WHERE nconst = ?",
            ("male", "三船 敏郎", "nm0000001"),
        )
        enrich_db.commit()

        # A later force TMDB-only re-enrichment must not wipe those columns.
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"person_results": [{"id": 42}]}),
            mock.patch.object(enrich, "tmdb_person_detail", return_value=_tmdb_person_detail(42)),
        ):
            enrich.enrich_person(enrich_db, "nm0000001", force=True)

        row = enrich_db.execute(
            "SELECT wd_gender, native_name FROM person_enrichment WHERE nconst = ?", ("nm0000001",)
        ).fetchone()
        assert row["wd_gender"] == "male"
        assert row["native_name"] == "三船 敏郎"


class TestEnsureSchemaMigratesExistingPersonEnrichmentTable:
    """Regression coverage for: CREATE TABLE IF NOT EXISTS is a no-op on a
    table that already exists — it does NOT add new columns. Every deployed
    database already had a person_enrichment table before this session's
    Wikidata columns were added to its CREATE TABLE definition, so those
    columns would never actually appear without an explicit ALTER TABLE.
    Confirmed live: ensure_schema() ran clean on the real database, then
    enrich_person() immediately crashed with "table person_enrichment has
    no column named wikidata_id". title_enrichment already had a
    corresponding migration list for exactly this reason; person_enrichment
    only had one hardcoded column (filmography_completed) before this fix."""

    def test_new_wikidata_columns_are_added_to_pre_existing_table(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        # Simulate a deployed DB: person_enrichment exists but predates the
        # Wikidata columns (mirrors the table's shape before this session).
        conn.execute("""
            CREATE TABLE person_enrichment (
                nconst TEXT PRIMARY KEY,
                tmdb_id INTEGER,
                profile_path TEXT,
                biography TEXT,
                birthday TEXT,
                deathday TEXT,
                gender INTEGER,
                also_known_as TEXT,
                place_of_birth TEXT,
                homepage TEXT,
                enriched_at TEXT
            )
        """)
        conn.commit()

        enrich.ensure_schema(conn)

        cols = {row[1] for row in conn.execute("PRAGMA table_info(person_enrichment)").fetchall()}
        for expected in ("wikidata_id", "wd_gender", "native_name", "native_name_lang",
                         "birth_name", "nickname", "handedness", "known_for_department"):
            assert expected in cols, f"{expected} missing after migration"


class TestCollectPersonsCreditCountColumn:
    """Regression coverage for: every bulk person-collection query ordered
    by persons.creditCount, a column that has never existed on this
    dataset's persons table (confirmed live: 'no such column: creditCount'
    on the very first --batch-persons run against the real database).
    This affected _collect_persons (--batch-persons), _collect_expand_persons
    (--expand), and _run_auto's watched-persons step — meaning bulk person
    enrichment was never actually runnable through any CLI path, which is
    the real reason it was still essentially unstarted (10 persons, all
    from manual UI clicks) despite 26K+ people credited on watched titles."""

    @pytest.fixture()
    def persons_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, titleType TEXT, isWatched INTEGER DEFAULT 0);
            CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT);
            CREATE TABLE principals (tconst TEXT, nconst TEXT, category TEXT);
            CREATE TABLE person_enrichment (nconst TEXT PRIMARY KEY);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY);
        """)
        # nm_prolific appears on 2 watched titles, nm_single on 1.
        conn.execute("INSERT INTO titles VALUES ('tt1', 'movie', 1)")
        conn.execute("INSERT INTO titles VALUES ('tt2', 'movie', 1)")
        conn.execute("INSERT INTO titles VALUES ('tt3', 'movie', 0)")  # unwatched, excluded
        conn.execute("INSERT INTO persons VALUES ('nm_prolific', 'Prolific Person')")
        conn.execute("INSERT INTO persons VALUES ('nm_single', 'Single-Credit Person')")
        conn.execute("INSERT INTO principals VALUES ('tt1', 'nm_prolific', 'actor')")
        conn.execute("INSERT INTO principals VALUES ('tt2', 'nm_prolific', 'actor')")
        conn.execute("INSERT INTO principals VALUES ('tt1', 'nm_single', 'director')")
        conn.execute("INSERT INTO principals VALUES ('tt3', 'nm_single', 'actor')")  # unwatched-only credit
        conn.commit()
        yield conn
        conn.close()

    def test_collect_persons_does_not_raise_and_orders_by_credit_count(self, persons_db):
        args = argparse.Namespace(persons=[], batch_persons=True, force=False, batch_size=0)
        result = enrich._collect_persons(persons_db, args)
        assert result == ["nm_prolific", "nm_single"]

    def test_collect_persons_excludes_already_enriched(self, persons_db):
        persons_db.execute("INSERT INTO person_enrichment (nconst) VALUES ('nm_prolific')")
        persons_db.commit()
        args = argparse.Namespace(persons=[], batch_persons=True, force=False, batch_size=0)
        result = enrich._collect_persons(persons_db, args)
        assert result == ["nm_single"]

    def test_collect_expand_persons_does_not_raise(self, persons_db):
        persons_db.execute("INSERT INTO title_enrichment (tconst) VALUES ('tt1')")
        persons_db.commit()
        result = enrich._collect_expand_persons(persons_db, batch_size=0)
        assert set(result) == {"nm_prolific", "nm_single"}


def _tmdb_detail_semantic(tmdb_id: int, *, keywords=None) -> dict:
    """A realistic response to the NARROWED semantic request
    (append_to_response=keywords,external_ids only) — base detail
    fields plus just those two sections, never credits/images/videos/
    recommendations/release_dates."""
    return {
        "id": tmdb_id,
        "overview": "A thrilling story about a hero.",
        "tagline": "Nothing is as it seems.",
        "genres": [{"name": "Action"}],
        "origin_country": ["US"],
        "original_language": "en",
        "external_ids": {"wikidata_id": "Q12345"},
        "keywords": {"keywords": keywords if keywords is not None else [{"id": 1, "name": "hero"}]},
    }


class TestTmdbMovieDetailSemanticRequestShape:
    """R4-2C.3A.3B §7: the semantic request must exclude credits/images/
    videos/recommendations/release_dates, and the existing full-detail
    `tmdb_movie_detail` (used by manual 'Fetch metadata') must be
    completely unaffected."""

    def test_semantic_url_excludes_media_and_detail_extras(self):
        captured = {}

        def fake_get(url, label=""):
            captured["url"] = url
            return None

        with mock.patch.object(enrich, "_tmdb_get", side_effect=fake_get):
            enrich.tmdb_movie_detail_semantic(999)

        url = captured["url"]
        assert "append_to_response=keywords,external_ids" in url
        for excluded in ("credits", "images", "videos", "recommendations", "release_dates"):
            assert excluded not in url, f"semantic request must not include {excluded!r}"

    def test_full_detail_url_unchanged(self):
        """Regression against accidentally narrowing the existing manual
        enrichment request when adding the semantic one."""
        captured = {}

        def fake_get(url, label=""):
            captured["url"] = url
            return None

        with mock.patch.object(enrich, "_tmdb_get", side_effect=fake_get):
            enrich.tmdb_movie_detail(999)

        url = captured["url"]
        for included in ("credits", "keywords", "images", "videos", "external_ids", "recommendations", "release_dates"):
            assert included in url, f"tmdb_movie_detail must still request {included!r}"


class TestEnrichTitleSemantic:
    """R4-2C.3A.3B §19-21: the semantic-only write path must touch only
    title_enrichment's semantic columns + title_keywords + the derived
    effective-genre facets — never media/detail extras or DDD — and
    must never NULL out unrelated existing fields on a title that was
    previously fully enriched via enrich_title."""

    def test_successful_semantic_enrich_stores_expected_fields(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001")

        assert result is not None
        assert result["tmdb_id"] == 999
        assert result["matched"] is True
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["overview"] == "A thrilling story about a hero."
        assert row["tagline"] == "Nothing is as it seems."
        assert row["wikidata_id"] == "Q12345"
        assert json.loads(row["origin_country"]) == ["US"]
        assert row["original_language"] == "en"

        kw = {r["keyword"] for r in enrich_db.execute(
            "SELECT keyword FROM title_keywords WHERE tconst = ?", ("tt0000001",)
        )}
        assert kw == {"hero"}

    def test_tv_result_is_fully_supported_not_refused(self, enrich_db):
        """Unlike enrich_title_full_detail (movie-shaped extraction:
        budget/revenue/release_dates, genuinely refuses TV) and
        enrich_title (same movie-shaped extraction), this function's
        fields are identical in shape on a TMDB /tv/ response -- real
        TV support, not a refusal. Only the keywords key differs
        (movie nests under "keywords", tv under "results")."""
        tv_detail = {
            "id": 4321,
            "overview": "A gripping series.",
            "tagline": "Every episode matters.",
            "genres": [{"name": "Drama"}],
            "origin_country": ["GB"],
            "original_language": "en",
            "external_ids": {"wikidata_id": "Q99999"},
            "keywords": {"results": [{"id": 7, "name": "anthology"}]},
        }
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb",
                               return_value={"movie_results": [], "tv_results": [{"id": 4321}]}),
            mock.patch.object(enrich, "tmdb_tv_detail_semantic", return_value=tv_detail) as m,
        ):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001")
        m.assert_called_once_with(4321)
        assert result["tmdb_id"] == 4321
        assert result["matched"] is True
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["overview"] == "A gripping series."
        assert row["wikidata_id"] == "Q99999"
        assert row["tmdb_media_type"] == "tv"
        kw = {r["keyword"] for r in enrich_db.execute(
            "SELECT keyword FROM title_keywords WHERE tconst = ?", ("tt0000001",)
        )}
        assert kw == {"anthology"}

    def test_never_writes_media_or_detail_extras(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        for table in ("title_images", "title_videos", "title_certifications", "title_recommendations", "title_triggers"):
            n = enrich_db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE tconst = ?", ("tt0000001",)
            ).fetchone()[0]
            assert n == 0, f"semantic enrichment wrote to {table}, which it must never touch"

    def test_never_calls_ddd(self, enrich_db):
        """Semantic-only enrichment must not even import/call the DDD
        path — proven by leaving ddd_find_by_imdb unmocked (real network
        code) and confirming it's simply never reached."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", side_effect=AssertionError("DDD must not be called by semantic enrichment")),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")  # would raise if DDD were reached

    def test_preserves_unrelated_full_detail_fields_on_refresh(self, enrich_db):
        """A title fully enriched via enrich_title (budget, revenue,
        poster_path, ...) must keep those fields when a later semantic
        refresh runs — a column-specific UPSERT, never a full-row
        REPLACE that substitutes NULL for anything the slim payload
        doesn't carry."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        # Force a semantic refresh with slightly different semantic data.
        semantic_detail = _tmdb_detail_semantic(999)
        semantic_detail["overview"] = "An updated overview."
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=semantic_detail),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["overview"] == "An updated overview.", "semantic fields should update"
        assert row["poster_path"] == "/poster.jpg", "full-detail-only field was wiped by semantic refresh"
        assert row["budget"] == 1_000_000, "full-detail-only field was wiped by semantic refresh"
        assert row["revenue"] == 5_000_000, "full-detail-only field was wiped by semantic refresh"

    def test_failed_lookup_never_deletes_existing_keywords(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        kw = {r["keyword"] for r in enrich_db.execute(
            "SELECT keyword FROM title_keywords WHERE tconst = ?", ("tt0000001",)
        )}
        assert kw == {"hero"}, "a failed re-fetch must not delete previously-known keywords"

    def test_successful_response_with_genuinely_empty_keywords_clears_stale_rows(self, enrich_db):
        """Distinguish 'request failed' (keywords preserved, tested
        above) from 'request succeeded, source now says zero keywords'
        (the response is authoritative once it succeeds)."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        empty_kw_detail = _tmdb_detail_semantic(999, keywords=[])
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=empty_kw_detail),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        n = enrich_db.execute(
            "SELECT COUNT(*) FROM title_keywords WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n == 0

    def test_refreshes_effective_genre_facets(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        facets = {r["genre"] for r in enrich_db.execute(
            "SELECT genre FROM title_genres WHERE tconst = ?", ("tt0000001",)
        )}
        assert "Action" in facets  # from titles.genres, IMDb canonical — untouched and still present

    def test_default_still_syncs_effective_genres_unaffected_by_new_parameter(self, enrich_db):
        """R4-2C.3A.3C.2B: sync_effective_genres defaults to True — every
        existing/manual caller (not passing the new kwarg at all) must
        see byte-identical behavior to before this parameter existed."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")  # no sync_effective_genres passed

        n = enrich_db.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n > 0, "default behavior (no kwarg) must still sync effective genres"

    def test_sync_effective_genres_false_defers_the_projection(self, enrich_db):
        """The pilot executor's actual contract: TMDB source data and
        keywords are written normally; only the title_genres projection
        is deferred."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001", sync_effective_genres=False)

        assert result["tmdb_id"] == 999, "source data must still be written"
        row = enrich_db.execute(
            "SELECT tmdb_id, overview, wikidata_id FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["overview"] == "A thrilling story about a hero."
        assert row["wikidata_id"] == "Q12345"
        kw = {r["keyword"] for r in enrich_db.execute(
            "SELECT keyword FROM title_keywords WHERE tconst = ?", ("tt0000001",)
        )}
        assert kw == {"hero"}, "keywords must still be written when genre sync is deferred"

        n = enrich_db.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n == 0, "the effective-facet projection must be deferred, not written"

    def test_genuine_no_match_stores_blank_semantic_record(self, enrich_db):
        """A genuine no-match is a SUCCESSFUL /find response with an
        empty movie_results list — TMDB's /find always returns 200 for
        a well-formed IMDb ID, never None, when nothing matches. This
        (not a None find result — see TestTmdbFindFailureVsNoMatch
        below) is the only case that should durably persist tmdb_id=NULL."""
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] is None
        assert result["matched"] is False
        row = enrich_db.execute(
            "SELECT tmdb_id FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] is None


class TestTmdbFindFailureVsNoMatch:
    """R4-2C.3A.3C.2A: `tmdb_find_by_imdb` returning None is a
    transport/API failure (retries exhausted or non-200 status) — TMDB's
    /find endpoint always returns 200 with empty result lists for a
    genuinely unmatched IMDb ID. Before this correction,
    enrich_title_semantic collapsed both into the same durable
    tmdb_id=NULL write, which would have poisoned a transient network
    blip into a permanent ATTEMPTED_NO_MATCH — silently skipped forever
    by the planner's default (non-retry) policy. This is exactly the
    ambiguity the R4-2C.3A.3C.2A executor-implementation order required
    resolved before building execution logic on top of it."""

    def test_find_failure_with_no_existing_row_creates_nothing(self, enrich_db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001")

        assert result is None, "a failure must not be reported as a completed attempt"
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is None, "no title_enrichment row means TMDB_UNATTEMPTED — retried next run automatically"

    def test_detail_fetch_failure_after_match_with_no_existing_row_creates_nothing(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=None),
        ):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001")

        assert result is None
        row = enrich_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is None

    def test_find_failure_with_existing_matched_row_preserves_it_unchanged(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] == 999
        row = enrich_db.execute(
            "SELECT tmdb_id, overview FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["overview"] == "A thrilling story about a hero."

    def test_find_failure_with_existing_no_match_row_preserves_it_unchanged(self, enrich_db):
        """Generalizes the old force-preserves-matched-data rule: a
        failed re-fetch must not overwrite ANY prior state, including a
        prior genuine no-match — not just a prior match."""
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        assert result is not None
        assert result["tmdb_id"] is None
        row = enrich_db.execute(
            "SELECT tmdb_id FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is not None, "the prior genuine no-match row must not be deleted by a failed retry"
        assert row["tmdb_id"] is None

    def test_genuine_no_match_is_retry_gated_but_failure_is_not(self, enrich_db):
        """The actual planner-visible consequence of the distinction:
        a genuine no-match becomes ATTEMPTED_NO_MATCH (ignored by
        plan_title's default policy, needs --retry-tmdb-no-match); a
        failure leaves the title TMDB_UNATTEMPTED (always eligible,
        no flag needed)."""
        from pipeline.semantic_enrich import tmdb_attempt_state, TMDB_UNATTEMPTED, TMDB_ATTEMPTED_NO_MATCH

        enrich_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
            ("tt_failure", "Failure Movie", "Drama"),
        )
        enrich_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, genres) VALUES (?, ?, ?)",
            ("tt_no_match", "No Match Movie", "Drama"),
        )
        enrich_db.commit()

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=None):
            enrich.enrich_title_semantic(enrich_db, "tt_failure")
        assert tmdb_attempt_state(enrich_db, "tt_failure") == TMDB_UNATTEMPTED

        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}):
            enrich.enrich_title_semantic(enrich_db, "tt_no_match")
        assert tmdb_attempt_state(enrich_db, "tt_no_match") == TMDB_ATTEMPTED_NO_MATCH


class TestEnrichTitleWikidataSemantic:
    """R4-2C.3A.3C.2A: the pilot executor's Wikidata step. Sibling to
    enrich_title_semantic's TMDB-side scope discipline — genres (P136)
    only, never the awards/reviews/assessments/themes enrich_title_wikidata
    also writes. Requires title_wikidata_attempts to be installed and
    durably records its own outcome there (enrich_title_wikidata never
    does either)."""

    @pytest.fixture()
    def wd_db(self, enrich_db):
        from pipeline.wikidata_attempts import apply_wikidata_attempts_schema
        apply_wikidata_attempts_schema(enrich_db)
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, ?, ?)",
            ("tt0000001", 999, "Q44578"),
        )
        enrich_db.commit()
        return enrich_db

    def test_requires_attempts_table_installed(self, enrich_db):
        """enrich_db (unlike wd_db) has NOT installed the attempts
        table — this must fail closed, not silently fall back to
        pre-migration inference (that fallback belongs only to the
        read-side effective_attempt_state planner, never to a write path)."""
        enrich_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, ?, ?)",
            ("tt0000001", 999, "Q44578"),
        )
        enrich_db.commit()
        with pytest.raises(RuntimeError):
            enrich.enrich_title_wikidata_semantic(enrich_db, "tt0000001")

    def test_no_wikidata_id_returns_none(self, wd_db):
        wd_db.execute("UPDATE title_enrichment SET wikidata_id = NULL WHERE tconst = ?", ("tt0000001",))
        wd_db.commit()
        result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")
        assert result is None
        row = wd_db.execute(
            "SELECT * FROM title_wikidata_attempts WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row is None

    def test_entity_fetch_failure_records_failed(self, wd_db):
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=None):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "failed"
        row = wd_db.execute(
            "SELECT status, attempted_at, completed_at FROM title_wikidata_attempts WHERE tconst = ?",
            ("tt0000001",),
        ).fetchone()
        assert row["status"] == "failed"
        assert row["completed_at"] is None, "a failure has no completion, only an attempt time"

    def test_entity_fetch_failure_preserves_existing_genre_rows(self, wd_db):
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            ("tt0000001", "Q200092", "horror film"),
        )
        wd_db.commit()
        with mock.patch.object(enrich, "wikidata_get_entity", return_value=None):
            enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001", force=True)

        rows = wd_db.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchall()
        assert [r[0] for r in rows] == ["Q200092"], "a failed retry must never delete prior good genre data"

    def test_entity_with_genres_records_success_and_stores_rows(self, wd_db):
        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "success_with_genres"
        assert result["genre_count"] == 1
        genre_rows = wd_db.execute(
            "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchall()
        assert [(r[0], r[1]) for r in genre_rows] == [("Q200092", "horror film")]
        attempt_row = wd_db.execute(
            "SELECT status FROM title_wikidata_attempts WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert attempt_row["status"] == "success_with_genres"

    def test_default_still_syncs_effective_genres_unaffected_by_new_parameter(self, wd_db):
        """R4-2C.3A.3C.2B: default True, byte-identical to prior behavior
        for every existing/manual caller."""
        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")  # no kwarg passed

        n = wd_db.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n > 0, "default behavior (no kwarg) must still sync effective genres"

    def test_sync_effective_genres_false_defers_the_projection(self, wd_db):
        """The pilot executor's actual contract: Wikidata source
        (title_wikidata_genres) and attempt-state are written normally;
        only the title_genres projection is deferred."""
        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001", sync_effective_genres=False)

        assert result["status"] == "success_with_genres"
        genre_rows = wd_db.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchall()
        assert [r[0] for r in genre_rows] == ["Q200092"], "source Wikidata genre rows must still be written"
        attempt_row = wd_db.execute(
            "SELECT status FROM title_wikidata_attempts WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert attempt_row["status"] == "success_with_genres", "attempt state must still be recorded"

        n = wd_db.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n == 0, "the effective-facet projection must be deferred, not written"

    def test_entity_with_zero_genres_records_success_no_genres(self, wd_db):
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "success_no_genres"
        assert result["genre_count"] == 0
        n = wd_db.execute(
            "SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n == 0
        attempt_row = wd_db.execute(
            "SELECT status FROM title_wikidata_attempts WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert attempt_row["status"] == "success_no_genres"

    def test_never_touches_awards_reviews_or_themes(self, wd_db):
        """Scope discipline: only P136 genres, never the other
        properties enrich_title_wikidata also fetches from the same
        entity payload."""
        entity = {
            "claims": {
                "P136": [_wd_qid_claim("Q200092")],
                "P166": [_wd_qid_claim("Q123456")],
                "P921": [_wd_qid_claim("Q789")],
            }
        }
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert wd_db.execute("SELECT COUNT(*) FROM title_awards").fetchone()[0] == 0
        assert wd_db.execute("SELECT COUNT(*) FROM title_wikidata_themes").fetchone()[0] == 0

    def test_default_skips_when_attempt_already_exists(self, wd_db):
        from pipeline.wikidata_attempts import record_attempt, WD_SUCCESS_NO_GENRES
        record_attempt(wd_db, "tt0000001", WD_SUCCESS_NO_GENRES)
        wd_db.commit()

        with mock.patch.object(enrich, "wikidata_get_entity") as mock_entity:
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        mock_entity.assert_not_called()
        assert result["status"] == WD_SUCCESS_NO_GENRES

    def test_force_reattempts_despite_existing_attempt(self, wd_db):
        from pipeline.wikidata_attempts import record_attempt, WD_FAILED
        record_attempt(wd_db, "tt0000001", WD_FAILED, reason="prior failure")
        wd_db.commit()

        entity = {"claims": {"P136": [_wd_qid_claim("Q200092")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001", force=True)

        assert result["status"] == "success_with_genres"

    # ── R4-2C.3A.3C.2A CORRECTION §7-9: success must replace stale state ──

    def test_success_with_genres_replaces_stale_prior_genre_rows(self, wd_db):
        """A successful retry with a different genre set must not leave
        the old rows behind alongside the new ones."""
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES "
            "('tt0000001', 'Q_OLD_1', 'old genre one'), ('tt0000001', 'Q_OLD_2', 'old genre two')"
        )
        from pipeline.wikidata_attempts import record_attempt, WD_FAILED
        record_attempt(wd_db, "tt0000001", WD_FAILED, reason="prior failure, rows predate it")
        wd_db.commit()

        entity = {"claims": {"P136": [_wd_qid_claim("Q_NEW_1"), _wd_qid_claim("Q_NEW_2")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(
                enrich, "wikidata_get_labels",
                return_value={"Q_NEW_1": "new genre one", "Q_NEW_2": "new genre two"},
            ),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001", force=True)

        assert result["status"] == "success_with_genres"
        rows = {
            r["genre_qid"]: r["genre_label"] for r in wd_db.execute(
                "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?",
                ("tt0000001",),
            )
        }
        assert rows == {"Q_NEW_1": "new genre one", "Q_NEW_2": "new genre two"}, (
            "old Q_OLD_1/Q_OLD_2 rows must not survive a successful replacement"
        )

    def test_success_no_genres_clears_stale_prior_genre_rows(self, wd_db):
        """R4-2C.3A.3C.2A Correction B: the bug this regression locks in
        — a retry that newly resolves to zero genres must clear old
        rows, or SUCCESS_NO_GENRES would coexist with real genre rows,
        which effective_attempt_state's own consistency check rejects."""
        wd_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES "
            "('tt0000001', 'Q_OLD_1', 'old genre one')"
        )
        from pipeline.wikidata_attempts import (
            record_attempt, WD_FAILED, effective_attempt_state, WD_SUCCESS_NO_GENRES,
        )
        record_attempt(wd_db, "tt0000001", WD_FAILED, reason="prior failure, row predates it")
        wd_db.commit()

        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001", force=True)

        assert result["status"] == WD_SUCCESS_NO_GENRES
        n = wd_db.execute(
            "SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst = ?", ("tt0000001",)
        ).fetchone()[0]
        assert n == 0, "stale Q_OLD_1 row must be cleared, not left alongside SUCCESS_NO_GENRES"
        # The consistency helper must accept this state without raising.
        assert effective_attempt_state(wd_db, "tt0000001") == WD_SUCCESS_NO_GENRES

    # ── R4-2C.3A.3C.2A CORRECTION §10-12: label-lookup semantics ──

    def test_all_labels_resolve(self, wd_db):
        entity = {"claims": {"P136": [_wd_qid_claim("Q1"), _wd_qid_claim("Q2")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(
                enrich, "wikidata_get_labels", return_value={"Q1": "genre one", "Q2": "genre two"},
            ),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "success_with_genres"
        assert result["genre_count"] == 2
        rows = {
            r["genre_qid"]: r["genre_label"] for r in wd_db.execute(
                "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?",
                ("tt0000001",),
            )
        }
        assert rows == {"Q1": "genre one", "Q2": "genre two"}

    def test_partial_label_resolution_retains_all_qids(self, wd_db):
        """One QID's label resolves, the other's doesn't (e.g. a partial
        Wikidata labels-batch response) — both P136 QIDs must still be
        stored; the unresolved one falls back to its bare QID string,
        never a fabricated English label."""
        entity = {"claims": {"P136": [_wd_qid_claim("Q1"), _wd_qid_claim("Q2")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={"Q1": "genre one"}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "success_with_genres"
        assert result["genre_count"] == 2
        rows = {
            r["genre_qid"]: r["genre_label"] for r in wd_db.execute(
                "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?",
                ("tt0000001",),
            )
        }
        assert rows == {"Q1": "genre one", "Q2": "Q2"}, (
            "Q2 must be retained with its bare QID as a fallback label, not dropped"
        )

    def test_label_helper_total_failure_still_stores_qids_with_qid_fallback(self, wd_db):
        """wikidata_get_labels never raises or signals failure distinctly
        — a total label-lookup failure returns {} indistinguishably from
        'nothing had a label.' The genre QIDs (the real source evidence)
        must still be stored, and the attempt must still be a success,
        never downgraded to FAILED because of the label step alone."""
        entity = {"claims": {"P136": [_wd_qid_claim("Q1"), _wd_qid_claim("Q2")]}}
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value=entity),
            mock.patch.object(enrich, "wikidata_get_labels", return_value={}),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "success_with_genres"
        assert result["genre_count"] == 2
        rows = {
            r["genre_qid"]: r["genre_label"] for r in wd_db.execute(
                "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?",
                ("tt0000001",),
            )
        }
        assert rows == {"Q1": "Q1", "Q2": "Q2"}

    def test_no_p136_claims_is_success_no_genres_independent_of_label_helper(self, wd_db):
        with (
            mock.patch.object(enrich, "wikidata_get_entity", return_value={"claims": {}}),
            mock.patch.object(
                enrich, "wikidata_get_labels", side_effect=AssertionError("must not be called"),
            ),
        ):
            result = enrich.enrich_title_wikidata_semantic(wd_db, "tt0000001")

        assert result["status"] == "success_no_genres"
        assert result["genre_count"] == 0


class TestEnrichTitleSemanticEnrichedAtOwnership:
    """R4-2C.3A.3B correction: `enriched_at` is `enrich_title`'s
    full-detail-enrichment freshness timestamp. A semantic-only write
    must never set or refresh it — full enrichment must remain exactly
    as stale/fresh as it genuinely is, independent of semantic-only
    activity."""

    def test_new_semantic_only_title_has_null_enriched_at(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        row = enrich_db.execute(
            "SELECT tmdb_id, enriched_at FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] == 999
        assert row["enriched_at"] is None

    def test_existing_full_enrichment_timestamp_preserved_byte_for_byte(self, enrich_db):
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            enrich.enrich_title(enrich_db, "tt0000001")

        original_row = enrich_db.execute(
            "SELECT enriched_at FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        original_enriched_at = original_row["enriched_at"]
        assert original_enriched_at is not None

        semantic_detail = _tmdb_detail_semantic(999)
        semantic_detail["overview"] = "An updated overview from a semantic refresh."
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=semantic_detail),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        row = enrich_db.execute(
            "SELECT overview, enriched_at FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["overview"] == "An updated overview from a semantic refresh."
        assert row["enriched_at"] == original_enriched_at, (
            "semantic-only refresh must not touch the full-enrichment freshness timestamp"
        )

    def test_no_match_semantic_attempt_has_null_enriched_at(self, enrich_db):
        with mock.patch.object(enrich, "tmdb_find_by_imdb", return_value={"movie_results": []}):
            enrich.enrich_title_semantic(enrich_db, "tt0000001", force=True)

        row = enrich_db.execute(
            "SELECT tmdb_id, enriched_at FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["tmdb_id"] is None
        assert row["enriched_at"] is None

    def test_full_enrichment_not_skipped_after_semantic_only_touched_title(self, enrich_db):
        """A title that only ever received semantic-only enrichment
        (enriched_at NULL) must still be eligible for a real
        enrich_title(force=False) call — semantic-only work must never
        suppress a legitimate future full-detail refresh."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        row = enrich_db.execute(
            "SELECT enriched_at FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["enriched_at"] is None  # precondition

        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail", return_value=_tmdb_detail(999)),
            mock.patch.object(enrich, "ddd_find_by_imdb", return_value=None),
        ):
            result = enrich.enrich_title(enrich_db, "tt0000001", force=False)

        assert result is not None
        assert result["poster_path"] == "/poster.jpg", (
            "full enrichment was incorrectly skipped as if the title were already fresh"
        )
        row = enrich_db.execute(
            "SELECT enriched_at, poster_path FROM title_enrichment WHERE tconst = ?", ("tt0000001",)
        ).fetchone()
        assert row["enriched_at"] is not None
        assert row["poster_path"] == "/poster.jpg"

    def test_semantic_idempotence_does_not_depend_on_enriched_at(self, enrich_db):
        """Since enriched_at can't drive staleness for a semantic-only
        row, a second call without force must still skip — proven by a
        second call whose mocks would raise if actually invoked."""
        with (
            mock.patch.object(enrich, "tmdb_find_by_imdb", return_value=_tmdb_find_result(999)),
            mock.patch.object(enrich, "tmdb_movie_detail_semantic", return_value=_tmdb_detail_semantic(999)),
        ):
            enrich.enrich_title_semantic(enrich_db, "tt0000001")

        def boom(*a, **kw):
            raise AssertionError("a second non-forced semantic call must not re-fetch")

        with mock.patch.object(enrich, "tmdb_find_by_imdb", side_effect=boom):
            result = enrich.enrich_title_semantic(enrich_db, "tt0000001", force=False)

        assert result is not None
        assert result["tmdb_id"] == 999

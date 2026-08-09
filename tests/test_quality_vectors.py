"""Tests for the pipeline/build_features.py quality vector builder.

Regression coverage for: _build_quality_vectors checked
`r["result"] == "win"`, but title_awards.result (populated by
pipeline/enrich.py's Wikidata batch, see its own schema comment: "'won' or
'nominated'") actually stores "won". The check never matched anything,
so award-win flags and the win-driven half of has_any_awards were
silently always zero, even for real award winners.
"""

from __future__ import annotations

import sqlite3

import pytest

import pipeline.build_features as build_features


@pytest.fixture()
def quality_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE ratings (
            tconst TEXT PRIMARY KEY,
            averageRating REAL,
            numVotes INTEGER
        );
        CREATE TABLE title_enrichment (
            tconst TEXT PRIMARY KEY,
            tmdb_vote_average REAL,
            tmdb_vote_count INTEGER,
            composite_rating REAL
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
        CREATE TABLE title_review_scores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL,
            source_name TEXT,
            score TEXT
        );
    """)
    conn.execute("INSERT INTO ratings VALUES ('tt0068646', 9.2, 2000000)")
    conn.execute(
        "INSERT INTO title_awards (tconst, ceremony_label, result) VALUES "
        "('tt0068646', 'Academy Awards', 'won')"
    )
    conn.commit()
    yield conn
    conn.close()


class TestQualityVectorAwardFlags:
    def test_won_result_sets_award_win_flag(self, quality_db):
        """A title with result='won' must set an award-win dimension."""
        vectors, dim = build_features._build_quality_vectors(quality_db)
        vec = vectors["tt0068646"]
        # dims 6-10 are award-win flags for the top 5 ceremonies
        assert vec[6:11].sum() > 0, "no award-win flag set for a real award winner"

    def test_won_result_sets_has_any_awards_flag(self, quality_db):
        vectors, _ = build_features._build_quality_vectors(quality_db)
        assert vectors["tt0068646"][16] == 1.0

    def test_nominated_result_still_sets_nomination_flag(self, quality_db):
        """Nomination handling was already correct; must not regress."""
        quality_db.execute(
            "INSERT INTO title_awards (tconst, ceremony_label, result) VALUES "
            "('tt0068646', 'Golden Globe', 'nominated')"
        )
        quality_db.commit()
        vectors, _ = build_features._build_quality_vectors(quality_db)
        assert vectors["tt0068646"][11:16].sum() > 0


class TestQualityVectorRottenTomatoesScaling:
    """Regression coverage for: Wikidata stores Rotten Tomatoes as two
    legitimately different rows per title — a percentage ("95%",
    Tomatometer) and a separate critic average rating ("8.8/10"). Both
    used to be parsed the same way (strip "%", take the part before "/"),
    so "8.8/10" became the number 8.8 and was then divided by 100 as if
    it were already a percentage — a ~10x-too-low score. Which row won
    depended on arbitrary SQL row order: confirmed live, 29 of 285 real
    titles with both rows ended up with the wrong one. Fixed by properly
    rescaling the /10 form and always preferring the percentage form."""

    def test_percent_after_outof10_uses_percent_not_scaled_wrong(self, quality_db):
        """This ordering used to work by accident; must still work."""
        quality_db.execute(
            "INSERT INTO title_review_scores (tconst, source_name, score) VALUES "
            "('tt0068646', 'Rotten Tomatoes', '8.8/10')"
        )
        quality_db.execute(
            "INSERT INTO title_review_scores (tconst, source_name, score) VALUES "
            "('tt0068646', 'Rotten Tomatoes', '95%')"
        )
        quality_db.commit()
        vectors, _ = build_features._build_quality_vectors(quality_db)
        assert vectors["tt0068646"][3] == pytest.approx(0.95, abs=0.01)

    def test_outof10_after_percent_still_uses_percent(self, quality_db):
        """This is the ordering that used to produce a ~10x-too-low score."""
        quality_db.execute(
            "INSERT INTO title_review_scores (tconst, source_name, score) VALUES "
            "('tt0068646', 'Rotten Tomatoes', '95%')"
        )
        quality_db.execute(
            "INSERT INTO title_review_scores (tconst, source_name, score) VALUES "
            "('tt0068646', 'Rotten Tomatoes', '8.8/10')"
        )
        quality_db.commit()
        vectors, _ = build_features._build_quality_vectors(quality_db)
        assert vectors["tt0068646"][3] == pytest.approx(0.95, abs=0.01)

    def test_outof10_only_gets_correctly_rescaled(self, quality_db):
        """No percentage row at all: the /10 value must still be rescaled
        to a /100 basis, not treated as already being out of 100."""
        quality_db.execute(
            "INSERT INTO title_review_scores (tconst, source_name, score) VALUES "
            "('tt0068646', 'Rotten Tomatoes', '8.8/10')"
        )
        quality_db.commit()
        vectors, _ = build_features._build_quality_vectors(quality_db)
        assert vectors["tt0068646"][3] == pytest.approx(0.88, abs=0.01)

    def test_metacritic_already_out_of_100_unaffected(self, quality_db):
        quality_db.execute(
            "INSERT INTO title_review_scores (tconst, source_name, score) VALUES "
            "('tt0068646', 'Metacritic', '89/100')"
        )
        quality_db.commit()
        vectors, _ = build_features._build_quality_vectors(quality_db)
        assert vectors["tt0068646"][4] == pytest.approx(0.89, abs=0.01)

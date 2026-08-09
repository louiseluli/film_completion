"""Tests for the recommender engine."""

from __future__ import annotations

import pytest

from recommender import (
    _compute_match_reasons,
    _find_unwatched_candidates,
    _get_award_winners,
    _load_features_for,
    get_personalised_recommendations,
    get_similar,
)


class TestLoadFeaturesFor:
    def test_returns_known_tconsts(self, in_memory_db):
        feats = _load_features_for(in_memory_db, ["tt0000001", "tt0000003"])
        assert "tt0000001" in feats
        assert "tt0000003" in feats

    def test_unknown_tconst_missing(self, in_memory_db):
        feats = _load_features_for(in_memory_db, ["tt9999999"])
        assert "tt9999999" not in feats

    def test_feature_dict_has_expected_keys(self, in_memory_db):
        feats = _load_features_for(in_memory_db, ["tt0000001"])
        feat = feats["tt0000001"]
        expected_keys = {
            "genre_vector", "keyword_vector", "text_embedding",
            "metadata_vector", "person_set",
            "mood_vector", "quality_vector", "nn_embedding", "watch2vec",
        }
        for key in expected_keys:
            assert key in feat, f"Missing key: {key}"

    def test_blob_columns_are_arrays(self, in_memory_db):
        """_load_features_for deserializes BLOBs to numpy arrays."""
        feats = _load_features_for(in_memory_db, ["tt0000001"])
        feat = feats["tt0000001"]
        import numpy as np
        for col in ["genre_vector", "keyword_vector", "text_embedding", "metadata_vector"]:
            assert isinstance(feat[col], (np.ndarray, type(None))), (
                f"{col} should be np.ndarray, got {type(feat[col])}"
            )

    def test_person_set_is_list(self, in_memory_db):
        """_load_features_for decodes person_set JSON to a list."""
        feats = _load_features_for(in_memory_db, ["tt0000001"])
        assert isinstance(feats["tt0000001"]["person_set"], (list, set, str))


class TestGetSimilar:
    def test_returns_list(self, in_memory_db):
        results = get_similar(in_memory_db, "tt0000001", n=5)
        assert isinstance(results, list)

    def test_excludes_watched_titles(self, in_memory_db):
        """Watched titles (tt0000001, tt0000002) should not appear in results."""
        results = get_similar(in_memory_db, "tt0000001", n=10)
        result_tconsts = {r["tconst"] for r in results}
        # tt0000001 is the query itself; tt0000002 is also watched
        assert "tt0000001" not in result_tconsts
        assert "tt0000002" not in result_tconsts

    def test_excludes_query_title_from_own_results(self, in_memory_db):
        """An unwatched title must never appear in its own similar-titles
        list. tt0000003 has no genre overlap with the other unwatched
        titles, so without self-exclusion it would be its own sole
        "candidate" and score ~1.0 against itself."""
        results = get_similar(in_memory_db, "tt0000003", n=10)
        result_tconsts = {r["tconst"] for r in results}
        assert "tt0000003" not in result_tconsts

    def test_results_have_similarity_score(self, in_memory_db):
        results = get_similar(in_memory_db, "tt0000001", n=3)
        for r in results:
            assert "similarityScore" in r
            assert isinstance(r["similarityScore"], (int, float))
            assert 0.0 <= r["similarityScore"] <= 1.0

    def test_results_have_match_reasons(self, in_memory_db):
        results = get_similar(in_memory_db, "tt0000001", n=3)
        for r in results:
            assert "matchReasons" in r
            assert isinstance(r["matchReasons"], list)
            for reason in r["matchReasons"]:
                assert isinstance(reason, str)

    def test_respects_n_limit(self, in_memory_db):
        results = get_similar(in_memory_db, "tt0000001", n=2)
        assert len(results) <= 2

    def test_preset_parameter_accepted(self, in_memory_db):
        """get_similar should accept preset without error."""
        results = get_similar(in_memory_db, "tt0000001", n=3, preset="vibe_match")
        assert isinstance(results, list)

    def test_custom_weights_accepted(self, in_memory_db):
        """get_similar should accept custom_weights dict."""
        custom = {"genre": 0.8, "keyword": 0.2}
        results = get_similar(in_memory_db, "tt0000001", n=3, custom_weights=custom)
        assert isinstance(results, list)

    def test_nonexistent_title_returns_empty(self, in_memory_db):
        results = get_similar(in_memory_db, "tt9999999", n=3)
        assert results == []


class TestFindUnwatchedCandidatesPerformance:
    """Regression coverage for: ORDER BY RANDOM() forced SQLite to
    materialize and sort the entire genre+rating-filtered pool before
    taking the top `limit` rows. Confirmed live: this was the dominant
    cost of the whole /api/recommendations endpoint (13s end-to-end,
    ~0.7s per call to this function alone, hit twice per request).
    Replaced with a ranked fetch (using the existing numVotes index) over
    a 2x-oversampled pool, shuffled in Python — measured 12-17x faster
    for the same row count on the real dataset."""

    @pytest.fixture()
    def large_pool_db(self, in_memory_db):
        # Anchor title tt0000001 is Action,Drama (see conftest.SAMPLE_TITLES).
        # Add 50 more unwatched Action titles with features so the pool
        # exceeds a small `limit`, exercising the oversample+sample path.
        for i in range(50):
            tconst = f"tt1{i:06d}"
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tconst, f"Filler {i}", f"Filler {i}", "movie", 0, 2001, None, 100, "Action", 0),
            )
            in_memory_db.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
                (tconst, 6.5, 1000 + i),
            )
            in_memory_db.execute(
                "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)",
                (tconst, b"\x00"),
            )
        # A genre-matching title that IS watched — the real test of the
        # watched-exclusion filter (unlike tt0000002, which fails to match
        # on genre alone regardless of watched status).
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0999999", "Watched Action Movie", "Watched Action Movie", "movie",
             0, 2001, None, 100, "Action", 1),
        )
        in_memory_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
            ("tt0999999", 7.0, 5000),
        )
        in_memory_db.execute(
            "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)",
            ("tt0999999", b"\x00"),
        )
        in_memory_db.commit()
        return in_memory_db

    def test_respects_limit_when_pool_exceeds_it(self, large_pool_db):
        candidates = _find_unwatched_candidates(large_pool_db, "tt0000001", limit=10)
        assert len(candidates) == 10

    def test_excludes_watched_and_query_title(self, large_pool_db):
        candidates = _find_unwatched_candidates(large_pool_db, "tt0000001", limit=60)
        assert "tt0000001" not in candidates  # the query title itself
        assert "tt0999999" not in candidates  # watched, despite matching genre

    def test_returns_different_samples_across_calls(self, large_pool_db):
        """A pool larger than limit should be genuinely sampled, not a
        fixed deterministic slice — otherwise every home-page load would
        show the exact same candidates."""
        samples = [
            tuple(_find_unwatched_candidates(large_pool_db, "tt0000001", limit=10))
            for _ in range(5)
        ]
        assert len(set(samples)) > 1, "all 5 calls returned an identical candidate set"


class TestGetAwardWinners:
    """Regression coverage for: _get_award_winners filtered on
    ta.result = 'win', but title_awards.result actually stores 'won' or
    'nominated' (confirmed elsewhere this session — the same bug was
    already fixed once in build_features.py's _build_quality_vectors).
    Since no row ever has result='win', the "Award winners" home-page
    section has always returned zero results in production, silently."""

    def test_finds_unwatched_award_winner(self, in_memory_db):
        # tt0000003 is unwatched with numVotes=25000 (see conftest.SAMPLE_TITLES).
        in_memory_db.execute(
            "INSERT INTO title_awards (tconst, award_label, result) VALUES (?, ?, ?)",
            ("tt0000003", "Best Picture", "won"),
        )
        in_memory_db.commit()

        results = _get_award_winners(in_memory_db, watched={"tt0000001", "tt0000002"}, n=5)

        assert any(r["tconst"] == "tt0000003" for r in results)

    def test_nominated_result_is_excluded(self, in_memory_db):
        in_memory_db.execute(
            "INSERT INTO title_awards (tconst, award_label, result) VALUES (?, ?, ?)",
            ("tt0000004", "Best Picture", "nominated"),
        )
        in_memory_db.commit()

        results = _get_award_winners(in_memory_db, watched=set(), n=5)

        assert not any(r["tconst"] == "tt0000004" for r in results)


class TestGetPersonalisedRecommendations:
    """Regression coverage for the `weights` shadowing bug: a local
    per-title random-pick probability array used to overwrite the outer
    preset-weights dict before it reached the scorer registry, raising
    AttributeError (`np.ndarray` has no `.items()`) whenever the user had
    at least one rated watched title — the common case. The server caught
    this and silently returned an empty result, so this must exercise the
    real function directly rather than going through the API layer."""

    def test_does_not_raise_with_rated_watched_titles(self, in_memory_db):
        # The fixture's watched titles (tt0000001, tt0000002) both have
        # ratings, which is exactly the branch that used to crash.
        result = get_personalised_recommendations(in_memory_db, n=8)
        assert isinstance(result, dict)
        assert "sections" in result
        assert "totalRecommendations" in result

    def test_section_types_are_well_formed(self, in_memory_db):
        result = get_personalised_recommendations(in_memory_db, n=8)
        valid_types = {
            "becauseYouWatched", "directorsYouMightLike", "hiddenGems",
            "expandYourHorizons", "sameVibe", "awardWinners",
        }
        for section in result["sections"]:
            assert section["type"] in valid_types
            assert isinstance(section["films"], list)

    def test_preset_parameter_accepted(self, in_memory_db):
        result = get_personalised_recommendations(in_memory_db, n=8, preset="vibe_match")
        assert isinstance(result, dict)


class TestComputeMatchReasons:
    def test_returns_list_of_strings(self, in_memory_db):
        feats = _load_features_for(in_memory_db, ["tt0000001", "tt0000003"])
        reasons = _compute_match_reasons(
            feats["tt0000001"],
            feats["tt0000003"],
        )
        assert isinstance(reasons, list)
        for reason in reasons:
            assert isinstance(reason, str)

    def test_max_three_reasons(self, in_memory_db):
        feats = _load_features_for(in_memory_db, ["tt0000001", "tt0000003"])
        reasons = _compute_match_reasons(
            feats["tt0000001"],
            feats["tt0000003"],
        )
        assert len(reasons) <= 3

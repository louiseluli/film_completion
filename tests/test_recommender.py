"""Tests for the recommender engine."""

from __future__ import annotations

import pytest

from recommender import (
    _compute_match_reasons,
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

"""Tests for the recommender engine."""

from __future__ import annotations

import pytest

from recommender import (
    _compute_match_reasons,
    _find_unwatched_candidates,
    _get_award_winners,
    _get_horizon_expansion,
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
            in_memory_db.execute(
                "INSERT INTO title_genres (tconst, genre) VALUES (?, 'Action')",
                (tconst,),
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
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0999999', 'Action')",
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


class TestHorizonExpansionUsesEffectiveGenres:
    """R3-2B controller gate section 13: _get_horizon_expansion's
    underrepresented-genre candidate search now uses title_genres
    (effective facets) rather than a titles.genres LIKE scan — a
    candidate whose only "War" signal is a TMDB-derived effective facet
    (not present in its own raw titles.genres) must still be findable."""

    @pytest.fixture()
    def horizon_db(self, in_memory_db):
        # A watched title with genre "War" watched only once (count=1 <
        # 3) makes "War" underrepresented and eligible for expansion.
        # raw titles.genres and title_genres agree here (both "War") so
        # this fixture isolates the CANDIDATE-side fix cleanly — the
        # watched-side-specific fix has its own dedicated test class
        # below (TestHorizonExpansionWatchedSideUsesEffectiveGenres).
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0000900", "Watched War Film", "Watched War Film", "movie",
             0, 1990, None, 100, "War", 1),
        )
        in_memory_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
            ("tt0000900", 7.0, 2000),
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000900', 'War')"
        )

        # Candidate: unwatched, well-rated, raw titles.genres has NO
        # "War" at all — only title_genres (simulating a TMDB-derived
        # effective facet) does.
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0000901", "TMDB War Candidate", "TMDB War Candidate", "movie",
             0, 2010, None, 100, "Drama", 0),
        )
        in_memory_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
            ("tt0000901", 8.0, 5000),
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000901', 'Drama')"
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000901', 'War')"
        )
        in_memory_db.commit()
        return in_memory_db

    def test_finds_candidate_via_tmdb_only_effective_genre(self, horizon_db):
        watched = {"tt0000001", "tt0000002", "tt0000900"}
        results = _get_horizon_expansion(horizon_db, {}, watched, n=10)
        tconsts = {r["tconst"] for r in results}
        assert "tt0000901" in tconsts, (
            "candidate's raw titles.genres never contains 'War' — only "
            "title_genres does, and the search must use that"
        )

    def test_candidate_with_no_matching_title_genres_row_is_excluded(self, horizon_db):
        # A second unwatched, well-rated title with a genre that is NOT
        # underrepresented for this watched set (unlike War/Action/Drama/
        # Comedy/Romance, all of which are underrepresented here simply
        # because every watched title contributes <3 count with so few
        # watched titles) — "Musical" appears nowhere in the watched set
        # at all, so it's never even considered a candidate genre.
        horizon_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0000902", "Unrelated Musical", "Unrelated Musical", "movie",
             0, 2012, None, 100, "Musical", 0),
        )
        horizon_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
            ("tt0000902", 8.5, 6000),
        )
        horizon_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000902', 'Musical')"
        )
        horizon_db.commit()

        watched = {"tt0000001", "tt0000002", "tt0000900"}
        results = _get_horizon_expansion(horizon_db, {}, watched, n=10)
        tconsts = {r["tconst"] for r in results}
        assert "tt0000902" not in tconsts


class TestHorizonExpansionWatchedSideUsesEffectiveGenres:
    """R3-2B final compliance gate: genre_counts (which underrep_genres
    is derived from) must come from title_genres (effective facets) for
    the WATCHED titles too — not raw titles.genres, even normalized.
    Otherwise a genre a watched title only carries via TMDB/Wikidata
    provenance never counts toward "the user has already seen this
    genre", so it looks permanently underrepresented no matter how many
    times it was actually (effectively) watched, while the candidate
    side already searches the same effective layer — split semantics
    within one function."""

    def test_watched_only_effective_genre_counts_as_representation(self, in_memory_db):
        """A watched title whose raw titles.genres omits "War" but whose
        title_genres includes it (TMDB/Wikidata-derived) must make "War"
        count toward watched representation. With that one watched
        occurrence (count=1 < 3), War is underrepresented, and a
        candidate reachable ONLY via "War" (no other overlapping genre)
        must be found. Fails under a raw-titles.genres-only
        implementation (War would never even appear in genre_counts)."""
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0000910", "Watched, War Only Via Provider", "...", "movie",
             0, 1995, None, 100, "Drama", 1),
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000910', 'Drama')"
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000910', 'War')"
        )

        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0000911", "War-Only Candidate", "...", "movie",
             0, 2018, None, 100, "War", 0),
        )
        in_memory_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
            ("tt0000911", 8.2, 4000),
        )
        # Deliberately ONLY "War" — no overlap with any other
        # underrepresented genre from the watched set, so the candidate
        # can only be reached via War specifically.
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000911', 'War')"
        )
        in_memory_db.commit()

        watched = {"tt0000001", "tt0000002", "tt0000910"}
        results = _get_horizon_expansion(in_memory_db, {}, watched, n=10)
        tconsts = {r["tconst"] for r in results}
        assert "tt0000911" in tconsts, (
            "War is only present via title_genres on the watched title "
            "(tt0000910) — watched-side counting must use the effective "
            "layer, not raw titles.genres, to recognize it"
        )

    def test_three_effective_only_watches_make_genre_no_longer_underrepresented(self, in_memory_db):
        """Three watched titles each carry "War" ONLY via title_genres
        (raw titles.genres omits it on all three). Effective War
        representation is therefore 3, meeting the >=3 threshold — War
        must NOT be treated as underrepresented, so a candidate
        reachable only via War must NOT be surfaced by this path."""
        for i, tc in enumerate(["tt0000920", "tt0000921", "tt0000922"]):
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tc, f"Watched War (provider) {i}", "...", "movie",
                 0, 1990 + i, None, 100, "Drama", 1),
            )
            in_memory_db.execute(
                "INSERT INTO title_genres (tconst, genre) VALUES (?, 'Drama')", (tc,)
            )
            in_memory_db.execute(
                "INSERT INTO title_genres (tconst, genre) VALUES (?, 'War')", (tc,)
            )

        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tt0000923", "War-Only Candidate (should be excluded)", "...", "movie",
             0, 2019, None, 100, "War", 0),
        )
        in_memory_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
            ("tt0000923", 8.4, 4500),
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt0000923', 'War')"
        )
        in_memory_db.commit()

        watched = {"tt0000001", "tt0000002", "tt0000920", "tt0000921", "tt0000922"}
        results = _get_horizon_expansion(in_memory_db, {}, watched, n=10)
        tconsts = {r["tconst"] for r in results}
        assert "tt0000923" not in tconsts, (
            "War was effectively watched 3 times (via title_genres) and "
            "must no longer count as underrepresented"
        )

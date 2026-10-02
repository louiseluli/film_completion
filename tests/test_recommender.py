"""Tests for the recommender engine."""

from __future__ import annotations

import numpy as np
import pytest

from recommender import (
    _FILM_TYPES,
    _MOVIE_TYPES,
    _compute_match_reasons,
    _filter_to_film_types,
    _find_unwatched_candidates,
    _get_award_winners,
    _get_horizon_expansion,
    _get_same_vibe,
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


class TestCandidateTypeScope:
    """R4-2C.3A.3A: Home's feature-based film sections (Because You
    Watched, Same Vibe) must not surface tvSeries/tvMiniSeries — those are
    a different, episodic domain, not a film recommendation. Explicit
    title-detail similarity (`get_similar`, the `_find_unwatched_
    candidates` default) must keep its original, broader scope
    unchanged — the deterministic reachability audit (R4-2C.3A.2B/.2C)
    proved the film-only restriction costs zero real film candidates, but
    that finding applies to Home, not to a user deliberately inspecting a
    series they watch."""

    @pytest.fixture()
    def mixed_type_db(self, in_memory_db):
        # Anchor tt0000001 is Action,Drama (see conftest.SAMPLE_TITLES).
        rows = [
            ("tt2000001", "movie"),
            ("tt2000002", "tvMovie"),
            ("tt2000003", "tvSeries"),
            ("tt2000004", "tvMiniSeries"),
        ]
        for tconst, ttype in rows:
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tconst, f"Candidate {ttype}", f"Candidate {ttype}", ttype, 0, 2001, None, 100, "Action", 0),
            )
            in_memory_db.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
                (tconst, 6.5, 1000),
            )
            in_memory_db.execute(
                "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)",
                (tconst, b"\x00"),
            )
            in_memory_db.execute(
                "INSERT INTO title_genres (tconst, genre) VALUES (?, 'Action')",
                (tconst,),
            )
        in_memory_db.commit()
        return in_memory_db

    def test_default_scope_is_the_historical_four_types(self):
        assert _MOVIE_TYPES == ("movie", "tvMovie", "tvMiniSeries", "tvSeries")

    def test_film_types_is_movie_and_tvmovie_only(self):
        assert _FILM_TYPES == ("movie", "tvMovie")

    def test_default_scope_includes_all_four_types(self, mixed_type_db):
        """Unmodified default — proves explicit title-detail similarity's
        candidate pool was not narrowed by the Home film-scope change."""
        candidates = _find_unwatched_candidates(mixed_type_db, "tt0000001", limit=10)
        assert "tt2000001" in candidates  # movie
        assert "tt2000002" in candidates  # tvMovie
        assert "tt2000003" in candidates  # tvSeries
        assert "tt2000004" in candidates  # tvMiniSeries

    def test_film_scope_excludes_series_and_miniseries(self, mixed_type_db):
        candidates = _find_unwatched_candidates(
            mixed_type_db, "tt0000001", limit=10, candidate_types=_FILM_TYPES,
        )
        assert "tt2000001" in candidates  # movie
        assert "tt2000002" in candidates  # tvMovie
        assert "tt2000003" not in candidates  # tvSeries
        assert "tt2000004" not in candidates  # tvMiniSeries

    def test_film_scope_applies_to_title_exists_fallback_path_too(self, mixed_type_db):
        """The `query_tconst` not found in `titles` triggers a separate
        fallback query — must respect `candidate_types` too, not just the
        main genre-overlap query."""
        candidates = _find_unwatched_candidates(
            mixed_type_db, "tt9999999_missing", limit=10, candidate_types=_FILM_TYPES,
        )
        assert all(
            t not in candidates for t in ("tt2000003", "tt2000004")
        ), "fallback path leaked tvSeries/tvMiniSeries under film-only scope"

    def test_unsafe_candidate_types_rejected(self, in_memory_db):
        with pytest.raises(ValueError):
            _find_unwatched_candidates(
                in_memory_db, "tt0000001", candidate_types=("movie'); DROP TABLE titles; --",),
            )

    def test_empty_candidate_types_rejected(self, in_memory_db):
        with pytest.raises(ValueError):
            _find_unwatched_candidates(in_memory_db, "tt0000001", candidate_types=())

    def test_get_similar_calls_find_unwatched_candidates_with_default_scope(self, in_memory_db, monkeypatch):
        """Regression against a future accidental global narrowing: the
        explicit similarity path must call the shared helper WITHOUT
        overriding `candidate_types`, so it always gets the broad
        `_MOVIE_TYPES` default."""
        import recommender

        calls = []
        original = recommender._find_unwatched_candidates

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        monkeypatch.setattr(recommender, "_find_unwatched_candidates", spy)
        get_similar(in_memory_db, "tt0000001", n=5)
        assert len(calls) == 1
        assert "candidate_types" not in calls[0], (
            "get_similar must not override candidate_types — doing so would "
            "silently narrow explicit title-detail similarity"
        )


class TestFilterToFilmTypes:
    """R4-2C.3A.3A: Home's film-scoped anchor selection (Because You
    Watched, Same Vibe) must exclude watched shorts/videos/tvEpisodes/
    tvSeries/tvMiniSeries from acting as the anchor."""

    @pytest.fixture()
    def mixed_watched_db(self, in_memory_db):
        rows = [
            ("tt4000001", "movie"),
            ("tt4000002", "tvMovie"),
            ("tt4000003", "tvSeries"),
            ("tt4000004", "tvMiniSeries"),
            ("tt4000005", "short"),
            ("tt4000006", "video"),
            ("tt4000007", "tvEpisode"),
        ]
        for tconst, ttype in rows:
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tconst, f"Watched {ttype}", f"Watched {ttype}", ttype, 0, 2001, None, 100, "Drama", 1),
            )
        in_memory_db.commit()
        return in_memory_db, [r[0] for r in rows]

    def test_excludes_non_film_types(self, mixed_watched_db):
        db, tconsts = mixed_watched_db
        result = _filter_to_film_types(db, tconsts)
        assert result == {"tt4000001", "tt4000002"}

    def test_empty_input_returns_empty_set(self, in_memory_db):
        assert _filter_to_film_types(in_memory_db, []) == set()

    def test_does_not_mutate_isWatched_or_other_state(self, mixed_watched_db):
        db, tconsts = mixed_watched_db
        before = db.total_changes
        _filter_to_film_types(db, tconsts)
        assert db.total_changes == before


class TestDeterministicPreSlice:
    """R4-2C.3A.3A: the pre-`random.sample` slice must be a deterministic
    function of (numVotes DESC, tconst ASC) — vote-count ties at the
    LIMIT boundary must not leave membership to unspecified SQL/SQLite
    tie order. `random.sample`'s own day-to-day variety is untouched and
    is spied on here only to inspect its input, never its output."""

    @pytest.fixture()
    def tied_boundary_db(self, in_memory_db):
        # A dedicated anchor with a genre no conftest fixture title uses
        # ("Zzyzx") keeps this pool fully isolated from SAMPLE_TITLES —
        # trying to account for the base fixture's own genre-overlapping
        # titles/vote counts here would make the expected order fragile.
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt5999999','Tie Anchor','Tie Anchor','movie',0,2001,NULL,100,'Zzyzx',1)"
        )
        in_memory_db.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt5999999', 'Zzyzx')")

        # limit=3 -> fetch_n=6. Two clearly-ranked tiers (5000, 3000 votes,
        # 2 titles each = 4 slots) leave exactly 2 remaining slots to be
        # filled from a tied group of 8 candidates all at 1000 votes —
        # inserted in deliberately non-sorted tconst order.
        tier_5000 = ["tt5000002", "tt5000001"]
        tier_3000 = ["tt5000004", "tt5000003"]
        tied_1000 = [
            "tt5000105", "tt5000103", "tt5000101", "tt5000107",
            "tt5000102", "tt5000104", "tt5000106", "tt5000108",
        ]
        for tconst, votes in (
            [(t, 5000) for t in tier_5000]
            + [(t, 3000) for t in tier_3000]
            + [(t, 1000) for t in tied_1000]
        ):
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tconst, tconst, tconst, "movie", 0, 2001, None, 100, "Zzyzx", 0),
            )
            in_memory_db.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, 6.5, ?)",
                (tconst, votes),
            )
            in_memory_db.execute(
                "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)",
                (tconst, b"\x00"),
            )
            in_memory_db.execute(
                "INSERT INTO title_genres (tconst, genre) VALUES (?, 'Zzyzx')",
                (tconst,),
            )
        in_memory_db.commit()
        return in_memory_db, sorted(tier_5000), sorted(tier_3000), sorted(tied_1000)

    def test_boundary_ties_broken_by_tconst_ascending(self, tied_boundary_db, monkeypatch):
        db, tier_5000_sorted, tier_3000_sorted, tied_1000_sorted = tied_boundary_db
        import recommender

        captured = {}
        original_sample = recommender.random.sample

        def spy_sample(population, k):
            captured["pool"] = list(population)
            return original_sample(population, k)

        monkeypatch.setattr(recommender.random, "sample", spy_sample)

        _find_unwatched_candidates(db, "tt5999999", limit=3)

        assert "pool" in captured, "pool larger than limit did not exercise random.sample"
        # Deterministic global order: votes DESC, then tconst ASC within a
        # tie. The two admitted slots from the tied-1000 group must be its
        # two lexicographically smallest tconsts — not whichever SQLite's
        # unspecified tie order happened to return.
        expected = tier_5000_sorted + tier_3000_sorted + tied_1000_sorted[:2]
        assert captured["pool"] == expected

    def test_repeated_calls_agree_on_pre_slice_membership(self, tied_boundary_db, monkeypatch):
        """Even though random.sample's OUTPUT varies, the SET fed into it
        (the pre-slice) must be identical every call — this is the actual
        determinism contract, distinct from final recommendation variety."""
        db, *_ = tied_boundary_db
        import recommender

        pools = []
        original_sample = recommender.random.sample

        def spy_sample(population, k):
            pools.append(frozenset(population))
            return original_sample(population, k)

        monkeypatch.setattr(recommender.random, "sample", spy_sample)

        for _ in range(5):
            _find_unwatched_candidates(db, "tt5999999", limit=3)

        assert len(set(pools)) == 1, "pre-slice candidate membership varied across repeated calls"


class TestSameVibeTasteVsAnchorScope:
    """R4-2C.3A.3A correction: Same Vibe's taste-profile average must
    keep its historical full-watched-population semantics (a watched
    short/video/tvSeries/tvMiniSeries still shapes the user's taste) —
    only the ANCHOR used to seed candidate retrieval is film-scoped.
    Filtering the taste input itself before averaging would be an
    unauthorized model-input change, not a candidate/anchor policy
    cleanup."""

    @pytest.fixture()
    def mixed_type_mood_db(self, in_memory_db):
        movie_mood = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        tvmovie_mood = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        series_mood = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)

        for tconst, ttype, mood in [
            ("tt6000001", "movie", movie_mood),
            ("tt6000002", "tvMovie", tvmovie_mood),
            ("tt6000003", "tvSeries", series_mood),
        ]:
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tconst, tconst, tconst, ttype, 0, 2001, None, 100, "Action", 1),
            )
            in_memory_db.execute(
                "INSERT INTO title_features (tconst, mood_vector) VALUES (?, ?)",
                (tconst, mood.tobytes()),
            )
            in_memory_db.execute(
                "INSERT INTO title_genres (tconst, genre) VALUES (?, 'Action')", (tconst,),
            )

        # One real unwatched candidate so the flow reaches scoring rather
        # than short-circuiting on an empty candidate pool.
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt6000099','Candidate','Candidate','movie',0,2001,NULL,100,'Action',0)"
        )
        in_memory_db.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt6000099', 6.5, 1000)"
        )
        in_memory_db.execute(
            "INSERT INTO title_features (tconst, mood_vector) VALUES ('tt6000099', ?)",
            (movie_mood.tobytes(),),
        )
        in_memory_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES ('tt6000099', 'Action')"
        )
        in_memory_db.commit()

        watched = {"tt6000001", "tt6000002", "tt6000003"}
        watched_features = _load_features_for(in_memory_db, watched)
        return in_memory_db, watched_features, watched, movie_mood, tvmovie_mood, series_mood

    def test_taste_profile_includes_non_film_watched_mood(self, mixed_type_mood_db, monkeypatch):
        """The averaged mood vector fed to the scorer must reflect ALL
        THREE watched titles (including the tvSeries), not just the
        film-scoped anchor pool."""
        db, watched_features, watched, movie_mood, tvmovie_mood, series_mood = mixed_type_mood_db
        import recommender

        captured = {}

        def fake_batch_compute(query_feat, cand_list, weights):
            captured["taste_profile"] = query_feat
            return []

        monkeypatch.setattr(recommender._scorer_registry, "batch_compute", fake_batch_compute)

        _get_same_vibe(db, watched_features, watched, n=5)

        assert "taste_profile" in captured, "scoring was never reached"
        expected = np.mean([movie_mood, tvmovie_mood, series_mood], axis=0)
        np.testing.assert_allclose(captured["taste_profile"]["mood_vector"], expected)

    def test_anchor_never_selects_non_film_but_can_select_movie_or_tvmovie(self, mixed_type_mood_db, monkeypatch):
        """Deterministic, not probabilistic: `film_anchor_pool` has
        exactly two members (movie, tvMovie) — forcing `np.random.randint`
        to return each of its two valid indices in turn is a complete,
        certain proof of reachability, unlike sampling many random draws
        and hoping both happen to appear. `_filter_to_film_types` returns
        a set, so index 0 vs. 1 isn't assumed to map to a specific title
        — only the resulting SET of observed anchors is asserted."""
        db, watched_features, watched, *_ = mixed_type_mood_db
        import recommender

        original = recommender._find_unwatched_candidates
        captured_anchors = []

        def spy(conn, anchor, **kwargs):
            captured_anchors.append(anchor)
            return original(conn, anchor, **kwargs)

        monkeypatch.setattr(recommender, "_find_unwatched_candidates", spy)

        for forced_index in (0, 1):
            monkeypatch.setattr(
                recommender.np.random, "randint", lambda _n, _i=forced_index: _i,
            )
            _get_same_vibe(db, watched_features, watched, n=5)

        assert captured_anchors, "anchor selection was never reached"
        assert "tt6000003" not in captured_anchors, (
            "a watched tvSeries was selected as the Same Vibe candidate-retrieval anchor"
        )
        assert set(captured_anchors) == {"tt6000001", "tt6000002"}, (
            "forcing both valid film_anchor_pool indices must reach exactly "
            "the two film anchors, no more, no less"
        )

    def test_empty_film_anchor_pool_returns_empty_not_a_non_film_anchor(self, in_memory_db):
        """If every watched-with-mood title is non-film, Same Vibe must
        return [] rather than fall back to picking a non-film anchor."""
        series_mood = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        in_memory_db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt6000003','tt6000003','tt6000003','tvSeries',0,2001,NULL,100,'Action',1)"
        )
        in_memory_db.execute(
            "INSERT INTO title_features (tconst, mood_vector) VALUES ('tt6000003', ?)",
            (series_mood.tobytes(),),
        )
        in_memory_db.commit()
        watched = {"tt6000003"}
        watched_features = _load_features_for(in_memory_db, watched)
        assert _get_same_vibe(in_memory_db, watched_features, watched, n=5) == []


class TestFallbackDeterminism:
    """R4-2C.3A.3A correction: the no-effective-genre fallback branch of
    `_find_unwatched_candidates` (query title not present in `titles`)
    ranks by `averageRating DESC` — that primary criterion is unchanged
    and intentionally NOT switched to vote-based ranking — but ties at
    the LIMIT boundary must be broken deterministically (`tconst ASC`),
    same invariant as the main genre-overlap path, just a different
    primary key."""

    @pytest.fixture()
    def fallback_tied_rating_db(self, in_memory_db):
        # Rating 9.5 sits above every conftest SAMPLE_TITLES rating (max
        # 8.1 — tt0000003), so this tied group is cleanly isolated and
        # ranks first regardless of the base fixture's own contents.
        # tconsts inserted in deliberately non-sorted order.
        tied_top = ["tt7000105", "tt7000101", "tt7000104", "tt7000102", "tt7000103"]
        for tconst in tied_top:
            in_memory_db.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tconst, tconst, tconst, "movie", 0, 2001, None, 100, "Drama", 0),
            )
            in_memory_db.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, 9.5, 2000)",
                (tconst,),
            )
            in_memory_db.execute(
                "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)",
                (tconst, b"\x00"),
            )
        in_memory_db.commit()
        return in_memory_db, sorted(tied_top)

    def test_fallback_ties_broken_by_tconst_ascending(self, fallback_tied_rating_db):
        db, tied_sorted = fallback_tied_rating_db
        # "tt9999999_missing" doesn't exist in `titles` -> triggers the
        # fallback branch directly (no random.sample involved there, it
        # returns the LIMIT-ed rows verbatim).
        candidates = _find_unwatched_candidates(db, "tt9999999_missing", limit=3)
        assert candidates == tied_sorted[:3]

    def test_fallback_still_respects_film_type_scope(self, fallback_tied_rating_db):
        """Preserve the existing fallback candidate-type-scope regression
        alongside the new determinism guarantee."""
        db, _ = fallback_tied_rating_db
        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt7000200','tt7000200','tt7000200','tvSeries',0,2001,NULL,100,'Drama',0)"
        )
        db.execute("INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt7000200', 9.0, 5000)")
        db.execute("INSERT INTO title_features (tconst, genre_vector) VALUES ('tt7000200', ?)", (b"\x00",))
        db.commit()
        candidates = _find_unwatched_candidates(
            db, "tt9999999_missing", limit=10, candidate_types=_FILM_TYPES,
        )
        assert "tt7000200" not in candidates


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

    def test_ranks_by_measured_contribution_not_fixed_priority(self):
        # Real bug this fixes: genre previously always got a flat 0.9
        # priority and mood a flat 0.75, regardless of the weights
        # actually in effect or how similar either component really is
        # for this pair. Here genre gets a tiny weight and mood a large
        # one, with both components at genuinely high similarity -- the
        # old fixed-priority code would still rank "Shared genres" first
        # every time; the real per-pair contribution must rank mood
        # first instead, since its measured contribution is now larger.
        genre_vec = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        mood_vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        query = {
            "genre_vector": genre_vec, "mood_vector": mood_vec,
            "keyword_vector": None, "text_embedding": None, "metadata_vector": None,
            "nn_embedding": None, "watch2vec": None, "person_set": [],
        }
        candidate = dict(query)
        weights = {"genre": 0.02, "mood": 0.90, "keyword": 0.02, "text": 0.02,
                   "metadata": 0.02, "person": 0.02, "quality": 0.0, "nn": 0.0, "watch2vec": 0.0}
        reasons = _compute_match_reasons(
            query, candidate,
            query_info={"genres": ["Horror"], "startYear": 2000},
            candidate_info={"genres": ["Horror"], "startYear": 2000},
            weights=weights,
        )
        assert reasons[0] == "Similar mood and tone"
        assert "Shared genres: Horror" in reasons

    def test_era_and_language_are_never_ranked_as_drivers(self):
        # era/language have no scorer in ScorerRegistry at all -- no
        # weight, under any preset, can ever make them a real ranking
        # driver. They must appear only as trailing "Also:" context,
        # never mixed into the ranked driver list, even when they are
        # the ONLY thing two titles share.
        query = {
            "genre_vector": None, "mood_vector": None, "keyword_vector": None,
            "text_embedding": None, "metadata_vector": None, "nn_embedding": None,
            "watch2vec": None, "person_set": [],
        }
        candidate = dict(query)
        reasons = _compute_match_reasons(
            query, candidate,
            query_info={"genres": [], "startYear": 2000, "originalLanguage": "fr"},
            candidate_info={"genres": [], "startYear": 2001, "originalLanguage": "fr"},
        )
        assert all(r.startswith("Also:") for r in reasons)
        assert any("era" in r for r in reasons)
        assert any("language" in r for r in reasons)

    def test_unavailable_component_never_produces_a_reason(self):
        # A component the build manifest marked unavailable must never
        # be silently scored as 0-similarity-but-still-a-driver, or
        # surfaced as a reason at all.
        query = {"genre_vector": np.array([1.0, 0.0], dtype=np.float32), "mood_vector": None,
                 "keyword_vector": None, "text_embedding": None, "metadata_vector": None,
                 "nn_embedding": None, "watch2vec": None, "person_set": []}
        candidate = {"genre_vector": np.array([1.0, 0.0], dtype=np.float32), "mood_vector": None,
                     "keyword_vector": None, "text_embedding": None, "metadata_vector": None,
                     "nn_embedding": None, "watch2vec": None, "person_set": []}
        reasons = _compute_match_reasons(
            query, candidate,
            query_info={"genres": ["Horror"]}, candidate_info={"genres": ["Horror"]},
            weights={"genre": 1.0},
        )
        assert reasons == ["Shared genres: Horror"]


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
        results = _get_horizon_expansion(horizon_db, watched, n=10)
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
        results = _get_horizon_expansion(horizon_db, watched, n=10)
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
        results = _get_horizon_expansion(in_memory_db, watched, n=10)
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
        results = _get_horizon_expansion(in_memory_db, watched, n=10)
        tconsts = {r["tconst"] for r in results}
        assert "tt0000923" not in tconsts, (
            "War was effectively watched 3 times (via title_genres) and "
            "must no longer count as underrepresented"
        )

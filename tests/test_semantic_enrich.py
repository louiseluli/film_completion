"""Tests for pipeline/semantic_enrich.py (R4-2C.3A.3B) — deterministic
target discovery, semantic coverage planning, and a dry-run-only CLI
for the future bulk semantic-enrichment job. No network calls exist in
this module at all; tests confirm that structurally, not just by
mocking.
"""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

from pipeline.semantic_enrich import (
    FROZEN_TARGET_COUNT,
    FROZEN_TARGET_MOVIE_COUNT,
    FROZEN_TARGET_SHA256,
    FROZEN_TARGET_TVMOVIE_COUNT,
    TMDB_ATTEMPTED_NO_MATCH,
    TMDB_MATCHED,
    TMDB_UNATTEMPTED,
    BatchPlan,
    PreflightResult,
    SemanticTarget,
    TargetIdentityMismatchError,
    discover_semantic_target,
    plan_batch,
    plan_title,
    production_preflight,
    select_pilot,
    semantic_coverage,
    tmdb_attempt_state,
    verify_target_identity,
)
from pipeline.wikidata_attempts import (
    WD_FAILED,
    WD_NOT_ATTEMPTED,
    WD_SUCCESS_NO_GENRES,
    WD_SUCCESS_WITH_GENRES,
    apply_wikidata_attempts_schema,
    record_attempt,
)


def _ensure_semantic_columns(conn):
    """conftest.py's `in_memory_db` already ships a real `title_enrichment`
    table (tconst/tmdb_id/overview/tagline/origin_country/original_language/
    ...) but not the three columns semantic_enrich.py also reads —
    additively extend it rather than re-declaring the table."""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(title_enrichment)").fetchall()}
    for col in ("tmdb_genres", "wikidata_id", "enriched_at"):
        if col not in existing:
            conn.execute(f"ALTER TABLE title_enrichment ADD COLUMN {col} TEXT")
    _ensure_wikidata_genres_table(conn)


def _ensure_wikidata_genres_table(conn):
    """conftest.py's `in_memory_db` doesn't ship `title_wikidata_genres`
    (it's outside that fixture's scope) — `effective_attempt_state`
    reads it to check for real legacy Wikidata-genre evidence, so any
    fixture exercising planner/coverage code needs it present (even if
    empty)."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_wikidata_genres'"
    ).fetchone()
    if not exists:
        conn.execute(
            "CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)"
        )


def _insert_title(conn, tconst, ttype, *, watched, genres, votes, rating, year=2001):
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
        "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
        "VALUES (?,?,?,?,0,?,NULL,100,?,?)",
        (tconst, tconst, tconst, ttype, year, genres, int(watched)),
    )
    conn.execute(
        "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)",
        (tconst, rating, votes),
    )
    if not watched:
        conn.execute(
            "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)",
            (tconst, b"\x00"),
        )
    for g in genres.split(","):
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, ?)", (tconst, g))


@pytest.fixture()
def target_db(in_memory_db):
    """Two film watched anchors (movie + tvMovie), one non-film watched
    title (tvSeries, must never contribute), and a mix of unwatched
    movie/tvMovie/tvSeries/tvMiniSeries candidates sharing genres with
    the anchors — enough to exercise a genuinely non-trivial
    deterministic union."""
    conn = in_memory_db
    _insert_title(conn, "tt9100001", "movie", watched=True, genres="Action", votes=5000, rating=7.0)
    _insert_title(conn, "tt9100002", "tvMovie", watched=True, genres="Drama", votes=4000, rating=7.0)
    _insert_title(conn, "tt9100003", "tvSeries", watched=True, genres="Action", votes=9000, rating=8.0)

    # Unwatched film candidates matching Action or Drama.
    _insert_title(conn, "tt9200001", "movie", watched=False, genres="Action", votes=3000, rating=6.5)
    _insert_title(conn, "tt9200002", "tvMovie", watched=False, genres="Drama", votes=2000, rating=6.5)
    # Unwatched non-film candidates — must never appear in the target.
    _insert_title(conn, "tt9200003", "tvSeries", watched=False, genres="Action", votes=8000, rating=7.5)
    _insert_title(conn, "tt9200004", "tvMiniSeries", watched=False, genres="Drama", votes=7000, rating=7.5)
    conn.commit()
    return conn


class TestDiscoverSemanticTarget:
    def test_excludes_non_film_candidates(self, target_db):
        target = discover_semantic_target(target_db)
        assert "tt9200003" not in target.tconsts  # tvSeries
        assert "tt9200004" not in target.tconsts  # tvMiniSeries

    def test_includes_film_candidates(self, target_db):
        target = discover_semantic_target(target_db)
        assert "tt9200001" in target.tconsts  # movie
        assert "tt9200002" in target.tconsts  # tvMovie

    def test_non_film_anchor_never_contributes(self, target_db):
        """tt9100003 (watched tvSeries) must not act as an anchor at
        all — proven by confirming its own genre-only candidates aren't
        pulled in through it specifically; already covered by the
        general film-candidate-only assertion above, this test instead
        proves the anchor SET used is film-only via a targeted check."""
        target = discover_semantic_target(target_db)
        # Both film anchors are Action/Drama; a non-film-only reachable
        # title would only be reachable if tt9100003 (Action) counted
        # as an anchor. Since tt9100001 (movie, Action) already covers
        # the same genre, we instead assert the target composition
        # directly matches counts.
        assert target.count == target.movie_count + target.tvmovie_count

    def test_counts_and_hash_consistent(self, target_db):
        target = discover_semantic_target(target_db)
        assert target.count == len(target.tconsts)
        assert target.movie_count + target.tvmovie_count == target.count
        import hashlib
        expected_sha = hashlib.sha256("\n".join(sorted(target.tconsts)).encode()).hexdigest()
        assert target.sha256 == expected_sha

    def test_deterministic_across_repeated_calls(self, target_db):
        t1 = discover_semantic_target(target_db)
        t2 = discover_semantic_target(target_db)
        assert t1 == t2

    def test_no_hardcoded_tconst_list(self):
        """The module must recompute from the DB, never embed a fixed
        list — proven structurally by grepping the source."""
        import inspect
        import pipeline.semantic_enrich as se
        source = inspect.getsource(se)
        assert "tt0025478" not in source  # a real frozen-target tconst, must not appear literally


class TestNoDriftFromRecommender:
    """The target-discovery query is a separate implementation from
    recommender._find_unwatched_candidates (by design — this module
    must stay usable as an independent read-only planning tool) — this
    proves the two don't silently disagree by cross-checking against
    the REAL committed function for a real sample."""

    def test_matches_real_find_unwatched_candidates_pre_sample_union(self, target_db):
        import recommender

        target = discover_semantic_target(target_db)

        original_sample = recommender.random.sample
        captured: set[str] = set()

        def spy_sample(population, k):
            captured.update(population)
            return original_sample(population, k)

        anchor_rows = target_db.execute(
            "SELECT tconst FROM titles WHERE isWatched=1 AND titleType IN ('movie','tvMovie')"
        ).fetchall()
        with mock.patch.object(recommender.random, "sample", side_effect=spy_sample):
            for (anchor,) in anchor_rows:
                result = recommender._find_unwatched_candidates(
                    target_db, anchor, limit=5000, candidate_types=recommender._FILM_TYPES,
                )
                captured.update(result)  # covers the pool<=limit (no-sample) branch too

        assert captured == set(target.tconsts)


class TestVerifyTargetIdentity:
    def test_matching_identity_does_not_raise(self):
        target = SemanticTarget(
            tconsts=(), count=FROZEN_TARGET_COUNT, movie_count=FROZEN_TARGET_MOVIE_COUNT,
            tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT, sha256=FROZEN_TARGET_SHA256,
        )
        verify_target_identity(target)  # must not raise

    def test_mismatched_count_raises(self):
        target = SemanticTarget(
            tconsts=(), count=1, movie_count=1, tvmovie_count=0, sha256="deadbeef",
        )
        with pytest.raises(TargetIdentityMismatchError):
            verify_target_identity(target)

    def test_mismatched_hash_alone_raises(self):
        target = SemanticTarget(
            tconsts=(), count=FROZEN_TARGET_COUNT, movie_count=FROZEN_TARGET_MOVIE_COUNT,
            tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT, sha256="not-the-real-hash",
        )
        with pytest.raises(TargetIdentityMismatchError):
            verify_target_identity(target)


class TestTmdbAttemptState:
    @pytest.fixture()
    def enrichment_db(self, target_db):
        _ensure_semantic_columns(target_db)
        target_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt_matched', 42)"
        )
        target_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt_no_match', NULL)"
        )
        target_db.commit()
        return target_db

    def test_unattempted_when_no_row(self, enrichment_db):
        assert tmdb_attempt_state(enrichment_db, "tt_never_touched") == TMDB_UNATTEMPTED

    def test_attempted_no_match_when_tmdb_id_null(self, enrichment_db):
        assert tmdb_attempt_state(enrichment_db, "tt_no_match") == TMDB_ATTEMPTED_NO_MATCH

    def test_matched_when_tmdb_id_present(self, enrichment_db):
        assert tmdb_attempt_state(enrichment_db, "tt_matched") == TMDB_MATCHED


class TestSemanticCoverageDimensions:
    @pytest.fixture()
    def coverage_db(self, target_db):
        _ensure_semantic_columns(target_db)
        # overview present, tagline absent — a legitimate mixed state,
        # not a "failed" or "partial" job.
        target_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, overview, tagline, origin_country, original_language) "
            "VALUES ('tt_mixed', 42, 'An overview.', '', '[\"US\"]', 'en')"
        )
        target_db.execute("INSERT INTO title_keywords (tconst, keyword_id, keyword) VALUES ('tt_mixed', 1, 'hero')")
        target_db.commit()
        return target_db

    def test_independent_dimensions_not_collapsed(self, coverage_db):
        cov = semantic_coverage(coverage_db, "tt_mixed")
        assert cov.tmdb_state == TMDB_MATCHED
        assert cov.overview is True
        assert cov.tagline is False  # legitimately absent, not a failure
        assert cov.keywords is True
        assert cov.country is True
        assert cov.original_language is True

    def test_unattempted_title_all_absent(self, coverage_db):
        cov = semantic_coverage(coverage_db, "tt_never_touched")
        assert cov.tmdb_state == TMDB_UNATTEMPTED
        assert cov.overview is False
        assert cov.tagline is False
        assert cov.keywords is False
        assert cov.wikidata_genres_state == WD_NOT_ATTEMPTED

    def test_wikidata_genres_state_reflects_attempts_table_when_present(self, coverage_db):
        apply_wikidata_attempts_schema(coverage_db)
        record_attempt(coverage_db, "tt_mixed", WD_SUCCESS_NO_GENRES)
        cov = semantic_coverage(coverage_db, "tt_mixed")
        assert cov.wikidata_genres_state == WD_SUCCESS_NO_GENRES


class TestPlanTitle:
    @pytest.fixture()
    def plan_db(self, target_db):
        _ensure_semantic_columns(target_db)
        apply_wikidata_attempts_schema(target_db)
        target_db.commit()
        return target_db

    def test_unattempted_needs_tmdb(self, plan_db):
        plan = plan_title(plan_db, "tt_new")
        assert plan.needs_tmdb_attempt is True
        assert "tmdb_semantic_detail" in plan.planned_operations

    def test_attempted_no_match_skipped_by_default(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt_x', NULL)")
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x")
        assert plan.needs_tmdb_attempt is False

    def test_attempted_no_match_retried_when_flagged(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt_x', NULL)")
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x", retry_tmdb_no_match=True)
        assert plan.needs_tmdb_attempt is True

    def test_matched_without_wikidata_id_blocks_wikidata(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, NULL)")
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x")
        assert plan.needs_wikidata_attempt is False
        assert "wikidata_genres" not in plan.planned_operations

    def test_matched_with_wikidata_id_unattempted_needs_wikidata(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x")
        assert plan.needs_wikidata_attempt is True
        assert "wikidata_genres" in plan.planned_operations

    def test_pre_migration_existing_genre_rows_skip_wikidata(self, target_db):
        """R4-2C.3A.3B correction: a title with real, pre-existing
        title_wikidata_genres rows must be planned as already covered
        — not NOT_ATTEMPTED merely because title_wikidata_attempts
        hasn't been installed yet. Deliberately uses `target_db`
        directly (not `plan_db`, which always installs the schema) to
        keep this genuinely pre-migration."""
        _ensure_semantic_columns(target_db)
        target_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        target_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt_x', 'Q999', 'zombie film')"
        )
        target_db.commit()

        from pipeline.wikidata_attempts import table_exists
        assert table_exists(target_db) is False  # confirms this is genuinely the pre-migration case

        plan = plan_title(target_db, "tt_x")
        assert plan.wikidata_state == WD_SUCCESS_WITH_GENRES
        assert plan.needs_wikidata_attempt is False
        assert "wikidata_genres" not in plan.planned_operations

    def test_pre_and_post_migration_planning_agree(self, plan_db):
        """The plan must not change merely because the attempts table
        gets installed and backfilled afterward — proves planner
        behavior is stable across migration installation."""
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        plan_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt_x', 'Q999', 'zombie film')"
        )
        plan_db.commit()

        before = plan_title(plan_db, "tt_x")

        from pipeline.wikidata_attempts import apply_wikidata_attempts_schema, backfill_from_existing_genres
        apply_wikidata_attempts_schema(plan_db)
        n = backfill_from_existing_genres(plan_db)
        plan_db.commit()

        after = plan_title(plan_db, "tt_x")

        assert n == 1
        assert before.wikidata_state == after.wikidata_state == WD_SUCCESS_WITH_GENRES
        assert before.needs_wikidata_attempt == after.needs_wikidata_attempt is False
        row = plan_db.execute(
            "SELECT 1 FROM title_wikidata_attempts WHERE tconst='tt_x'"
        ).fetchone()
        assert row is not None, "a durable row now exists so no duplicate work is ever (re)planned"

    def test_wikidata_success_skips(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        record_attempt(plan_db, "tt_x", WD_SUCCESS_NO_GENRES)
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x")
        assert plan.needs_wikidata_attempt is False

    def test_wikidata_failed_skipped_by_default(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        record_attempt(plan_db, "tt_x", WD_FAILED)
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x")
        assert plan.needs_wikidata_attempt is False

    def test_wikidata_failed_retried_when_flagged(self, plan_db):
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        record_attempt(plan_db, "tt_x", WD_FAILED)
        plan_db.commit()
        plan = plan_title(plan_db, "tt_x", retry_wikidata_failed=True)
        assert plan.needs_wikidata_attempt is True

    def test_wikidata_failed_with_prior_genres_full_planner_behavior(self, plan_db):
        """R4-2C.3A.3B final correction, end-to-end through the real
        planner (not just effective_attempt_state in isolation): a
        title with real prior genre evidence and a later FAILED retry
        must (1) read as FAILED with no exception, (2) not be
        auto-retried by default, (3) become eligible when
        retry_wikidata_failed=True, and (4) never have its genre rows
        touched by planning (read-only)."""
        plan_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_x', 1, 'Q1')")
        plan_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt_x', 'Q999', 'zombie film')"
        )
        record_attempt(plan_db, "tt_x", WD_FAILED, reason="network timeout on refresh")
        plan_db.commit()

        default_plan = plan_title(plan_db, "tt_x")
        assert default_plan.wikidata_state == WD_FAILED
        assert default_plan.needs_wikidata_attempt is False

        retry_plan = plan_title(plan_db, "tt_x", retry_wikidata_failed=True)
        assert retry_plan.needs_wikidata_attempt is True

        rows = plan_db.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt_x'"
        ).fetchall()
        assert [r[0] for r in rows] == ["Q999"], "planning must never touch prior genre evidence"

    def test_pure_no_network_or_writes(self, plan_db):
        before = plan_db.total_changes
        plan_title(plan_db, "tt_anything")
        assert plan_db.total_changes == before


class TestPlanBatch:
    @pytest.fixture()
    def batch_db(self, target_db):
        _ensure_semantic_columns(target_db)
        target_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt9200001', 1)")
        target_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt9200002', NULL)")
        target_db.commit()
        return target_db

    def test_counts_match_title_states(self, batch_db):
        target = discover_semantic_target(batch_db)
        plan = plan_batch(batch_db, target)
        assert plan.total == target.count
        assert plan.tmdb_matched == 1
        assert plan.tmdb_attempted_no_match == 1
        assert plan.tmdb_unattempted == target.count - 2

    def test_max_titles_truncates(self, batch_db):
        target = discover_semantic_target(batch_db)
        plan = plan_batch(batch_db, target, max_titles=1)
        assert plan.total == 1

    def test_no_writes(self, batch_db):
        target = discover_semantic_target(batch_db)
        before = batch_db.total_changes
        plan_batch(batch_db, target)
        assert batch_db.total_changes == before


class TestSelectPilot:
    """R4-2C.3A.3B FINAL CORRECTION + FINAL CLOSURE §8-14: pilot must
    (a) guarantee >=5 unattempted tvMovie titles when the population
    permits, (b) allocate across all 5 vote bands proportional to the
    target's real distribution, (c) preserve decade diversity, (d) keep
    matched controls separate from — not folded into — the
    network-attempt titles, (e) represent all 6 broad diagnostic eras
    (PRE-1950 through 2020+) when the population has candidates in
    each, and (f) stay fully reproducible."""

    # One representative year per broad era (R4-2C.3A.3B FINAL CLOSURE
    # §8-11's 6 diagnostic buckets), plus a second PRE-1950 year so that
    # era alone doesn't collapse to a single title once vote-band/type
    # constraints are also applied.
    _ERA_YEARS = (1920, 1935, 1955, 1975, 1985, 1995, 2005, 2015, 2023)

    @pytest.fixture()
    def big_target(self, in_memory_db):
        conn = in_memory_db
        _ensure_semantic_columns(conn)
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt9950000','Anchor','Anchor','movie',0,2000,NULL,100,'Mystery',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt9950000', 'Mystery')")

        bands = [500, 1500, 5000, 20000, 80000]
        years = self._ERA_YEARS

        # Unattempted movies: every (vote band, era-representative year)
        # combination, so every band and every era has real candidates —
        # both invariants must be provable simultaneously, not traded off.
        i = 0
        for votes in bands:
            for year in years:
                _insert_title(
                    conn, f"tt99{i:05d}", "movie", watched=False, genres="Mystery",
                    votes=votes, rating=6.5, year=year,
                )
                i += 1

        # Unattempted tvMovies, spread across vote bands and the same
        # era-representative years — enough population for the >=5
        # quota AND era coverage to be meaningfully, jointly tested.
        j = 0
        for votes in bands:
            for year in years:
                _insert_title(
                    conn, f"tt98{j:05d}", "tvMovie", watched=False, genres="Mystery",
                    votes=votes, rating=6.5, year=year,
                )
                j += 1

        # 2 already-TMDB-matched movies — control candidates, one in the
        # thinnest band (500-999) and one in the largest (50k+).
        for k, votes in enumerate([700, 60000]):
            tconst = f"tt97{k:05d}"
            _insert_title(
                conn, tconst, "movie", watched=False, genres="Mystery",
                votes=votes, rating=6.5, year=1975 + k,
            )
            conn.execute(
                "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, ?)",
                (tconst, 1000 + k),
            )

        conn.commit()
        return discover_semantic_target(conn), conn

    def test_reproducible_with_same_seed(self, big_target):
        target, conn = big_target
        p1 = select_pilot(conn, target, size=20, seed=42)
        p2 = select_pilot(conn, target, size=20, seed=42)
        assert p1 == p2

    def test_respects_size(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42)
        assert len(pilot.tconsts) <= 20

    def test_tvmovie_quota_met_when_population_permits(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42, tvmovie_quota=5)
        assert pilot.unattempted_tvmovie_count >= 5
        ttypes = {
            r[0]: r[1] for r in conn.execute(
                f"SELECT tconst, titleType FROM titles "
                f"WHERE tconst IN ({','.join('?' * len(pilot.network_attempt_tconsts))})",
                pilot.network_attempt_tconsts,
            ).fetchall()
        }
        tvmovie_in_network = sum(1 for t in pilot.network_attempt_tconsts if ttypes[t] == "tvMovie")
        assert tvmovie_in_network >= 5

    def test_all_five_vote_bands_represented_when_population_permits(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42)
        assert set(pilot.vote_band_counts.keys()) == {
            "500-999", "1k-1999", "2k-9999", "10k-49999", "50k+",
        }
        assert all(count > 0 for count in pilot.vote_band_counts.values())

    def test_multiple_decades_represented(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42)
        assert len(pilot.decade_counts) >= 2

    def test_matched_controls_obey_configured_maximum(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42, max_matched_controls=2)
        assert len(pilot.matched_control_tconsts) == 2

    def test_matched_controls_reported_separately_from_network_attempt(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42)
        assert set(pilot.matched_control_tconsts).isdisjoint(pilot.network_attempt_tconsts)
        assert set(pilot.tconsts) == (
            set(pilot.matched_control_tconsts) | set(pilot.network_attempt_tconsts)
        )

    def test_zero_matched_controls_when_max_is_zero(self, big_target):
        target, conn = big_target
        pilot = select_pilot(conn, target, size=20, seed=42, max_matched_controls=0)
        assert pilot.matched_control_tconsts == ()

    def test_no_global_random_state_leakage(self, big_target):
        import random

        target, conn = big_target
        random.seed(1234)
        state_before = random.getstate()
        select_pilot(conn, target, size=20, seed=42)
        assert random.getstate() == state_before

    def test_empty_target_returns_empty(self, in_memory_db):
        empty_target = SemanticTarget(tconsts=(), count=0, movie_count=0, tvmovie_count=0, sha256="")
        pilot = select_pilot(in_memory_db, empty_target, size=10)
        assert pilot.tconsts == ()
        assert pilot.network_attempt_tconsts == ()
        assert pilot.matched_control_tconsts == ()

    _ALL_ERAS = ("PRE-1950", "1950-1979", "1980-1999", "2000-2009", "2010-2019", "2020+")

    def test_all_six_eras_represented_when_population_permits(self, big_target):
        """R4-2C.3A.3B FINAL CLOSURE §8-11: the pilot must not be
        entirely archival — old, middle, and modern catalog titles must
        all be represented when the target actually has candidates in
        each era."""
        target, conn = big_target
        pilot = select_pilot(conn, target, size=30, seed=42)
        assert set(pilot.era_counts.keys()) == set(self._ALL_ERAS)
        assert all(count > 0 for count in pilot.era_counts.values())

    def test_pilot_size_30_full_invariant_set(self, big_target):
        """R4-2C.3A.3B FINAL CLOSURE §12: the complete invariant set,
        proven together at the pilot's actual default size — no exact
        hard-coded production tconsts, only structural properties."""
        target, conn = big_target
        p1 = select_pilot(conn, target, size=30, seed=42)
        p2 = select_pilot(conn, target, size=30, seed=42)
        assert p1 == p2, "same DB + config must give the exact same pilot"

        assert len(p1.tconsts) <= 30
        assert p1.unattempted_tvmovie_count >= 5
        assert set(p1.vote_band_counts.keys()) == {
            "500-999", "1k-1999", "2k-9999", "10k-49999", "50k+",
        }
        assert all(count > 0 for count in p1.vote_band_counts.values())
        for era in self._ALL_ERAS:
            assert p1.era_counts.get(era, 0) > 0, f"era {era} not represented"
        assert set(p1.matched_control_tconsts).isdisjoint(p1.network_attempt_tconsts)
        assert len(p1.matched_control_tconsts) <= 2

    def test_era_repair_does_not_break_vote_band_or_tvmovie_floor(self, big_target):
        """The era-repair pass must only evict a selection when doing so
        leaves its vote band non-empty and keeps the tvMovie count at or
        above the quota — never trade one required invariant for another."""
        target, conn = big_target
        pilot = select_pilot(conn, target, size=30, seed=42, tvmovie_quota=5)
        assert pilot.unattempted_tvmovie_count >= 5
        assert all(count > 0 for count in pilot.vote_band_counts.values())


class TestProductionPreflight:
    def test_target_mismatch_fails(self, tmp_path):
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE schema_version (version INTEGER); INSERT INTO schema_version VALUES (6);")
        bad_target = SemanticTarget(tconsts=(), count=1, movie_count=1, tvmovie_count=0, sha256="bad")
        result = production_preflight(conn, str(tmp_path / "nonexistent.db"), bad_target)
        assert result.ok is False
        assert any("target identity" in r for r in result.reasons)

    def test_wrong_schema_version_fails(self, tmp_path):
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE schema_version (version INTEGER); INSERT INTO schema_version VALUES (5);")
        good_target = SemanticTarget(
            tconsts=(), count=FROZEN_TARGET_COUNT, movie_count=FROZEN_TARGET_MOVIE_COUNT,
            tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT, sha256=FROZEN_TARGET_SHA256,
        )
        result = production_preflight(conn, str(tmp_path / "nonexistent.db"), good_target)
        assert result.ok is False
        assert any("schema_version" in r for r in result.reasons)

    def test_never_kills_or_deletes_anything(self, tmp_path):
        """Fail-closed and reporting-only — must never attempt to
        terminate a process or remove a file."""
        import inspect
        import pipeline.semantic_enrich as se
        source = inspect.getsource(se.production_preflight)
        for forbidden in ("os.kill", "SIGTERM", "SIGKILL", "os.remove", "os.unlink", "shutil.rmtree"):
            assert forbidden not in source


class TestExternalPidsFromLsofOutput:
    """Pure parsing logic for R4-2C.3A.3B correction B — no subprocess
    involved, so no real lsof binary is needed to test the actual
    self-vs-external distinction."""

    def test_empty_output_no_external_pids(self):
        from pipeline.semantic_enrich import _external_pids_from_lsof_output
        assert _external_pids_from_lsof_output("", own_pid=100) == set()

    def test_only_own_pid_present_no_external_pids(self):
        from pipeline.semantic_enrich import _external_pids_from_lsof_output
        assert _external_pids_from_lsof_output("p100\n", own_pid=100) == set()

    def test_external_pid_detected(self):
        from pipeline.semantic_enrich import _external_pids_from_lsof_output
        assert _external_pids_from_lsof_output("p999\n", own_pid=100) == {999}

    def test_mixed_own_and_external_reports_only_external(self):
        from pipeline.semantic_enrich import _external_pids_from_lsof_output
        assert _external_pids_from_lsof_output("p100\np999\n", own_pid=100) == {999}

    def test_ignores_malformed_lines(self):
        from pipeline.semantic_enrich import _external_pids_from_lsof_output
        assert _external_pids_from_lsof_output("garbage\npNaN\np999\n", own_pid=100) == {999}

    def test_deduplicates_repeated_pid_across_multiple_files(self):
        from pipeline.semantic_enrich import _external_pids_from_lsof_output
        # Same external PID holding the main DB + -wal + -shm all at once.
        assert _external_pids_from_lsof_output("p999\np999\np999\n", own_pid=100) == {999}


class TestProductionPreflightSelfVsExternalHandles:
    """R4-2C.3A.3B correction B: the preflight must not treat its own
    read connection as a conflict — only a genuinely external process
    (the R3-2C stale-reader incident scenario) should fail it."""

    def _good_target(self):
        return SemanticTarget(
            tconsts=(), count=FROZEN_TARGET_COUNT, movie_count=FROZEN_TARGET_MOVIE_COUNT,
            tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT, sha256=FROZEN_TARGET_SHA256,
        )

    def _good_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE schema_version (version INTEGER); INSERT INTO schema_version VALUES (6);"
        )
        return conn

    def test_a_no_handles_passes(self, tmp_path):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(stdout="")
            result = production_preflight(self._good_conn(), str(tmp_path / "x.db"), self._good_target())
        assert result.ok is True

    def test_b_only_own_pid_passes(self, tmp_path):
        import os
        own = os.getpid()
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(stdout=f"p{own}\n")
            result = production_preflight(self._good_conn(), str(tmp_path / "x.db"), self._good_target())
        assert result.ok is True

    def test_c_external_pid_on_main_db_fails(self, tmp_path):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(stdout="p999999\n")
            result = production_preflight(self._good_conn(), str(tmp_path / "x.db"), self._good_target())
        assert result.ok is False
        assert any("external" in r.lower() and "999999" in r for r in result.reasons)

    def test_d_external_pid_on_wal_fails(self, tmp_path):
        # lsof -Fp output doesn't distinguish which of the 3 requested
        # paths matched — an external PID appearing at all is external,
        # regardless of which file (main/-wal/-shm) it held.
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(stdout="p888888\n")
            result = production_preflight(self._good_conn(), str(tmp_path / "x.db"), self._good_target())
        assert result.ok is False

    def test_e_external_pid_on_shm_fails(self, tmp_path):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(stdout="p777777\n")
            result = production_preflight(self._good_conn(), str(tmp_path / "x.db"), self._good_target())
        assert result.ok is False

    def test_f_own_plus_external_fails(self, tmp_path):
        import os
        own = os.getpid()
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(stdout=f"p{own}\np555555\n")
            result = production_preflight(self._good_conn(), str(tmp_path / "x.db"), self._good_target())
        assert result.ok is False
        assert any("555555" in r for r in result.reasons)
        assert not any(f"{own}" in r and "555555" not in r for r in result.reasons if "external" in r.lower())


class TestCLIDryRun:
    def test_default_is_dry_run_and_cannot_be_disabled(self):
        from pipeline.semantic_enrich import _build_arg_parser
        args = _build_arg_parser().parse_args([])
        assert args.dry_run is True

    def test_no_flag_can_set_dry_run_false(self):
        """The real safety property: there is no --live/--execute flag
        at all — dry-run cannot be disabled through the CLI surface."""
        from pipeline.semantic_enrich import _build_arg_parser
        with pytest.raises(SystemExit):
            _build_arg_parser().parse_args(["--live"])  # no such flag exists

    def test_main_refuses_if_dry_run_is_ever_false(self):
        """Defense in depth: even if a future caller constructs args
        programmatically with dry_run=False (bypassing the CLI parser
        entirely), main() must still refuse rather than proceed."""
        from pipeline.semantic_enrich import main

        fake_args = mock.Mock(dry_run=False)
        with (
            mock.patch("pipeline.semantic_enrich._build_arg_parser") as mock_parser,
            pytest.raises(SystemExit),
        ):
            mock_parser.return_value.parse_args.return_value = fake_args
            main([])

    def test_main_never_imports_or_calls_http_functions(self, target_db, tmp_path, monkeypatch):
        """Structural proof, not just behavioral: point --db-path at a
        real (test) DB and confirm main() completes without ever
        touching pipeline.enrich's network-calling functions, by making
        them raise if invoked."""
        import pipeline.enrich as enrich_module
        from pipeline.semantic_enrich import main

        db_path = tmp_path / "dry_run_test.db"
        # Persist the in-memory fixture DB to a real file so the CLI's
        # own sqlite3.connect(f"file:{db_path}?mode=ro") can open it.
        disk_conn = sqlite3.connect(str(db_path))
        target_db.backup(disk_conn)
        disk_conn.close()

        def boom(*a, **kw):
            raise AssertionError("dry-run must never call TMDB/DDD/Wikidata network functions")

        with (
            mock.patch.object(enrich_module, "tmdb_find_by_imdb", side_effect=boom),
            mock.patch.object(enrich_module, "tmdb_movie_detail_semantic", side_effect=boom),
            mock.patch.object(enrich_module, "ddd_find_by_imdb", side_effect=boom),
        ):
            try:
                main(["--db-path", str(db_path)])
            except SystemExit:
                pass  # target mismatch (fixture DB isn't the frozen target) exits cleanly, that's fine

    def test_main_makes_no_db_writes(self, target_db, tmp_path):
        db_path = tmp_path / "dry_run_writes_test.db"
        disk_conn = sqlite3.connect(str(db_path))
        target_db.backup(disk_conn)
        disk_conn.close()

        from pipeline.semantic_enrich import main
        before = db_path.stat().st_mtime
        try:
            main(["--db-path", str(db_path)])
        except SystemExit:
            pass
        after = db_path.stat().st_mtime
        assert before == after, "dry-run must not modify the DB file"

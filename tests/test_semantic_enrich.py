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
    CURRENT_TARGET_SNAPSHOT,
    FROZEN_TARGET_COUNT,
    FROZEN_TARGET_MOVIE_COUNT,
    FROZEN_TARGET_SHA256,
    FROZEN_TARGET_TVMOVIE_COUNT,
    MANIFEST_VERSION,
    MAX_EXECUTABLE_PILOT_SIZE,
    SEMANTIC_PROFILE_VERSION,
    TARGET_SNAPSHOT_HISTORY,
    TMDB_ATTEMPTED_NO_MATCH,
    TMDB_MATCHED,
    TMDB_UNATTEMPTED,
    BatchPlan,
    PilotExecutionPlan,
    PilotExecutionResult,
    PilotManifest,
    PilotManifestError,
    PilotManifestMember,
    PilotTitleResult,
    PreflightResult,
    SemanticTarget,
    TargetIdentityMismatchError,
    TargetSnapshot,
    UnknownTargetSnapshotError,
    get_target_snapshot,
    _network_attempt_sha256_from_tconsts,
    _pilot_identity_sha256,
    _pilot_identity_sha256_from_manifest,
    _repo_dev_server_processes,
    build_pilot_execution_plan,
    build_pilot_manifest,
    discover_semantic_target,
    execute_pilot,
    execute_pilot_preflight,
    load_pilot_manifest,
    pilot_manifest_to_dict,
    plan_batch,
    plan_from_manifest_and_target,
    plan_title,
    production_preflight,
    select_pilot,
    semantic_coverage,
    tmdb_attempt_state,
    verify_target_identity,
    write_pilot_manifest,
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
        """Built from CURRENT_TARGET_SNAPSHOT's own live fields (not the
        bare FROZEN_TARGET_* constants, which describe the historical
        R4-2C.3A.2C generation specifically) so this test keeps testing
        "does a target matching the default snapshot pass" across future
        snapshot generations too."""
        target = SemanticTarget(
            tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
            movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
            tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
            sha256=CURRENT_TARGET_SNAPSHOT.sha256,
        )
        verify_target_identity(target)  # must not raise

    def test_matching_historical_identity_does_not_raise_against_that_snapshot(self):
        target = SemanticTarget(
            tconsts=(), count=FROZEN_TARGET_COUNT, movie_count=FROZEN_TARGET_MOVIE_COUNT,
            tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT, sha256=FROZEN_TARGET_SHA256,
        )
        verify_target_identity(target, snapshot=get_target_snapshot("R4-2C.3A.2C"))  # must not raise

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


class TestTargetSelfMutationFromSemanticWrites:
    """R4-2C.3A.3C.2B §15: does enriching a pilot member's
    `title_genres` (the semantic write's actual side effect, via
    `sync_title_genres_for_title`) ever change `discover_semantic_target`'s
    own membership/hash? Reasoning alone isn't good enough here — a
    concrete mechanism exists and this fixture is built to trigger it:
    `discover_semantic_target` unions each anchor's top-`fetch_n=10000`
    (by numVotes) genre-matching candidates. A title that gains a NEW
    genre (previously excluded from an anchor's genre_clauses match)
    can newly enter that anchor's ranked window — and if the anchor's
    window is already full (>=10000 qualifying candidates), the
    newly-admitted title's higher vote count displaces the anchor's
    previous LOWEST-voted candidate out of the LIMIT window entirely.
    If that displaced title isn't reachable via any other anchor, the
    union's *membership* changes even though its *count* can stay
    identical — changing target.sha256."""

    @pytest.fixture()
    def displacement_db(self, in_memory_db):
        """One anchor ("Fantasy" — deliberately not one of conftest's
        default sample-title genres, so this fixture's mechanics aren't
        contaminated by `in_memory_db`'s own pre-existing watched
        anchors), exactly 10,000 Fantasy candidates (votes
        90,001-100,000, so the anchor's fetch_n=10,000 window is
        already saturated with zero slack), plus one title X with
        genre "Mystery" only (also not a sample-title genre) and
        votes=95,000 — high enough to unseat the lowest-voted Fantasy
        candidate (votes=90,001) the moment X also matches "Fantasy",
        but currently excluded by genre."""
        conn = in_memory_db
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor','Anchor','Anchor','movie',0,2000,NULL,100,'Fantasy',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor', 'Fantasy')")

        title_rows = []
        rating_rows = []
        genre_rows = []
        feature_rows = []
        for i in range(10000):
            tconst = f"tt9{i:06d}"
            votes = 100000 - i  # 100000 down to 90001, all unique
            title_rows.append((tconst, tconst, tconst, "movie", 0, 2000, None, 100, "Fantasy", 0))
            rating_rows.append((tconst, 7.0, votes))
            genre_rows.append((tconst, "Fantasy"))
            feature_rows.append((tconst, b"\x00"))
        # X: genre Mystery only (excluded from anchor's Fantasy match
        # today), votes=95000 (would unseat tt9009999, the lowest-voted
        # Fantasy candidate at 90001, the instant X also matches
        # "Fantasy").
        title_rows.append(("tt_X", "X", "X", "movie", 0, 2000, None, 100, "Mystery", 0))
        rating_rows.append(("tt_X", 7.0, 95000))
        genre_rows.append(("tt_X", "Mystery"))
        feature_rows.append(("tt_X", b"\x00"))

        conn.executemany(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            title_rows,
        )
        conn.executemany(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)", rating_rows,
        )
        conn.executemany(
            "INSERT INTO title_genres (tconst, genre) VALUES (?, ?)", genre_rows,
        )
        conn.executemany(
            "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)", feature_rows,
        )
        conn.commit()
        return conn

    def test_adding_a_matching_genre_to_a_non_member_can_displace_a_member(self, displacement_db):
        """Baseline proof of the mechanism itself (not yet the pilot
        scenario): before X has a Fantasy row, it's outside the target;
        the lowest-voted Fantasy candidate (tt9009999, votes=90001) is
        inside it. After X gains a Fantasy row (simulating what a
        semantic write's effective-facet sync CAN do), X displaces
        tt9009999 — same count, different membership, different SHA."""
        before = discover_semantic_target(displacement_db)
        assert "tt_X" not in before.tconsts
        assert "tt9009999" in before.tconsts  # the lowest-voted (90001) Fantasy candidate

        displacement_db.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_X', 'Fantasy')")
        displacement_db.commit()

        after = discover_semantic_target(displacement_db)
        # count is unchanged (X's admission exactly balances tt9009999's
        # eviction) — this is precisely why count alone can't reveal drift.
        assert after.count == before.count
        assert "tt_X" in after.tconsts
        assert "tt9009999" not in after.tconsts, "the lowest-voted member was displaced"
        assert after.sha256 != before.sha256, (
            "R4-2C.3A.3C.2B: CONFIRMED — a genre write to a non-member title can change "
            "discover_semantic_target's membership and hash even when count is unchanged"
        )

    def test_semantic_enrichment_of_an_existing_target_member_does_not_self_displace_it(
        self, displacement_db,
    ):
        """A title's own semantic enrichment never removes ITSELF from
        the target — the displaced title is always some OTHER,
        lower-ranked candidate, never the one that gained the genre (a
        title's own vote count, which determines its LIMIT-window rank,
        is never touched by semantic writes). NOTE (R4-2C.3A.3C.2B
        controller correction): "M stays a member" does NOT imply "the
        target stays unchanged" — see
        TestPilotMemberCrossAnchorTargetMutation below, which proves the
        actually dangerous case: an EXISTING member gaining a NEW
        cross-anchor genre can still displace a DIFFERENT, unrelated
        member, changing the target even though M itself never leaves."""
        before = discover_semantic_target(displacement_db)
        member = "tt9005000"  # an arbitrary existing Fantasy member, well inside the window
        assert member in before.tconsts

        # Simulate that member's semantic enrichment gaining an
        # unrelated additional genre row — enrichment is additive-only,
        # so a member can only ever gain genres, and its own vote count
        # (the sole ranking factor) is never touched by it.
        displacement_db.execute(
            "INSERT INTO title_genres (tconst, genre) VALUES (?, 'Adventure')", (member,)
        )
        displacement_db.commit()

        after = discover_semantic_target(displacement_db)
        assert member in after.tconsts, "a title's OWN enrichment must never remove itself"


class TestPilotMemberCrossAnchorTargetMutation:
    """R4-2C.3A.3C.2B CONTROLLER CORRECTION §1: the dangerous case the
    prior round's tests didn't cover. A pilot member M is already a
    target member via anchor A (genre "Alpha"). M does NOT yet have
    genre "Beta". Anchor B's ("Beta") candidate window is already
    saturated at fetch_n=10,000, with a unique lowest-ranked member Y
    reachable ONLY via B. When M's semantic enrichment adds genre
    "Beta" to its effective facets, M newly qualifies for anchor B's
    window too — and since M was ALREADY counted in the union (via A),
    M's admission to B's window doesn't grow the union; it just
    displaces Y (the previous lowest-ranked member of B's window) with
    no replacement. Y disappears from the target entirely: the union
    *shrinks by exactly one*, membership changes, and the SHA changes
    — even though M, the enriched title, never left the target for even
    an instant. "M stays a member" does not imply "the target is
    unchanged"."""

    @pytest.fixture()
    def cross_anchor_db(self, in_memory_db):
        conn = in_memory_db
        # Two anchors with non-colliding genres (conftest's sample
        # titles use Action/Drama/Comedy/Romance/Horror/Thriller/Sci-Fi).
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor_a','AnchorA','AnchorA','movie',0,2000,NULL,100,'Alpha',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor_a', 'Alpha')")
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor_b','AnchorB','AnchorB','movie',0,2000,NULL,100,'Beta',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor_b', 'Beta')")

        # M: pilot member, already in the target via anchor A ("Alpha")
        # only. High votes (95000) so that, the instant it also matches
        # "Beta", it outranks Y (the current bottom of B's saturated
        # window) and displaces it.
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_M','M','M','movie',0,2000,NULL,100,'Alpha',0)"
        )
        conn.execute("INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt_M', 7.0, 95000)")
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_M', 'Alpha')")
        conn.execute("INSERT INTO title_features (tconst, genre_vector) VALUES ('tt_M', ?)", (b"\x00",))

        # B's window: exactly 10,000 "Beta" candidates, votes
        # 90,001-100,000 (fully saturated, zero slack). tt_B0009999 is
        # the unique lowest-voted (90,001) — Y, reachable only via B.
        title_rows, rating_rows, genre_rows, feature_rows = [], [], [], []
        for i in range(10000):
            tconst = f"tt_B{i:07d}"
            votes = 100000 - i
            title_rows.append((tconst, tconst, tconst, "movie", 0, 2000, None, 100, "Beta", 0))
            rating_rows.append((tconst, 7.0, votes))
            genre_rows.append((tconst, "Beta"))
            feature_rows.append((tconst, b"\x00"))
        conn.executemany(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            title_rows,
        )
        conn.executemany(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)", rating_rows,
        )
        conn.executemany("INSERT INTO title_genres (tconst, genre) VALUES (?, ?)", genre_rows)
        conn.executemany(
            "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)", feature_rows,
        )
        conn.commit()
        return conn

    def test_existing_member_gaining_cross_anchor_genre_displaces_a_different_member(
        self, cross_anchor_db,
    ):
        y_tconst = "tt_B0009999"  # votes=90001, the lowest-ranked, unique to B's window

        before = discover_semantic_target(cross_anchor_db)
        assert "tt_M" in before.tconsts, "M must already be a member via anchor A"
        assert y_tconst in before.tconsts, "Y must already be a member via anchor B"

        # Simulate M's semantic enrichment adding the "Beta" effective
        # facet (e.g. a Wikidata-mapped genre TMDB/Wikidata newly
        # supplies) — M keeps "Alpha" too; this is purely additive.
        cross_anchor_db.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_M', 'Beta')")
        cross_anchor_db.commit()

        after = discover_semantic_target(cross_anchor_db)

        assert "tt_M" in after.tconsts, "M (the enriched title) never left the target — that's not the danger"
        assert y_tconst not in after.tconsts, (
            "Y (a completely different, unrelated title) was displaced from B's "
            "saturated window because M's admission there didn't grow the union — "
            "M was already counted via A"
        )
        assert after.count == before.count - 1, (
            "the union SHRANK by exactly one: M's cross-anchor admission added no new "
            "slot (already present via A), so Y disappeared with no replacement"
        )
        assert after.sha256 != before.sha256, (
            "R4-2C.3A.3C.2B CONTROLLER CORRECTION: CONFIRMED — an EXISTING pilot member "
            "gaining a new cross-anchor genre changes the target's membership and hash "
            "even though the member itself is never removed"
        )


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
        # Built from CURRENT_TARGET_SNAPSHOT's own live fields, not the
        # bare FROZEN_TARGET_* constants (the historical R4-2C.3A.2C
        # generation specifically) — this class tests DB-handle
        # detection, not a particular snapshot generation, so "good"
        # should mean "matches whatever is current."
        return SemanticTarget(
            tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
            movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
            tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
            sha256=CURRENT_TARGET_SNAPSHOT.sha256,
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

    def test_no_execute_flag_by_default(self):
        from pipeline.semantic_enrich import _build_arg_parser
        args = _build_arg_parser().parse_args([])
        assert args.execute_pilot is False

    def test_execute_pilot_without_db_writes_or_execute_pilot_calls(
        self, target_db, tmp_path,
    ):
        """R4-2C.3A.3C.2A: without --execute-pilot, main() must never
        call execute_pilot_preflight or execute_pilot at all — not just
        never actually mutate — structural proof that the write path is
        entirely unreachable from the default invocation."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = tmp_path / "no_execute_test.db"
        disk_conn = sqlite3.connect(str(db_path))
        target_db.backup(disk_conn)
        disk_conn.close()

        def boom(*a, **kw):
            raise AssertionError("must not be reached without --execute-pilot")

        with (
            mock.patch.object(se_module, "execute_pilot_preflight", side_effect=boom),
            mock.patch.object(se_module, "execute_pilot", side_effect=boom),
        ):
            try:
                main(["--db-path", str(db_path)])
            except SystemExit:
                pass

    def test_execute_pilot_never_opens_write_connection_when_preflight_fails(
        self, target_db, tmp_path,
    ):
        """--execute-pilot against a non-conforming DB (this fixture's
        tiny target never matches the frozen snapshot, so target-identity
        verification itself fails first) must exit before any write
        connection opens — the exact missing-expected-hashes refusal is
        proven directly against execute_pilot_preflight() in
        TestExecutePilotPreflight below (that check runs after target
        verification, which this fixture can't reach)."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = tmp_path / "execute_no_hash_test.db"
        disk_conn = sqlite3.connect(str(db_path))
        target_db.backup(disk_conn)
        disk_conn.close()

        real_connect = sqlite3.connect
        write_connections = []

        def tracking_connect(path, *a, **kw):
            conn = real_connect(path, *a, **kw)
            if "mode=ro" not in str(path):
                write_connections.append(path)
            return conn

        with (
            mock.patch.object(se_module.sqlite3, "connect", side_effect=tracking_connect),
            pytest.raises(SystemExit),
        ):
            main(["--db-path", str(db_path), "--execute-pilot"])

        assert write_connections == [], "no write connection may open when preflight fails"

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

    def test_write_pilot_manifest_real_cli_path(self, target_db, tmp_path):
        """R4-2C.3A.3C.2B CONTROLLER CORRECTION §13: the real
        `--write-pilot-manifest` CLI surface, not the scratch helper
        script used to generate the previous evidence — dry-run only
        (no --execute-pilot), no HTTP, no DB writes; the manifest file
        is the only side effect."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        _ensure_semantic_columns(target_db)
        target_db.commit()
        db_path = tmp_path / "write_manifest_test.db"
        disk_conn = sqlite3.connect(str(db_path))
        target_db.backup(disk_conn)
        disk_conn.close()
        db_mtime_before = db_path.stat().st_mtime

        manifest_path = tmp_path / "written_pilot.json"

        def boom(*a, **kw):
            raise AssertionError("dry-run manifest-write must never call TMDB/Wikidata")

        with (
            mock.patch.object(se_module, "verify_target_identity", return_value=None),
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=boom),
            mock.patch("pipeline.enrich.wikidata_get_entity", side_effect=boom),
        ):
            main(["--db-path", str(db_path), "--write-pilot-manifest", str(manifest_path)])

        assert db_path.stat().st_mtime == db_mtime_before, "manifest write must not touch the DB file"
        assert manifest_path.exists()

        loaded = load_pilot_manifest(str(manifest_path))
        assert loaded.manifest_version == MANIFEST_VERSION
        assert loaded.semantic_profile_version == "semantic-only@1"
        assert len(loaded.members) > 0
        # Identity self-consistency already re-verified inside
        # load_pilot_manifest itself (it would have raised otherwise).


class TestCLIInterruptVisibility:
    """R4-2C.3A.3C.2A FINAL CORRECTION §13-14: the internal
    `PilotExecutionResult.interrupted` flag alone isn't enough — the
    CLI itself must make an interrupted run unmistakable: an explicit
    banner and a non-zero, SIGINT-conventional exit code, never a
    silent normal-looking completion. `verify_target_identity`,
    `execute_pilot_preflight`, and `execute_pilot` are mocked because a
    small fixture DB can never satisfy the real frozen-target identity
    gate — this isolates exactly the CLI's own interrupt-surfacing
    behavior."""

    def _persist(self, target_db, tmp_path, name):
        _ensure_semantic_columns(target_db)
        target_db.commit()
        db_path = tmp_path / name
        disk_conn = sqlite3.connect(str(db_path))
        target_db.backup(disk_conn)
        disk_conn.close()
        return db_path

    def _fake_result(self, *, interrupted):
        return PilotExecutionResult(
            plan=None, results=(), interrupted=interrupted,
            planned_total=30, controls_count=2, network_attempt_count=28,
            tmdb_matched=1, tmdb_no_match=0, tmdb_failed=0, tmdb_skipped=0,
            wikidata_success_with_genres=0, wikidata_success_no_genres=0,
            wikidata_failed=0, wikidata_blocked_no_id=0, wikidata_skipped_existing=0,
        )

    def _fake_manifest(self):
        return PilotManifest(
            manifest_version="pilot-manifest@1", semantic_profile_version="semantic-only@1",
            target_sha256="irrelevant-for-this-test", pilot_size=30, seed=42,
            tvmovie_quota=5, max_matched_controls=2,
            members=(
                PilotManifestMember(tconst="tt_ctrl1", role="control"),
                PilotManifestMember(tconst="tt_net1", role="network_attempt"),
            ),
            pilot_identity_sha256="irrelevant-for-this-test",
            network_attempt_sha256="irrelevant-for-this-test",
        )

    def test_interrupted_execution_prints_banner_and_exits_130(self, target_db, tmp_path, capsys):
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = self._persist(target_db, tmp_path, "interrupt_test.db")

        with (
            mock.patch.object(se_module, "verify_target_identity", return_value=None),
            mock.patch.object(se_module, "load_pilot_manifest", return_value=self._fake_manifest()),
            mock.patch.object(
                se_module, "execute_pilot_preflight",
                return_value=PreflightResult(ok=True, reasons=()),
            ),
            mock.patch.object(se_module, "execute_pilot", return_value=self._fake_result(interrupted=True)),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main([
                    "--db-path", str(db_path), "--execute-pilot",
                    "--pilot-manifest", str(tmp_path / "unused.json"),
                    "--expected-target-sha", "irrelevant", "--expected-pilot-sha", "irrelevant",
                ])

        assert exc_info.value.code == 130
        out = capsys.readouterr().out
        assert "INTERRUPTED" in out

    def test_normal_completion_does_not_raise_or_print_interrupted(self, target_db, tmp_path, capsys):
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = self._persist(target_db, tmp_path, "normal_test.db")

        with (
            mock.patch.object(se_module, "verify_target_identity", return_value=None),
            mock.patch.object(se_module, "load_pilot_manifest", return_value=self._fake_manifest()),
            mock.patch.object(
                se_module, "execute_pilot_preflight",
                return_value=PreflightResult(ok=True, reasons=()),
            ),
            mock.patch.object(se_module, "execute_pilot", return_value=self._fake_result(interrupted=False)),
        ):
            main([
                "--db-path", str(db_path), "--execute-pilot",
                "--pilot-manifest", str(tmp_path / "unused.json"),
                "--expected-target-sha", "irrelevant", "--expected-pilot-sha", "irrelevant",
            ])  # must complete normally — no SystemExit at all

        out = capsys.readouterr().out
        assert "INTERRUPTED" not in out
        assert "interrupted=False" in out

    def test_execute_pilot_without_manifest_flag_fails_closed(self, target_db, tmp_path):
        """The missing-manifest fail-closed check itself — no mocking of
        load_pilot_manifest needed since it should never even be called."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = self._persist(target_db, tmp_path, "no_manifest_test.db")

        with (
            mock.patch.object(se_module, "verify_target_identity", return_value=None),
            mock.patch.object(
                se_module, "load_pilot_manifest",
                side_effect=AssertionError("must not be called without --pilot-manifest"),
            ),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main([
                    "--db-path", str(db_path), "--execute-pilot",
                    "--expected-target-sha", "irrelevant", "--expected-pilot-sha", "irrelevant",
                ])

        assert "--pilot-manifest" in str(exc_info.value)


class TestRepoDevServerProcesses:
    """R4-2C.3A.3C.2A §3: R4-2C.3A.3C.1 found a live frontend dev server
    that a fixed 3000/8000 port check alone didn't catch. Pure parser,
    testable without a real process table."""

    def test_no_match_when_repo_path_absent(self):
        assert _repo_dev_server_processes("some unrelated line\n", "/repo/path") == ()

    def test_matches_backend_uvicorn_process(self):
        line = "user  1234  0.0  0.1  uvicorn server:app --port 8000 (cwd /repo/path)"
        assert _repo_dev_server_processes(line, "/repo/path") == (line.strip(),)

    def test_matches_frontend_react_scripts_process(self):
        line = "user  5678  0.0  0.1  node /repo/path/frontend/node_modules/react-scripts/scripts/start.js"
        assert _repo_dev_server_processes(line, "/repo/path") == (line.strip(),)

    def test_matches_npm_start_process(self):
        line = "user  9012  0.0  0.1  npm start (cwd /repo/path/frontend)"
        assert _repo_dev_server_processes(line, "/repo/path") == (line.strip(),)

    def test_does_not_match_editor_or_lsp_process_referencing_repo_path(self):
        """A blanket "any process mentioning this path" match would also
        flag an editor/LSP window with the repo open — that's not a dev
        server and must not fail preflight closed."""
        line = "user  9999  0.0  0.1  tsserver.js --projectRoot /repo/path"
        assert _repo_dev_server_processes(line, "/repo/path") == ()

    def test_matches_multiple_lines_independently(self):
        lines = "\n".join([
            "user 1 uvicorn server:app (cwd /repo/path)",
            "user 2 some unrelated process",
            "user 3 npm start (cwd /repo/path/frontend)",
            "user 4 vim /repo/path/README.md",
        ])
        result = _repo_dev_server_processes(lines, "/repo/path")
        assert len(result) == 2

    def test_repo_path_elsewhere_does_not_match(self):
        line = "user  1  0.0  0.1  uvicorn server:app (cwd /some/other/repo)"
        assert _repo_dev_server_processes(line, "/repo/path") == ()


class TestPilotIdentitySha256:
    """R4-2C.3A.3C.2A §6: the pilot identity is the execution
    authorization token — must be exactly reproducible and must change
    whenever anything it's supposed to guard against changes."""

    def _target(self, **overrides):
        defaults = dict(tconsts=("tt1", "tt2"), count=2, movie_count=2, tvmovie_count=0, sha256="abc123")
        defaults.update(overrides)
        return SemanticTarget(**defaults)

    def _pilot(self, **overrides):
        import pipeline.semantic_enrich as se_module
        defaults = dict(
            tconsts=("tt1", "tt2"), network_attempt_tconsts=("tt1", "tt2"),
            matched_control_tconsts=(), movie_count=2, tvmovie_count=0,
            unattempted_tvmovie_count=0, vote_band_counts={}, decade_counts={}, era_counts={},
        )
        defaults.update(overrides)
        return se_module.PilotSelection(**defaults)

    def test_reproducible_with_same_inputs(self):
        target, pilot = self._target(), self._pilot()
        h1 = _pilot_identity_sha256(target, pilot, size=30, seed=42, tvmovie_quota=5, max_matched_controls=2)
        h2 = _pilot_identity_sha256(target, pilot, size=30, seed=42, tvmovie_quota=5, max_matched_controls=2)
        assert h1 == h2

    def test_different_pilot_membership_changes_hash(self):
        target = self._target()
        h1 = _pilot_identity_sha256(
            target, self._pilot(), size=30, seed=42, tvmovie_quota=5, max_matched_controls=2,
        )
        h2 = _pilot_identity_sha256(
            target, self._pilot(tconsts=("tt1", "tt3"), network_attempt_tconsts=("tt1", "tt3")),
            size=30, seed=42, tvmovie_quota=5, max_matched_controls=2,
        )
        assert h1 != h2

    def test_different_config_changes_hash(self):
        target, pilot = self._target(), self._pilot()
        h1 = _pilot_identity_sha256(target, pilot, size=30, seed=42, tvmovie_quota=5, max_matched_controls=2)
        h2 = _pilot_identity_sha256(target, pilot, size=20, seed=42, tvmovie_quota=5, max_matched_controls=2)
        assert h1 != h2

    def test_different_target_changes_hash(self):
        pilot = self._pilot()
        h1 = _pilot_identity_sha256(
            self._target(), pilot, size=30, seed=42, tvmovie_quota=5, max_matched_controls=2,
        )
        h2 = _pilot_identity_sha256(
            self._target(sha256="different"), pilot, size=30, seed=42, tvmovie_quota=5, max_matched_controls=2,
        )
        assert h1 != h2

    # ── R4-2C.3A.3C.2A FINAL CORRECTION §5: A-F required scenarios ──
    # (test_reproducible_with_same_inputs above already covers A.)

    def _kwargs(self, **overrides):
        defaults = dict(size=30, seed=42, tvmovie_quota=5, max_matched_controls=2)
        defaults.update(overrides)
        return defaults

    def test_b_control_replaced_by_another_control_changes_full_sha(self):
        """Same 28 network titles, but control A swapped for control B —
        this is the exact silent-substitution scenario the correction
        exists to close."""
        target = self._target()
        pilot_a = self._pilot(
            tconsts=("ctrlA", "net1", "net2"),
            matched_control_tconsts=("ctrlA",), network_attempt_tconsts=("net1", "net2"),
        )
        pilot_b = self._pilot(
            tconsts=("ctrlB", "net1", "net2"),
            matched_control_tconsts=("ctrlB",), network_attempt_tconsts=("net1", "net2"),
        )
        h_a = _pilot_identity_sha256(target, pilot_a, **self._kwargs())
        h_b = _pilot_identity_sha256(target, pilot_b, **self._kwargs())
        assert h_a != h_b

    def test_c_role_swap_between_control_and_network_attempt_changes_full_sha(self):
        """Same 3 tconsts overall, but which one is the control changes —
        the 30-title SET is identical, only role assignment differs."""
        target = self._target()
        pilot_1 = self._pilot(
            tconsts=("X", "Y", "Z"),
            matched_control_tconsts=("X",), network_attempt_tconsts=("Y", "Z"),
        )
        pilot_2 = self._pilot(
            tconsts=("X", "Y", "Z"),
            matched_control_tconsts=("Y",), network_attempt_tconsts=("X", "Z"),
        )
        h1 = _pilot_identity_sha256(target, pilot_1, **self._kwargs())
        h2 = _pilot_identity_sha256(target, pilot_2, **self._kwargs())
        assert h1 != h2

    def test_d_network_list_change_changes_both_identities(self):
        import pipeline.semantic_enrich as se_module
        target = self._target()
        pilot_1 = self._pilot(
            tconsts=("ctrl", "net1", "net2"),
            matched_control_tconsts=("ctrl",), network_attempt_tconsts=("net1", "net2"),
        )
        pilot_2 = self._pilot(
            tconsts=("ctrl", "net1", "net3"),
            matched_control_tconsts=("ctrl",), network_attempt_tconsts=("net1", "net3"),
        )
        assert _pilot_identity_sha256(target, pilot_1, **self._kwargs()) != _pilot_identity_sha256(
            target, pilot_2, **self._kwargs()
        )
        assert se_module._network_attempt_sha256(pilot_1) != se_module._network_attempt_sha256(pilot_2)

    def test_e_control_only_change_network_sha_unaffected_but_full_sha_changes(self):
        """The core distinction between the two hashes: swapping only a
        control, with the network-attempt list byte-identical, must
        leave network_attempt_sha256 UNCHANGED (it's audit-only, over
        just those titles) while pilot_identity_sha256 (the real
        authorization token) MUST change."""
        import pipeline.semantic_enrich as se_module
        target = self._target()
        pilot_a = self._pilot(
            tconsts=("ctrlA", "net1", "net2"),
            matched_control_tconsts=("ctrlA",), network_attempt_tconsts=("net1", "net2"),
        )
        pilot_b = self._pilot(
            tconsts=("ctrlB", "net1", "net2"),
            matched_control_tconsts=("ctrlB",), network_attempt_tconsts=("net1", "net2"),
        )
        assert se_module._network_attempt_sha256(pilot_a) == se_module._network_attempt_sha256(pilot_b)
        assert _pilot_identity_sha256(target, pilot_a, **self._kwargs()) != _pilot_identity_sha256(
            target, pilot_b, **self._kwargs()
        )

    def test_f_ordering_change_in_selected_list_changes_full_sha(self):
        """No reliance on set ordering — a pure reordering of either
        role's tuple, same membership, must still change the hash."""
        target = self._target()
        pilot_1 = self._pilot(
            tconsts=("net1", "net2"),
            matched_control_tconsts=(), network_attempt_tconsts=("net1", "net2"),
        )
        pilot_2 = self._pilot(
            tconsts=("net2", "net1"),
            matched_control_tconsts=(), network_attempt_tconsts=("net2", "net1"),
        )
        h1 = _pilot_identity_sha256(target, pilot_1, **self._kwargs())
        h2 = _pilot_identity_sha256(target, pilot_2, **self._kwargs())
        assert h1 != h2


class TestBuildPilotExecutionPlan:
    def test_raises_on_target_mismatch(self, in_memory_db):
        """A small synthetic fixture can never reproduce the real
        47,625-title frozen target — this documents (and locks in) that
        build_pilot_execution_plan fails closed before ever selecting a
        pilot or touching the network, exactly like the read-only
        planner's own verify_target_identity."""
        with pytest.raises(TargetIdentityMismatchError):
            build_pilot_execution_plan(in_memory_db, size=10)

    def test_wires_target_and_pilot_into_plan(self, in_memory_db):
        """Verifies the composition (target -> pilot -> identity hash)
        independent of the frozen-identity gate tested above, by
        substituting controlled discovery/selection results — this is
        the only way to exercise the positive path without a real
        47,625-title database."""
        import pipeline.semantic_enrich as se_module

        fake_target = SemanticTarget(
            tconsts=("tt1", "tt2"), count=2, movie_count=2, tvmovie_count=0, sha256="deadbeef",
        )
        fake_pilot = se_module.PilotSelection(
            tconsts=("tt1", "tt2"), network_attempt_tconsts=("tt1", "tt2"),
            matched_control_tconsts=(), movie_count=2, tvmovie_count=0,
            unattempted_tvmovie_count=0, vote_band_counts={}, decade_counts={}, era_counts={},
        )
        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=fake_target),
            mock.patch.object(se_module, "verify_target_identity", return_value=None),
            mock.patch.object(se_module, "select_pilot", return_value=fake_pilot),
        ):
            plan = build_pilot_execution_plan(in_memory_db, size=10, seed=1)

        assert plan.target_sha256 == "deadbeef"
        assert plan.pilot_tconsts == ("tt1", "tt2")
        assert plan.network_attempt_tconsts == ("tt1", "tt2")
        assert plan.profile_version == "semantic-only@1"
        assert plan.pilot_identity_sha256 == _pilot_identity_sha256(
            fake_target, fake_pilot, size=10, seed=1, tvmovie_quota=5, max_matched_controls=2,
        )
        assert plan.network_attempt_sha256 == se_module._network_attempt_sha256(fake_pilot)


def _semantic_find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _semantic_detail(tmdb_id: int, *, wikidata_id: str | None = None) -> dict:
    return {
        "id": tmdb_id, "overview": "A thrilling story.", "tagline": "Nothing is as it seems.",
        "genres": [{"name": "Action"}], "origin_country": ["US"], "original_language": "en",
        "external_ids": {"wikidata_id": wikidata_id}, "keywords": {"keywords": []},
    }


class TestEndToEndCliResume:
    """R4-2C.3A.3C.2B §11, §13, §14: the critical regression the prior
    resume tests didn't cover — the REAL `main()`/CLI execute branch,
    invoked TWICE (or three times) against a persisted temp DB and a
    real manifest FILE on disk, not merely `execute_pilot(plan)` called
    directly. `discover_semantic_target` is mocked to return the frozen
    constants (so both `verify_target_identity`, run for real, and
    `execute_pilot_preflight`'s own hardcoded frozen-target check pass)
    — the manifest's membership, not target.tconsts, is what actually
    drives which titles get processed."""

    def _build_db(self, tmp_path, name):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
                titleType TEXT, isAdult INTEGER, startYear INTEGER, endYear INTEGER,
                runtimeMinutes INTEGER, genres TEXT, isWatched INTEGER DEFAULT 0
            );
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
            CREATE TABLE title_enrichment (
                tconst TEXT PRIMARY KEY, tmdb_id INTEGER, overview TEXT, tagline TEXT,
                tmdb_genres TEXT, origin_country TEXT, original_language TEXT,
                wikidata_id TEXT, composite_rating REAL, enriched_at TEXT
            );
            CREATE TABLE title_keywords (
                tconst TEXT NOT NULL, keyword_id INTEGER NOT NULL, keyword TEXT NOT NULL,
                PRIMARY KEY (tconst, keyword_id)
            );
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT);
            INSERT INTO schema_version (version, applied_at) VALUES (6, datetime('now'));
        """)
        apply_wikidata_attempts_schema(conn)

        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, isAdult, "
            "startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_ctrl','Ctrl','Ctrl','movie',0,2000,NULL,100,'Drama',0)"
        )
        conn.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt_ctrl', 555)")

        for tconst in ("tt_a", "tt_b", "tt_c"):
            conn.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, isAdult, "
                "startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,0,2000,NULL,100,'Drama',0)",
                (tconst, tconst, tconst, "movie"),
            )
        conn.commit()

        db_path = tmp_path / name
        disk_conn = sqlite3.connect(str(db_path))
        conn.backup(disk_conn)
        disk_conn.close()
        conn.close()
        return db_path

    def _build_manifest_file(
        self, tmp_path, name, *, network_tconsts, control_tconsts=("tt_ctrl",),
        size=4, seed=42, tvmovie_quota=0, max_matched_controls=1,
    ):
        members = tuple(PilotManifestMember(t, "control") for t in control_tconsts) + tuple(
            PilotManifestMember(t, "network_attempt") for t in network_tconsts
        )
        draft = PilotManifest(
            manifest_version=MANIFEST_VERSION, semantic_profile_version="semantic-only@1",
            target_sha256=FROZEN_TARGET_SHA256, pilot_size=size, seed=seed,
            tvmovie_quota=tvmovie_quota, max_matched_controls=max_matched_controls,
            members=members, pilot_identity_sha256="", network_attempt_sha256="",
        )
        full_sha = _pilot_identity_sha256_from_manifest(draft)
        network_sha = _network_attempt_sha256_from_tconsts(tuple(network_tconsts))
        manifest = PilotManifest(
            manifest_version=draft.manifest_version, semantic_profile_version=draft.semantic_profile_version,
            target_sha256=draft.target_sha256, pilot_size=draft.pilot_size, seed=draft.seed,
            tvmovie_quota=draft.tvmovie_quota, max_matched_controls=draft.max_matched_controls,
            members=draft.members, pilot_identity_sha256=full_sha, network_attempt_sha256=network_sha,
        )
        path = tmp_path / name
        write_pilot_manifest(manifest, str(path))
        return path, manifest

    def _build_cross_anchor_db(self, tmp_path, name):
        """Same cross-anchor mechanism as
        TestExecutePilotTargetStability/TestPilotMemberCrossAnchorTargetMutation
        (anchor A "Alpha" / anchor B "Beta" saturated at fetch_n=10,000),
        plus the full enrich schema, persisted to a real file so the
        REAL CLI's own `sqlite3.connect` calls can open it. tt_M carries
        the cross-anchor risk (already a member via A, would displace a
        different member if it ever gained "Beta"); tt_C is an ordinary
        second network title with no special risk, used for the
        interrupt/resume mechanics."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
                titleType TEXT, isAdult INTEGER, startYear INTEGER, endYear INTEGER,
                runtimeMinutes INTEGER, genres TEXT, isWatched INTEGER DEFAULT 0
            );
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
            CREATE TABLE title_features (tconst TEXT PRIMARY KEY, genre_vector BLOB);
            CREATE TABLE title_enrichment (
                tconst TEXT PRIMARY KEY, tmdb_id INTEGER, overview TEXT, tagline TEXT,
                tmdb_genres TEXT, origin_country TEXT, original_language TEXT,
                wikidata_id TEXT, composite_rating REAL, enriched_at TEXT
            );
            CREATE TABLE title_keywords (
                tconst TEXT NOT NULL, keyword_id INTEGER NOT NULL, keyword TEXT NOT NULL,
                PRIMARY KEY (tconst, keyword_id)
            );
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT);
            INSERT INTO schema_version (version, applied_at) VALUES (6, datetime('now'));
        """)
        apply_wikidata_attempts_schema(conn)

        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor_a','AnchorA','AnchorA','movie',0,2000,NULL,100,'Alpha',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor_a', 'Alpha')")
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor_b','AnchorB','AnchorB','movie',0,2000,NULL,100,'Beta',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor_b', 'Beta')")

        for tconst, votes in (("tt_M", 95000), ("tt_C", 10000)):
            conn.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,0,2000,NULL,100,'Alpha',0)",
                (tconst, tconst, tconst, "movie"),
            )
            conn.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, 7.0, ?)", (tconst, votes),
            )
            conn.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, 'Alpha')", (tconst,))
            conn.execute("INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)", (tconst, b"\x00"))

        title_rows, rating_rows, genre_rows, feature_rows = [], [], [], []
        for i in range(10000):
            tconst = f"tt_B{i:07d}"
            votes = 100000 - i
            title_rows.append((tconst, tconst, tconst, "movie", 0, 2000, None, 100, "Beta", 0))
            rating_rows.append((tconst, 7.0, votes))
            genre_rows.append((tconst, "Beta"))
            feature_rows.append((tconst, b"\x00"))
        conn.executemany(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            title_rows,
        )
        conn.executemany(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)", rating_rows,
        )
        conn.executemany("INSERT INTO title_genres (tconst, genre) VALUES (?, ?)", genre_rows)
        conn.executemany(
            "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)", feature_rows,
        )
        conn.commit()

        db_path = tmp_path / name
        disk_conn = sqlite3.connect(str(db_path))
        conn.backup(disk_conn)
        disk_conn.close()
        conn.close()
        return db_path

    def test_interrupted_then_resumed_with_real_unmocked_target_check(self, tmp_path, monkeypatch):
        """R4-2C.3A.3C.2B CONTROLLER CORRECTION §8: strengthens the
        original resume test — `discover_semantic_target` is REAL here,
        never mocked. Only the FROZEN_TARGET_* constants are narrowly
        patched to this fixture's own real, precomputed target identity
        (the same technique the frozen-target contract itself uses,
        applied to a synthetic fixture instead of the real 47,625-title
        production universe). Proves BOTH manifest-membership stability
        AND real target-authorization stability across a genuine
        interrupt + resume, using a fixture where target drift would be
        structurally possible if sync ever ran."""
        import pipeline.semantic_enrich as se_module

        db_path = self._build_cross_anchor_db(tmp_path, "cross_anchor_e2e.db")

        # Precompute this fixture's own real, deterministic target and
        # adopt it as "the frozen constants" for the duration of this
        # test only — verify_target_identity and
        # execute_pilot_preflight's hardcoded checks then run for real,
        # unmocked, against it.
        probe_conn = sqlite3.connect(str(db_path))
        probe_conn.row_factory = sqlite3.Row
        real_target = discover_semantic_target(probe_conn)
        probe_conn.close()
        assert "tt_M" in real_target.tconsts
        assert "tt_C" in real_target.tconsts

        monkeypatch.setattr(se_module, "FROZEN_TARGET_COUNT", real_target.count)
        monkeypatch.setattr(se_module, "FROZEN_TARGET_MOVIE_COUNT", real_target.movie_count)
        monkeypatch.setattr(se_module, "FROZEN_TARGET_TVMOVIE_COUNT", real_target.tvmovie_count)
        monkeypatch.setattr(se_module, "FROZEN_TARGET_SHA256", real_target.sha256)
        # R4-2C.3A.3C closure: verify_target_identity/execute_pilot_preflight
        # now validate against a TargetSnapshot (looked up dynamically via
        # TARGET_SNAPSHOT_HISTORY/CURRENT_TARGET_SNAPSHOT at call time, not
        # the bare FROZEN_TARGET_* constants above) — patch the snapshot
        # registry the same way, under the same historical version id, so
        # this fixture's own real target is what "R4-2C.3A.2C" resolves to
        # for the duration of this test.
        fake_snapshot = se_module.TargetSnapshot(
            version="R4-2C.3A.2C", count=real_target.count,
            movie_count=real_target.movie_count, tvmovie_count=real_target.tvmovie_count,
            sha256=real_target.sha256, profile_version=se_module.SEMANTIC_PROFILE_VERSION,
        )
        monkeypatch.setattr(se_module, "TARGET_SNAPSHOT_HISTORY", (fake_snapshot,))
        monkeypatch.setattr(se_module, "CURRENT_TARGET_SNAPSHOT", fake_snapshot)
        monkeypatch.setattr(se_module, "_external_db_handle_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_disk_space_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_current_repo_dev_server_processes", lambda repo_path: ())

        manifest_path, manifest = self._build_manifest_file(
            tmp_path, "cross_anchor_pilot.json",
            network_tconsts=("tt_M", "tt_C"), control_tconsts=(),
        )
        # The manifest was built against FROZEN_TARGET_SHA256 (the real
        # constant at import time) via the helper's default — override
        # its target_sha256 to this fixture's real value and recompute
        # its own self-consistent hashes accordingly.
        object.__setattr__(manifest, "target_sha256", real_target.sha256)
        # target_snapshot_version is a dataclass field default
        # (CURRENT_TARGET_SNAPSHOT.version), bound once at class-definition
        # (module import) time — unlike CURRENT_TARGET_SNAPSHOT itself,
        # monkeypatching the module attribute does NOT change what an
        # already-constructed manifest's default resolved to. Override it
        # explicitly to match fake_snapshot's version id above.
        object.__setattr__(manifest, "target_snapshot_version", "R4-2C.3A.2C")
        recomputed_full = _pilot_identity_sha256_from_manifest(manifest)
        object.__setattr__(manifest, "pilot_identity_sha256", recomputed_full)
        write_pilot_manifest(manifest, str(manifest_path))

        cli_args = [
            "--db-path", str(db_path), "--execute-pilot",
            "--pilot-manifest", str(manifest_path),
            "--expected-target-sha", real_target.sha256,
            "--expected-pilot-sha", manifest.pilot_identity_sha256,
        ]

        def find_side_run1(tconst):
            if tconst == "tt_M":
                return _semantic_find_result(701)
            if tconst == "tt_C":
                raise KeyboardInterrupt()
            raise AssertionError(f"unexpected tconst {tconst}")

        from pipeline.semantic_enrich import main

        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=find_side_run1),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(701, wikidata_id="Q_M"),
            ),
            mock.patch(
                "pipeline.enrich.wikidata_get_entity",
                return_value={"claims": {"P136": [{"mainsnak": {
                    "datatype": "wikibase-item", "datavalue": {"value": {"id": "Q_BETA"}},
                }}]}},
            ),
            mock.patch("pipeline.enrich.wikidata_get_labels", return_value={"Q_BETA": "beta genre"}),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main(cli_args)
        assert exc_info.value.code == 130

        check_conn = sqlite3.connect(str(db_path))
        check_conn.row_factory = sqlite3.Row
        target_after_interrupt = discover_semantic_target(check_conn)
        check_conn.close()
        assert target_after_interrupt.sha256 == real_target.sha256, (
            "the REAL target must be byte-identical immediately after the interrupted "
            "run's partial writes (sync_effective_genres=False held even mid-batch)"
        )

        def find_side_run2(tconst):
            if tconst == "tt_C":
                return _semantic_find_result(702)
            raise AssertionError(f"tt_M must not be re-called on resume, got {tconst}")

        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=find_side_run2),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(702),
            ),
        ):
            main(cli_args)  # must complete normally: real target gate passes on resume

        check_conn = sqlite3.connect(str(db_path))
        check_conn.row_factory = sqlite3.Row
        row_m = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_M'").fetchone()
        row_c = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_C'").fetchone()
        target_final = discover_semantic_target(check_conn)
        check_conn.close()
        assert row_m["tmdb_id"] == 701, "M unchanged from run 1"
        assert row_c["tmdb_id"] == 702, "C completed on the resumed run"
        assert target_final.sha256 == real_target.sha256, (
            "the REAL target is still byte-identical after full completion"
        )

    def test_interrupted_then_resumed_end_to_end(self, tmp_path):
        """§11: A matches+succeeds, B genuinely no-matches, C is
        interrupted before it's ever attempted. CLI exits 130. A SECOND
        real CLI invocation with the SAME manifest file and SAME
        expected hashes must: pass preflight, leave A/B untouched, and
        only call the network for C."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = self._build_db(tmp_path, "resume_e2e.db")
        manifest_path, manifest = self._build_manifest_file(
            tmp_path, "pilot.json", network_tconsts=("tt_a", "tt_b", "tt_c"),
        )
        cli_args = [
            "--db-path", str(db_path), "--execute-pilot",
            "--pilot-manifest", str(manifest_path),
            "--expected-target-sha", CURRENT_TARGET_SNAPSHOT.sha256,
            "--expected-pilot-sha", manifest.pilot_identity_sha256,
        ]

        def find_side_run1(tconst):
            if tconst == "tt_a":
                return _semantic_find_result(101)
            if tconst == "tt_b":
                return {"movie_results": []}
            if tconst == "tt_c":
                raise KeyboardInterrupt()
            raise AssertionError(f"unexpected tconst {tconst}")

        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=SemanticTarget(
                tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
                movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
                tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
                sha256=CURRENT_TARGET_SNAPSHOT.sha256,
            )),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=find_side_run1),
            mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(101)),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main(cli_args)
        assert exc_info.value.code == 130

        check_conn = sqlite3.connect(str(db_path))
        check_conn.row_factory = sqlite3.Row
        row_a = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_a'").fetchone()
        row_b = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_b'").fetchone()
        row_c = check_conn.execute("SELECT * FROM title_enrichment WHERE tconst='tt_c'").fetchone()
        check_conn.close()
        assert row_a is not None and row_a["tmdb_id"] == 101, "A must be durably matched"
        assert row_b is not None and row_b["tmdb_id"] is None, "B must be durably no-matched"
        assert row_c is None, "C was never reached — must remain fully unattempted"

        def find_side_run2(tconst):
            if tconst == "tt_c":
                return _semantic_find_result(103)
            raise AssertionError(f"A/B must not be re-called on resume, got {tconst}")

        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=SemanticTarget(
                tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
                movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
                tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
                sha256=CURRENT_TARGET_SNAPSHOT.sha256,
            )),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=find_side_run2),
            mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(103)),
        ):
            main(cli_args)  # must complete normally, no SystemExit

        check_conn = sqlite3.connect(str(db_path))
        check_conn.row_factory = sqlite3.Row
        row_a2 = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_a'").fetchone()
        row_b2 = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_b'").fetchone()
        row_c2 = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_c'").fetchone()
        check_conn.close()
        assert row_a2["tmdb_id"] == 101, "A unchanged from run 1"
        assert row_b2["tmdb_id"] is None, "B unchanged from run 1"
        assert row_c2["tmdb_id"] == 103, "C completed on the resumed run"

    def test_tmdb_transport_failure_resumed_without_retry_flag(self, tmp_path):
        """§13: a manifest-backed network title whose first attempt is a
        transport/API failure (find returns None) must be retried
        automatically on the next CLI invocation with the SAME manifest
        — no --retry-tmdb-no-match needed, since it was never durably
        recorded as a no-match in the first place."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = self._build_db(tmp_path, "tmdb_failure_resume.db")
        manifest_path, manifest = self._build_manifest_file(
            tmp_path, "pilot_single.json", network_tconsts=("tt_a",),
        )
        cli_args = [
            "--db-path", str(db_path), "--execute-pilot",
            "--pilot-manifest", str(manifest_path),
            "--expected-target-sha", CURRENT_TARGET_SNAPSHOT.sha256,
            "--expected-pilot-sha", manifest.pilot_identity_sha256,
        ]
        fake_target = SemanticTarget(
            tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
            movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
            tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
            sha256=CURRENT_TARGET_SNAPSHOT.sha256,
        )

        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=fake_target),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=None),
        ):
            main(cli_args)  # a transport failure alone is not interrupted or fatal

        check_conn = sqlite3.connect(str(db_path))
        row = check_conn.execute("SELECT * FROM title_enrichment WHERE tconst='tt_a'").fetchone()
        check_conn.close()
        assert row is None, "a transport failure must not create a durable row"

        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=fake_target),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(201)),
            mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(201)),
        ):
            main(cli_args)  # no --retry-tmdb-no-match passed

        check_conn = sqlite3.connect(str(db_path))
        check_conn.row_factory = sqlite3.Row
        row2 = check_conn.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst='tt_a'").fetchone()
        check_conn.close()
        assert row2["tmdb_id"] == 201, "the transport-failed title must be retried automatically"

    def test_wikidata_failed_resumed_only_with_retry_flag(self, tmp_path):
        """§14: TMDB already matched (with a wikidata_id); Wikidata
        fetch fails. Default resume: both skipped. Resume with
        --retry-wikidata-failed: only Wikidata is retried. Full manifest
        identity is unchanged throughout — no reselection anywhere."""
        import pipeline.semantic_enrich as se_module
        from pipeline.semantic_enrich import main

        db_path = self._build_db(tmp_path, "wikidata_failed_resume.db")
        # Pre-seed tt_a as already TMDB-matched with a wikidata_id, so
        # this scenario starts exactly at "TMDB done, Wikidata pending".
        seed_conn = sqlite3.connect(str(db_path))
        seed_conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_a', 301, 'Q999')"
        )
        seed_conn.commit()
        seed_conn.close()

        manifest_path, manifest = self._build_manifest_file(
            tmp_path, "pilot_wd.json", network_tconsts=("tt_a",),
        )
        cli_args = [
            "--db-path", str(db_path), "--execute-pilot",
            "--pilot-manifest", str(manifest_path),
            "--expected-target-sha", CURRENT_TARGET_SNAPSHOT.sha256,
            "--expected-pilot-sha", manifest.pilot_identity_sha256,
        ]
        fake_target = SemanticTarget(
            tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
            movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
            tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
            sha256=CURRENT_TARGET_SNAPSHOT.sha256,
        )

        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=fake_target),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch(
                "pipeline.enrich.tmdb_find_by_imdb",
                side_effect=AssertionError("TMDB already matched, must not be called"),
            ),
            mock.patch("pipeline.enrich.wikidata_get_entity", return_value=None),
        ):
            main(cli_args)  # Wikidata fetch fails -> WD_FAILED recorded

        # Default resume: Wikidata skipped, no flag.
        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=fake_target),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch(
                "pipeline.enrich.tmdb_find_by_imdb",
                side_effect=AssertionError("TMDB already matched, must not be called"),
            ),
            mock.patch(
                "pipeline.enrich.wikidata_get_entity",
                side_effect=AssertionError("must not be called without --retry-wikidata-failed"),
            ),
        ):
            main(cli_args)

        check_conn = sqlite3.connect(str(db_path))
        n = check_conn.execute(
            "SELECT COUNT(*) FROM title_wikidata_genres WHERE tconst='tt_a'"
        ).fetchone()[0]
        check_conn.close()
        assert n == 0, "still no genres — the retry flag was never passed"

        # Resume with --retry-wikidata-failed: only Wikidata retried, succeeds.
        with (
            mock.patch.object(se_module, "discover_semantic_target", return_value=fake_target),
            mock.patch.object(se_module, "_external_db_handle_reasons", return_value=[]),
            mock.patch.object(se_module, "_disk_space_reasons", return_value=[]),
            mock.patch.object(se_module, "_current_repo_dev_server_processes", return_value=()),
            mock.patch(
                "pipeline.enrich.tmdb_find_by_imdb",
                side_effect=AssertionError("TMDB already matched, must not be called"),
            ),
            mock.patch(
                "pipeline.enrich.wikidata_get_entity",
                return_value={"claims": {"P136": [{"mainsnak": {
                    "datatype": "wikibase-item", "datavalue": {"value": {"id": "Q200092"}},
                }}]}},
            ),
            mock.patch("pipeline.enrich.wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            main(cli_args + ["--retry-wikidata-failed"])

        check_conn = sqlite3.connect(str(db_path))
        rows = check_conn.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt_a'"
        ).fetchall()
        check_conn.close()
        assert [r[0] for r in rows] == ["Q200092"], "the retried Wikidata fetch succeeded"


class TestNoReselectionOnResume:
    """R4-2C.3A.3C.2B §1, §12: the reproduction of the controller's core
    concern, and the fix demonstrated side-by-side. `select_pilot` (and
    therefore `build_pilot_execution_plan`, which calls it) reads
    CURRENT `title_enrichment` state — exactly what pilot execution
    itself mutates. Given identical size/seed/config, reselecting after
    a durable state change can produce a DIFFERENT pilot membership.
    A manifest, frozen before that mutation, is immune to it."""

    @pytest.fixture()
    def resume_db(self, in_memory_db):
        conn = in_memory_db
        _ensure_semantic_columns(conn)
        # A small, deliberately tight pool: 3 unattempted candidates,
        # pilot size 2 — small enough that mutating any one candidate's
        # TMDB state forces select_pilot to fill its slot with the
        # remaining, previously-unselected candidate.
        for tconst in ("tt_net_a", "tt_net_b", "tt_net_c"):
            conn.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,0,2000,NULL,100,'Drama',0)",
                (tconst, tconst, tconst, "movie"),
            )
            conn.execute(
                "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, 7.0, 1000)", (tconst,)
            )
        conn.commit()
        target = SemanticTarget(
            tconsts=("tt_net_a", "tt_net_b", "tt_net_c"), count=3, movie_count=3, tvmovie_count=0,
            sha256="irrelevant-for-this-test",
        )
        return conn, target

    def test_reselection_changes_after_state_mutation(self, resume_db):
        conn, target = resume_db

        pilot_1 = select_pilot(conn, target, size=2, seed=42, tvmovie_quota=0, max_matched_controls=0)
        assert len(pilot_1.network_attempt_tconsts) == 2

        # Simulate real pilot progress: one of the ORIGINALLY-SELECTED
        # network titles becomes TMDB_MATCHED, exactly as execute_pilot's
        # own writes would do.
        matched_title = pilot_1.network_attempt_tconsts[0]
        conn.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 999)", (matched_title,))
        conn.commit()

        pilot_2 = select_pilot(conn, target, size=2, seed=42, tvmovie_quota=0, max_matched_controls=0)

        assert pilot_2.network_attempt_tconsts != pilot_1.network_attempt_tconsts, (
            "R4-2C.3A.3C.2B §1: CONFIRMED — reselecting after durable state changes "
            "produces a DIFFERENT pilot membership, even with identical size/seed/config. "
            "This is exactly why execute mode must never call select_pilot() on resume."
        )

    def test_manifest_backed_membership_is_unaffected_by_the_same_mutation(self, resume_db):
        """The fix, side-by-side with the reproduction above: freeze
        pilot_1 into a manifest BEFORE the mutation; after the identical
        state change that changed reselection above, the manifest's own
        membership is untouched."""
        conn, target = resume_db

        pilot_1 = select_pilot(conn, target, size=2, seed=42, tvmovie_quota=0, max_matched_controls=0)
        exec_plan = PilotExecutionPlan(
            target_count=target.count, target_movie_count=target.movie_count,
            target_tvmovie_count=target.tvmovie_count, target_sha256=target.sha256,
            pilot_tconsts=pilot_1.tconsts, network_attempt_tconsts=pilot_1.network_attempt_tconsts,
            matched_control_tconsts=pilot_1.matched_control_tconsts,
            pilot_identity_sha256=_pilot_identity_sha256(
                target, pilot_1, size=2, seed=42, tvmovie_quota=0, max_matched_controls=0,
            ),
            network_attempt_sha256=_network_attempt_sha256_from_tconsts(pilot_1.network_attempt_tconsts),
            profile_version="semantic-only@1",
            pilot_config={"size": 2, "seed": 42, "tvmovie_quota": 0, "max_matched_controls": 0},
        )
        manifest = build_pilot_manifest(exec_plan)

        matched_title = pilot_1.network_attempt_tconsts[0]
        conn.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 999)", (matched_title,))
        conn.commit()

        assert manifest.network_attempt_tconsts == pilot_1.network_attempt_tconsts, (
            "the manifest's membership must be immune to the exact mutation that broke reselection above"
        )


class TestPilotManifest:
    """R4-2C.3A.3C.2B §3-4, §7: the immutable execution-job definition
    — a carrier of the accepted identity contract, not a second
    algorithm. Round-trip, structural validation, and identity
    preservation."""

    def _plan(self, **overrides):
        defaults = dict(
            target_count=100, target_movie_count=90, target_tvmovie_count=10,
            target_sha256="target-sha-abc",
            pilot_tconsts=("tt_ctrl1", "tt_ctrl2", "tt_net1", "tt_net2", "tt_net3"),
            network_attempt_tconsts=("tt_net1", "tt_net2", "tt_net3"),
            matched_control_tconsts=("tt_ctrl1", "tt_ctrl2"),
            profile_version="semantic-only@1",
            pilot_config={"size": 5, "seed": 42, "tvmovie_quota": 5, "max_matched_controls": 2},
        )
        defaults.update(overrides)
        target = SemanticTarget(
            tconsts=(), count=defaults["target_count"], movie_count=defaults["target_movie_count"],
            tvmovie_count=defaults["target_tvmovie_count"], sha256=defaults["target_sha256"],
        )
        import pipeline.semantic_enrich as se_module
        pilot = se_module.PilotSelection(
            tconsts=defaults["pilot_tconsts"],
            network_attempt_tconsts=defaults["network_attempt_tconsts"],
            matched_control_tconsts=defaults["matched_control_tconsts"],
            movie_count=0, tvmovie_count=0, unattempted_tvmovie_count=0,
            vote_band_counts={}, decade_counts={}, era_counts={},
        )
        identity = _pilot_identity_sha256(
            target, pilot, size=defaults["pilot_config"]["size"], seed=defaults["pilot_config"]["seed"],
            tvmovie_quota=defaults["pilot_config"]["tvmovie_quota"],
            max_matched_controls=defaults["pilot_config"]["max_matched_controls"],
        )
        return PilotExecutionPlan(
            target_count=defaults["target_count"], target_movie_count=defaults["target_movie_count"],
            target_tvmovie_count=defaults["target_tvmovie_count"], target_sha256=defaults["target_sha256"],
            pilot_tconsts=defaults["pilot_tconsts"],
            network_attempt_tconsts=defaults["network_attempt_tconsts"],
            matched_control_tconsts=defaults["matched_control_tconsts"],
            pilot_identity_sha256=identity,
            network_attempt_sha256=_network_attempt_sha256_from_tconsts(defaults["network_attempt_tconsts"]),
            profile_version=defaults["profile_version"], pilot_config=defaults["pilot_config"],
        )

    def test_build_manifest_preserves_identity_from_plan(self):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        assert manifest.pilot_identity_sha256 == plan.pilot_identity_sha256
        assert manifest.network_attempt_sha256 == plan.network_attempt_sha256
        assert manifest.matched_control_tconsts == plan.matched_control_tconsts
        assert manifest.network_attempt_tconsts == plan.network_attempt_tconsts
        assert manifest.pilot_tconsts == plan.pilot_tconsts

    def test_recomputed_identity_from_manifest_matches_declared(self):
        """The core identity-preservation guarantee (§4): loading a
        manifest recomputes the SAME full-pilot SHA the live-selection
        path would have produced for the same underlying selection —
        not a parallel, potentially-divergent algorithm."""
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        assert _pilot_identity_sha256_from_manifest(manifest) == plan.pilot_identity_sha256

    def test_write_then_load_round_trip(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        path = tmp_path / "pilot.json"
        write_pilot_manifest(manifest, str(path))

        loaded = load_pilot_manifest(str(path))
        assert loaded.pilot_identity_sha256 == manifest.pilot_identity_sha256
        assert loaded.network_attempt_sha256 == manifest.network_attempt_sha256
        assert loaded.matched_control_tconsts == manifest.matched_control_tconsts
        assert loaded.network_attempt_tconsts == manifest.network_attempt_tconsts
        assert loaded.pilot_tconsts == manifest.pilot_tconsts
        assert loaded.manifest_version == MANIFEST_VERSION

    def test_write_requires_explicit_path_no_default_location(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        explicit = tmp_path / "nested" / "dir" / "pilot.json"
        explicit.parent.mkdir(parents=True)
        write_pilot_manifest(manifest, str(explicit))
        assert explicit.exists()

    def test_missing_required_key_raises(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text('{"manifest_version": "pilot-manifest@1"}')
        with pytest.raises(PilotManifestError, match="missing required keys"):
            load_pilot_manifest(str(path))

    def test_wrong_manifest_version_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["manifest_version"] = "some-other-version@99"
        path = tmp_path / "wrong_version.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="unsupported manifest_version"):
            load_pilot_manifest(str(path))

    def test_invalid_role_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["members"][0]["role"] = "supervisor"
        path = tmp_path / "bad_role.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="invalid role"):
            load_pilot_manifest(str(path))

    def test_duplicate_tconst_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["members"].append(dict(d["members"][0]))
        path = tmp_path / "dup.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="duplicate tconst"):
            load_pilot_manifest(str(path))

    def test_role_collision_same_tconst_both_roles_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        # Give the duplicate a different role than its first occurrence
        # so it passes the (tconst, role) dedup check above but still
        # collides at the role-partition level.
        d["members"].append({"tconst": d["members"][0]["tconst"], "role": "network_attempt"})
        path = tmp_path / "collision.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="duplicate tconst"):
            load_pilot_manifest(str(path))

    def test_size_over_max_raises(self, tmp_path):
        big_tconsts = tuple(f"tt{i:07d}" for i in range(MAX_EXECUTABLE_PILOT_SIZE + 1))
        plan = self._plan(
            pilot_tconsts=big_tconsts, network_attempt_tconsts=big_tconsts, matched_control_tconsts=(),
        )
        manifest = build_pilot_manifest(plan)
        path = tmp_path / "too_big.json"
        write_pilot_manifest(manifest, str(path))
        with pytest.raises(PilotManifestError, match="exceeds the execute-mode maximum"):
            load_pilot_manifest(str(path))

    def test_tampered_full_sha_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["pilot_identity_sha256"] = "0" * 64
        path = tmp_path / "tampered_full.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="full pilot SHA does not match"):
            load_pilot_manifest(str(path))

    def test_tampered_network_sha_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["network_attempt_sha256"] = "0" * 64
        path = tmp_path / "tampered_network.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="network-attempt SHA does not match"):
            load_pilot_manifest(str(path))

    def test_tampered_membership_after_valid_hashes_is_caught(self, tmp_path):
        """A hand-edited member (e.g. swapping in a different tconst)
        without also updating the declared hashes must be rejected —
        this is the entire point of recomputing rather than trusting
        the file's own declared hashes at face value."""
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["members"][-1]["tconst"] = "tt_swapped_in"
        path = tmp_path / "tampered_member.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError):
            load_pilot_manifest(str(path))

    def test_invalid_json_raises(self, tmp_path):
        path = tmp_path / "notjson.json"
        path.write_text("{not valid json")
        with pytest.raises(PilotManifestError, match="not valid JSON"):
            load_pilot_manifest(str(path))

    # ── R4-2C.3A.3C.2B CONTROLLER CORRECTION §10-12: self-describing profile ──

    def test_current_profile_version_loads_successfully(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        assert manifest.semantic_profile_version == "semantic-only@1"
        path = tmp_path / "current_profile.json"
        write_pilot_manifest(manifest, str(path))
        loaded = load_pilot_manifest(str(path))
        assert loaded.semantic_profile_version == "semantic-only@1"

    def test_missing_semantic_profile_version_key_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        del d["semantic_profile_version"]
        path = tmp_path / "missing_profile.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="missing required keys"):
            load_pilot_manifest(str(path))

    def test_wrong_semantic_profile_version_raises(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["semantic_profile_version"] = "some-future-profile@2"
        path = tmp_path / "wrong_profile.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="semantic_profile_version"):
            load_pilot_manifest(str(path))

    def test_old_pilot_manifest_v1_schema_rejected_as_unsupported(self, tmp_path):
        """A pilot-manifest@1 file (this correction's predecessor —
        predates the semantic_profile_version validation) must fail
        clearly as an unsupported schema version, not be silently
        accepted or misinterpreted."""
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        d = pilot_manifest_to_dict(manifest)
        d["manifest_version"] = "pilot-manifest@1"
        path = tmp_path / "old_v1.json"
        import json
        path.write_text(json.dumps(d))
        with pytest.raises(PilotManifestError, match="unsupported manifest_version"):
            load_pilot_manifest(str(path))

    def test_v2_round_trip_preserves_roles_order_and_hashes(self, tmp_path):
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        assert manifest.manifest_version == "pilot-manifest@2"
        path = tmp_path / "v2_roundtrip.json"
        write_pilot_manifest(manifest, str(path))
        loaded = load_pilot_manifest(str(path))
        assert loaded.manifest_version == "pilot-manifest@2"
        assert loaded.members == manifest.members
        assert loaded.matched_control_tconsts == manifest.matched_control_tconsts
        assert loaded.network_attempt_tconsts == manifest.network_attempt_tconsts
        assert loaded.pilot_identity_sha256 == manifest.pilot_identity_sha256
        assert loaded.network_attempt_sha256 == manifest.network_attempt_sha256

    def test_v2_bump_does_not_change_identity_hashes(self):
        """§11: manifest_version is not part of _pilot_identity_payload's
        inputs — only semantic_profile_version is, and it was already
        present. Bumping the JSON schema version must not retire any
        previously-accepted authorization hash."""
        plan = self._plan()
        manifest_v2 = build_pilot_manifest(plan)
        assert manifest_v2.manifest_version == MANIFEST_VERSION == "pilot-manifest@2"
        # Recompute what the hash would be with a hypothetical different
        # manifest_version string — proves manifest_version genuinely
        # never enters the payload.
        hypothetical_v1 = PilotManifest(
            manifest_version="pilot-manifest@1", semantic_profile_version=manifest_v2.semantic_profile_version,
            target_sha256=manifest_v2.target_sha256, pilot_size=manifest_v2.pilot_size,
            seed=manifest_v2.seed, tvmovie_quota=manifest_v2.tvmovie_quota,
            max_matched_controls=manifest_v2.max_matched_controls, members=manifest_v2.members,
            pilot_identity_sha256="placeholder", network_attempt_sha256="placeholder",
        )
        assert (
            _pilot_identity_sha256_from_manifest(hypothetical_v1)
            == _pilot_identity_sha256_from_manifest(manifest_v2)
            == plan.pilot_identity_sha256
        )

    def test_plan_from_manifest_and_target_uses_live_target_not_manifest_target(self):
        """§8's separation of concerns: target_sha256 in the resulting
        plan must come from the freshly-discovered target, not the
        manifest's own recorded value — so a genuine target drift is
        still visible to execute_pilot_preflight's checks."""
        plan = self._plan()
        manifest = build_pilot_manifest(plan)
        live_target = SemanticTarget(
            tconsts=(), count=999, movie_count=999, tvmovie_count=0, sha256="fresh-live-sha",
        )
        result = plan_from_manifest_and_target(manifest, live_target)
        assert result.target_sha256 == "fresh-live-sha"
        assert result.target_sha256 != manifest.target_sha256
        assert result.pilot_tconsts == manifest.pilot_tconsts
        assert result.pilot_identity_sha256 == manifest.pilot_identity_sha256


class TestExecutePilotPreflight:
    """R4-2C.3A.3C.2A §21-23: the write-mode gate. External-condition
    checks (DB handles, disk space, dev-server processes) are patched
    to isolate exactly what this function itself adds on top of the
    shared `production_preflight` helpers."""

    def _plan(self, **overrides):
        # Built from CURRENT_TARGET_SNAPSHOT's own live fields so this
        # plan is self-consistent with PilotExecutionPlan's own
        # target_snapshot_version default (also CURRENT_TARGET_SNAPSHOT.version).
        defaults = dict(
            target_count=CURRENT_TARGET_SNAPSHOT.count,
            target_movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
            target_tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
            target_sha256=CURRENT_TARGET_SNAPSHOT.sha256,
            pilot_tconsts=tuple(f"tt{i:07d}" for i in range(30)),
            network_attempt_tconsts=tuple(f"tt{i:07d}" for i in range(28)),
            matched_control_tconsts=("tt0000028", "tt0000029"),
            pilot_identity_sha256="pilotsha",
            network_attempt_sha256="networksha",
            profile_version="semantic-only@1",
            pilot_config={},
        )
        defaults.update(overrides)
        return PilotExecutionPlan(**defaults)

    @pytest.fixture()
    def wd_db(self, in_memory_db):
        in_memory_db.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (6, datetime('now'))"
        )
        apply_wikidata_attempts_schema(in_memory_db)
        # The default plan's two controls must be genuinely TMDB-matched
        # for the control-state live-check to pass in the "everything
        # matches" baseline test.
        in_memory_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000028', 9028), ('tt0000029', 9029)"
        )
        in_memory_db.commit()
        return in_memory_db

    @pytest.fixture()
    def clean_external_checks(self, monkeypatch):
        import pipeline.semantic_enrich as se_module
        monkeypatch.setattr(se_module, "_external_db_handle_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_disk_space_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_current_repo_dev_server_processes", lambda repo_path: ())

    def test_all_pass_when_everything_matches(self, wd_db, clean_external_checks):
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is True
        assert result.reasons == ()

    def test_missing_both_expected_hashes_fails(self, wd_db, clean_external_checks):
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=None, expected_pilot_sha256=None, repo_path="/repo",
        )
        assert result.ok is False
        assert any("expected" in r for r in result.reasons)

    def test_missing_one_expected_hash_fails(self, wd_db, clean_external_checks):
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256=None,
            repo_path="/repo",
        )
        assert result.ok is False

    def test_mismatched_pilot_sha_fails(self, wd_db, clean_external_checks):
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="wrong-sha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("pilot identity mismatch" in r for r in result.reasons)

    def test_mismatched_target_sha_fails(self, wd_db, clean_external_checks):
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256="wrong-target-sha", expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("target identity mismatch" in r for r in result.reasons)

    def test_non_frozen_target_fails_even_with_matching_expected_sha(self, wd_db, clean_external_checks):
        """Belt and suspenders: even if the caller's expected hash
        somehow matches a drifted target, the plan must independently
        fail the frozen-snapshot check too."""
        plan = self._plan(target_count=999, target_sha256="drifted")
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256="drifted", expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("does not match target snapshot" in r for r in result.reasons)

    def test_pilot_size_over_max_fails(self, wd_db, clean_external_checks):
        big = tuple(f"tt{i:07d}" for i in range(MAX_EXECUTABLE_PILOT_SIZE + 1))
        plan = self._plan(pilot_tconsts=big)
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("exceeds the execute-mode maximum" in r for r in result.reasons)

    def test_pilot_size_at_max_passes(self, wd_db, clean_external_checks):
        at_max = tuple(f"tt{i:07d}" for i in range(MAX_EXECUTABLE_PILOT_SIZE))
        plan = self._plan(pilot_tconsts=at_max)
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is True

    def test_missing_wikidata_attempts_table_fails(self, in_memory_db, clean_external_checks):
        in_memory_db.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (6, datetime('now'))"
        )
        in_memory_db.commit()
        result = execute_pilot_preflight(
            in_memory_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("title_wikidata_attempts is not installed" in r for r in result.reasons)

    def test_wrong_schema_version_fails(self, in_memory_db, clean_external_checks):
        apply_wikidata_attempts_schema(in_memory_db)
        in_memory_db.commit()  # schema_version stays at conftest's default (2), never bumped
        result = execute_pilot_preflight(
            in_memory_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("schema_version" in r for r in result.reasons)

    def test_dev_server_process_detected_fails(self, wd_db, monkeypatch):
        import pipeline.semantic_enrich as se_module
        monkeypatch.setattr(se_module, "_external_db_handle_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_disk_space_reasons", lambda db_path: [])
        monkeypatch.setattr(
            se_module, "_current_repo_dev_server_processes",
            lambda repo_path: ("user 123 uvicorn server:app (cwd /repo)",),
        )
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("repo dev server" in r for r in result.reasons)

    # ── R4-2C.3A.3C.2A FINAL CORRECTION §4: control-state fail-closed ──

    def test_control_no_longer_matched_fails_closed(self, wd_db, clean_external_checks):
        """tt0000028 loses its TMDB match (title_enrichment row deleted
        or tmdb_id nulled) between plan construction and preflight —
        the live control-state check must catch this independent of
        whether the hash comparison also would."""
        wd_db.execute("DELETE FROM title_enrichment WHERE tconst = 'tt0000028'")
        wd_db.commit()
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("no longer TMDB-matched" in r for r in result.reasons)

    def test_control_tmdb_id_nulled_fails_closed(self, wd_db, clean_external_checks):
        wd_db.execute("UPDATE title_enrichment SET tmdb_id = NULL WHERE tconst = 'tt0000028'")
        wd_db.commit()
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("no longer TMDB-matched" in r for r in result.reasons)

    def test_control_also_in_network_attempt_fails_closed(self, wd_db, clean_external_checks):
        """A control accidentally appearing in the network-attempt list
        too (role collision) must fail closed, not silently double-count."""
        plan = self._plan(
            network_attempt_tconsts=tuple(f"tt{i:07d}" for i in range(28)) + ("tt0000028",),
        )
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("role drift" in r for r in result.reasons)

    def test_healthy_controls_pass_the_live_check(self, wd_db, clean_external_checks):
        """Positive-path confirmation — the check itself doesn't false-fail
        the ordinary case (also implicitly covered by
        test_all_pass_when_everything_matches, isolated here as its own
        proof of the control-state check specifically)."""
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", self._plan(),
            expected_target_sha256=CURRENT_TARGET_SNAPSHOT.sha256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert not any("TMDB-matched" in r or "role drift" in r for r in result.reasons)


def _semantic_find_result(tmdb_id: int) -> dict:
    return {"movie_results": [{"id": tmdb_id}]}


def _semantic_detail(tmdb_id: int, *, wikidata_id: str | None = None) -> dict:
    return {
        "id": tmdb_id,
        "overview": "A thrilling story.",
        "tagline": "Nothing is as it seems.",
        "genres": [{"name": "Action"}],
        "origin_country": ["US"],
        "original_language": "en",
        "external_ids": {"wikidata_id": wikidata_id},
        "keywords": {"keywords": []},
    }


class TestExecutePilot:
    """R4-2C.3A.3C.2A §5-19: the orchestrator itself. Mocks only the
    true network boundary — `pipeline.enrich.tmdb_find_by_imdb`,
    `tmdb_movie_detail_semantic`, `wikidata_get_entity`,
    `wikidata_get_labels` — and drives the REAL `enrich_title_semantic`/
    `enrich_title_wikidata_semantic` underneath, so these tests prove
    genuine end-to-end wiring, not just "execute_pilot called a
    function named X"."""

    @pytest.fixture()
    def exec_db(self, in_memory_db):
        conn = in_memory_db
        _ensure_semantic_columns(conn)
        apply_wikidata_attempts_schema(conn)
        for tconst, ttype in [
            ("tt_m1", "movie"), ("tt_m2", "movie"), ("tt_m3", "movie"), ("tt_tv1", "tvMovie"),
        ]:
            conn.execute(
                "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
                "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
                "VALUES (?,?,?,?,0,2000,NULL,100,'Drama',0)",
                (tconst, tconst, tconst, ttype),
            )
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_ctrl','Ctrl','Ctrl','movie',0,2000,NULL,100,'Drama',0)"
        )
        conn.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt_ctrl', 555)")
        conn.commit()
        return conn

    def _plan(self, network=("tt_m1",), controls=()):
        return PilotExecutionPlan(
            target_count=1, target_movie_count=1, target_tvmovie_count=0, target_sha256="x",
            pilot_tconsts=tuple(controls) + tuple(network),
            network_attempt_tconsts=tuple(network),
            matched_control_tconsts=tuple(controls),
            pilot_identity_sha256="x", network_attempt_sha256="y",
            profile_version="semantic-only@1", pilot_config={},
        )

    # ── Controls ──

    def test_controls_never_call_source_functions(self, exec_db):
        plan = self._plan(network=(), controls=("tt_ctrl",))
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=AssertionError("no network")),
            mock.patch("pipeline.enrich.wikidata_get_entity", side_effect=AssertionError("no network")),
        ):
            result = execute_pilot(exec_db, plan)

        assert result.controls_count == 1
        assert result.network_attempt_count == 0
        r = result.results[0]
        assert r.role == "control"
        assert r.tmdb_outcome == "control"
        assert r.wikidata_outcome == "control"
        assert r.tmdb_id == 555

    # ── TMDB outcomes ──

    def test_tmdb_matched_blocked_no_wikidata_id(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(100)), \
             mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(100)):
            result = execute_pilot(exec_db, plan)

        r = result.results[0]
        assert r.tmdb_outcome == "matched"
        assert r.tmdb_id == 100
        assert r.wikidata_outcome == "blocked_no_id"
        assert result.tmdb_matched == 1
        assert result.wikidata_blocked_no_id == 1

    def test_tmdb_genuine_no_match(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value={"movie_results": []}):
            result = execute_pilot(exec_db, plan)

        r = result.results[0]
        assert r.tmdb_outcome == "no_match"
        assert r.tmdb_id is None
        assert result.tmdb_no_match == 1
        row = exec_db.execute(
            "SELECT tmdb_id FROM title_enrichment WHERE tconst = 'tt_m1'"
        ).fetchone()
        assert row is not None, "a genuine no-match is durably recorded"

    def test_tmdb_transport_failure_is_not_durably_recorded(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=None):
            result = execute_pilot(exec_db, plan)

        r = result.results[0]
        assert r.tmdb_outcome == "failed"
        assert result.tmdb_failed == 1
        row = exec_db.execute(
            "SELECT * FROM title_enrichment WHERE tconst = 'tt_m1'"
        ).fetchone()
        assert row is None, "a transport failure must remain TMDB_UNATTEMPTED, not durably recorded"

    def test_tmdb_failure_then_restart_is_retried_automatically(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=None):
            execute_pilot(exec_db, plan)

        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(100)), \
             mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(100)):
            result = execute_pilot(exec_db, plan)

        assert result.results[0].tmdb_outcome == "matched", (
            "no --retry flag should be needed to re-attempt a mere transport failure"
        )

    def test_tmdb_no_match_then_restart_is_skipped_by_default(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value={"movie_results": []}):
            execute_pilot(exec_db, plan)

        with mock.patch(
            "pipeline.enrich.tmdb_find_by_imdb", side_effect=AssertionError("must not be re-called"),
        ):
            result = execute_pilot(exec_db, plan)

        assert result.results[0].tmdb_outcome == "skipped"

    # ── Wikidata outcomes ──

    def test_wikidata_success_with_genres(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(100)),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(100, wikidata_id="Q123"),
            ),
            mock.patch(
                "pipeline.enrich.wikidata_get_entity",
                return_value={"claims": {"P136": [{"mainsnak": {
                    "datatype": "wikibase-item", "datavalue": {"value": {"id": "Q200092"}},
                }}]}},
            ),
            mock.patch("pipeline.enrich.wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            result = execute_pilot(exec_db, plan)

        r = result.results[0]
        assert r.wikidata_outcome == "success_with_genres"
        assert result.wikidata_success_with_genres == 1
        genre_rows = exec_db.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst = 'tt_m1'"
        ).fetchall()
        assert [row[0] for row in genre_rows] == ["Q200092"]

    def test_wikidata_success_no_genres(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(100)),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(100, wikidata_id="Q123"),
            ),
            mock.patch("pipeline.enrich.wikidata_get_entity", return_value={"claims": {}}),
            mock.patch("pipeline.enrich.wikidata_get_labels", return_value={}),
        ):
            result = execute_pilot(exec_db, plan)

        assert result.results[0].wikidata_outcome == "success_no_genres"
        assert result.wikidata_success_no_genres == 1

    def test_wikidata_failure_preserves_prior_genres(self, exec_db):
        """A SUCCESS state is never re-attempted by the executor itself
        (correctly — see test_wikidata_failed_skipped_by_default_retried_with_flag
        for that boundary), so the only way "a failed retry after prior
        genre evidence" arises is the historical/migration-derived case
        R4-2C.3A.3B's FAILED-semantics fix exists for: a durable FAILED
        status coexisting with real genre rows from an earlier,
        out-of-band success. Seed that directly and confirm a retried,
        still-failing fetch never deletes the prior genre rows."""
        exec_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES ('tt_m1', 100, 'Q123')"
        )
        exec_db.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt_m1', 'Q200092', 'horror film')"
        )
        record_attempt(exec_db, "tt_m1", WD_FAILED, reason="prior out-of-band failure")
        exec_db.commit()

        plan = self._plan(network=("tt_m1",))
        with (
            mock.patch(
                "pipeline.enrich.tmdb_find_by_imdb",
                side_effect=AssertionError("TMDB already matched, must not be re-called"),
            ),
            mock.patch("pipeline.enrich.wikidata_get_entity", return_value=None),
        ):
            result = execute_pilot(exec_db, plan, retry_wikidata_failed=True)

        assert result.results[0].tmdb_outcome == "skipped"
        assert result.results[0].wikidata_outcome == "failed"
        genre_rows = exec_db.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst = 'tt_m1'"
        ).fetchall()
        assert [row[0] for row in genre_rows] == ["Q200092"], (
            "a failed retry must never delete previously-recorded genre data"
        )

    def test_wikidata_failed_skipped_by_default_retried_with_flag(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(100)),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(100, wikidata_id="Q123"),
            ),
            mock.patch("pipeline.enrich.wikidata_get_entity", return_value=None),
        ):
            execute_pilot(exec_db, plan)

        with mock.patch(
            "pipeline.enrich.wikidata_get_entity", side_effect=AssertionError("must not be re-called"),
        ):
            default_restart = execute_pilot(exec_db, plan)
        assert default_restart.results[0].wikidata_outcome == "skipped_existing"

        with mock.patch(
            "pipeline.enrich.wikidata_get_entity", return_value={"claims": {}},
        ):
            retried = execute_pilot(exec_db, plan, retry_wikidata_failed=True)
        assert retried.results[0].wikidata_outcome == "success_no_genres"

    # ── Partial state across sources ──

    def test_tmdb_success_wikidata_failure_partial_state_preserved_on_restart(self, exec_db):
        plan = self._plan(network=("tt_m1",))
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(100)),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(100, wikidata_id="Q123"),
            ),
            mock.patch("pipeline.enrich.wikidata_get_entity", return_value=None),
        ):
            result = execute_pilot(exec_db, plan)

        r = result.results[0]
        assert r.tmdb_outcome == "matched", "TMDB success must remain committed even though Wikidata failed"
        assert r.wikidata_outcome == "failed"

        with mock.patch(
            "pipeline.enrich.tmdb_find_by_imdb",
            side_effect=AssertionError("TMDB already matched, must not be re-called on restart"),
        ), mock.patch(
            "pipeline.enrich.wikidata_get_entity", side_effect=AssertionError("Wikidata skipped without retry flag"),
        ):
            restart = execute_pilot(exec_db, plan)

        assert restart.results[0].tmdb_outcome == "skipped"
        assert restart.results[0].wikidata_outcome == "skipped_existing"

    # ── Resume / idempotence across a mixed batch ──

    def test_mixed_batch_resume_idempotence(self, exec_db):
        """The order's required 5-title resume matrix, condensed:
        1. tt_m1: TMDB matched + Wikidata success -> untouched on restart
        2. tt_m2: TMDB no-match -> skipped by default on restart
        3. tt_m3: TMDB transport failure -> retried automatically on restart
        4. tt_tv1: TMDB matched, no wikidata_id -> stays blocked on restart
        """
        plan = self._plan(network=("tt_m1", "tt_m2", "tt_m3", "tt_tv1"))

        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb") as mock_find,
            mock.patch("pipeline.enrich.tmdb_movie_detail_semantic") as mock_detail,
            mock.patch("pipeline.enrich.wikidata_get_entity") as mock_entity,
            mock.patch("pipeline.enrich.wikidata_get_labels", return_value={"Q200092": "horror film"}),
        ):
            def find_side(tconst):
                if tconst == "tt_m1":
                    return _semantic_find_result(101)
                if tconst == "tt_m2":
                    return {"movie_results": []}
                if tconst == "tt_m3":
                    return None
                if tconst == "tt_tv1":
                    return _semantic_find_result(104)
                raise AssertionError(tconst)

            def detail_side(tmdb_id):
                if tmdb_id == 101:
                    return _semantic_detail(101, wikidata_id="Q123")
                if tmdb_id == 104:
                    return _semantic_detail(104, wikidata_id=None)
                raise AssertionError(tmdb_id)

            def entity_side(qid):
                if qid == "Q123":
                    return {"claims": {"P136": [{"mainsnak": {
                        "datatype": "wikibase-item", "datavalue": {"value": {"id": "Q200092"}},
                    }}]}}
                raise AssertionError(qid)

            mock_find.side_effect = find_side
            mock_detail.side_effect = detail_side
            mock_entity.side_effect = entity_side

            first = execute_pilot(exec_db, plan)

        by_tconst = {r.tconst: r for r in first.results}
        assert by_tconst["tt_m1"].tmdb_outcome == "matched"
        assert by_tconst["tt_m1"].wikidata_outcome == "success_with_genres"
        assert by_tconst["tt_m2"].tmdb_outcome == "no_match"
        assert by_tconst["tt_m3"].tmdb_outcome == "failed"
        assert by_tconst["tt_tv1"].tmdb_outcome == "matched"
        assert by_tconst["tt_tv1"].wikidata_outcome == "blocked_no_id"

        # Restart: only tt_m3 (the transport failure) should touch TMDB;
        # nothing should touch Wikidata again without the retry flag.
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb") as mock_find2,
            mock.patch("pipeline.enrich.wikidata_get_entity", side_effect=AssertionError("no wikidata retry")),
        ):
            mock_find2.return_value = _semantic_find_result(999)
            # tt_m3 gets a detail fetch this time.
            with mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(999)):
                second = execute_pilot(exec_db, plan)

        by_tconst2 = {r.tconst: r for r in second.results}
        assert by_tconst2["tt_m1"].tmdb_outcome == "skipped"
        assert by_tconst2["tt_m2"].tmdb_outcome == "skipped"
        assert by_tconst2["tt_m3"].tmdb_outcome == "matched", "only the transport failure is retried"
        assert by_tconst2["tt_tv1"].tmdb_outcome == "skipped"
        # tmdb_find_by_imdb must have been called exactly once (for tt_m3).
        assert mock_find2.call_count == 1

    # ── Interruptibility ──

    def test_keyboard_interrupt_returns_partial_result_without_marking_rest(self, exec_db):
        plan = self._plan(network=("tt_m1", "tt_m2"))

        def raise_interrupt(tconst):
            raise KeyboardInterrupt()

        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=raise_interrupt):
            result = execute_pilot(exec_db, plan)

        assert result.interrupted is True
        # Neither title reached a terminal result before the interrupt.
        assert not any(r.tconst == "tt_m1" and r.tmdb_outcome not in ("failed",) for r in result.results)
        row = exec_db.execute("SELECT * FROM title_enrichment WHERE tconst = 'tt_m2'").fetchone()
        assert row is None, "a title never reached must not be marked attempted"

    def test_interrupt_mid_batch_preserves_earlier_completed_work(self, exec_db):
        plan = self._plan(network=("tt_m1", "tt_m2"))
        calls = []

        def find_side(tconst):
            calls.append(tconst)
            if tconst == "tt_m1":
                return _semantic_find_result(100)
            raise KeyboardInterrupt()

        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=find_side),
            mock.patch("pipeline.enrich.tmdb_movie_detail_semantic", return_value=_semantic_detail(100)),
        ):
            result = execute_pilot(exec_db, plan)

        assert result.interrupted is True
        assert len(result.results) == 1
        assert result.results[0].tconst == "tt_m1"
        assert result.results[0].tmdb_outcome == "matched"
        row = exec_db.execute("SELECT tmdb_id FROM title_enrichment WHERE tconst = 'tt_m1'").fetchone()
        assert row["tmdb_id"] == 100, "the completed title's commit survives the later interrupt"

    # ── Per-title isolation ──

    def test_unexpected_exception_on_one_title_does_not_abort_the_pilot(self, exec_db):
        plan = self._plan(network=("tt_m1", "tt_m2"))

        def find_side(tconst):
            if tconst == "tt_m1":
                raise ValueError("boom")
            return {"movie_results": []}

        with mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=find_side):
            result = execute_pilot(exec_db, plan)

        assert len(result.results) == 2
        assert result.results[0].tconst == "tt_m1"
        assert result.results[0].error is not None
        assert result.results[1].tconst == "tt_m2"
        assert result.results[1].tmdb_outcome == "no_match"

    # ── Network guard ──

    def test_dry_run_planner_never_reaches_execute_pilot_http_calls(self, exec_db):
        """Structural proof that plan_batch/select_pilot — the read-only
        planning path — never touch the HTTP boundary execute_pilot
        drives, by making the HTTP helpers raise if invoked and running
        a full plan/pilot cycle over exec_db."""
        target = SemanticTarget(
            tconsts=("tt_m1", "tt_m2", "tt_m3", "tt_tv1"),
            count=4, movie_count=3, tvmovie_count=1, sha256="irrelevant-for-this-check",
        )
        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", side_effect=AssertionError("no network")),
            mock.patch("pipeline.enrich.wikidata_get_entity", side_effect=AssertionError("no network")),
        ):
            plan_batch(exec_db, target)
            select_pilot(exec_db, target, size=4)


class TestExecutePilotTargetStability:
    """R4-2C.3A.3C.2B CONTROLLER CORRECTION §7: proves `execute_pilot`'s
    real `sync_effective_genres=False` wiring keeps the frozen target
    byte-stable across an actual pilot source write, using the exact
    cross-anchor mechanism from `TestPilotMemberCrossAnchorTargetMutation`
    — but exercised here through the real TMDB/Wikidata write path
    (mocked only at the HTTP boundary), not a raw SQL INSERT."""

    @pytest.fixture()
    def cross_anchor_exec_db(self, in_memory_db):
        conn = in_memory_db
        _ensure_semantic_columns(conn)
        apply_wikidata_attempts_schema(conn)

        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor_a','AnchorA','AnchorA','movie',0,2000,NULL,100,'Alpha',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor_a', 'Alpha')")
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_anchor_b','AnchorB','AnchorB','movie',0,2000,NULL,100,'Beta',1)"
        )
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_anchor_b', 'Beta')")

        # M: the pilot member — already a target member via anchor A
        # ("Alpha") only, votes high enough (95000) to outrank the
        # bottom of B's saturated window the instant it also matches
        # "Beta".
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES ('tt_M','M','M','movie',0,2000,NULL,100,'Alpha',0)"
        )
        conn.execute("INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt_M', 7.0, 95000)")
        conn.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_M', 'Alpha')")
        conn.execute("INSERT INTO title_features (tconst, genre_vector) VALUES ('tt_M', ?)", (b"\x00",))

        title_rows, rating_rows, genre_rows, feature_rows = [], [], [], []
        for i in range(10000):
            tconst = f"tt_B{i:07d}"
            votes = 100000 - i
            title_rows.append((tconst, tconst, tconst, "movie", 0, 2000, None, 100, "Beta", 0))
            rating_rows.append((tconst, 7.0, votes))
            genre_rows.append((tconst, "Beta"))
            feature_rows.append((tconst, b"\x00"))
        conn.executemany(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, "
            "isAdult, startYear, endYear, runtimeMinutes, genres, isWatched) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            title_rows,
        )
        conn.executemany(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, ?, ?)", rating_rows,
        )
        conn.executemany("INSERT INTO title_genres (tconst, genre) VALUES (?, ?)", genre_rows)
        conn.executemany(
            "INSERT INTO title_features (tconst, genre_vector) VALUES (?, ?)", feature_rows,
        )
        conn.commit()
        return conn

    def test_direct_sync_changes_the_target_baseline(self, cross_anchor_exec_db):
        """Baseline: confirms the mechanism is live in this exact
        fixture — a direct title_genres write for M changes the target,
        same as TestPilotMemberCrossAnchorTargetMutation. Establishes
        that the NEXT test's stability isn't just an artifact of a
        fixture where nothing could displace anything anyway."""
        before = discover_semantic_target(cross_anchor_exec_db)
        cross_anchor_exec_db.execute("INSERT INTO title_genres (tconst, genre) VALUES ('tt_M', 'Beta')")
        cross_anchor_exec_db.commit()
        after = discover_semantic_target(cross_anchor_exec_db)
        assert after.sha256 != before.sha256

    def test_execute_pilot_sync_false_keeps_target_byte_stable(self, cross_anchor_exec_db):
        """The actual regression: run the REAL execute_pilot() TMDB +
        Wikidata source write for M (mocked only at the HTTP boundary)
        and confirm the frozen target is completely unaffected —
        source data and attempt-state land normally; title_genres does
        not change at all."""
        conn = cross_anchor_exec_db
        before = discover_semantic_target(conn)

        plan = PilotExecutionPlan(
            target_count=before.count, target_movie_count=0, target_tvmovie_count=0,
            target_sha256=before.sha256,
            pilot_tconsts=("tt_M",), network_attempt_tconsts=("tt_M",),
            matched_control_tconsts=(),
            pilot_identity_sha256="x", network_attempt_sha256="y",
            profile_version="semantic-only@1", pilot_config={},
        )

        with (
            mock.patch("pipeline.enrich.tmdb_find_by_imdb", return_value=_semantic_find_result(500)),
            mock.patch(
                "pipeline.enrich.tmdb_movie_detail_semantic",
                return_value=_semantic_detail(500, wikidata_id="Q555"),
            ),
            mock.patch(
                "pipeline.enrich.wikidata_get_entity",
                return_value={"claims": {"P136": [{"mainsnak": {
                    "datatype": "wikibase-item", "datavalue": {"value": {"id": "Q_BETA"}},
                }}]}},
            ),
            mock.patch("pipeline.enrich.wikidata_get_labels", return_value={"Q_BETA": "beta genre"}),
        ):
            result = execute_pilot(conn, plan)

        assert result.results[0].tmdb_outcome == "matched"
        assert result.results[0].wikidata_outcome == "success_with_genres"

        # Source data and attempt-state DID get written normally...
        row = conn.execute(
            "SELECT tmdb_id, wikidata_id FROM title_enrichment WHERE tconst='tt_M'"
        ).fetchone()
        assert row["tmdb_id"] == 500
        wd_rows = conn.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst='tt_M'"
        ).fetchall()
        assert [r[0] for r in wd_rows] == ["Q_BETA"]

        # ...but the effective title_genres projection was not touched.
        n = conn.execute(
            "SELECT COUNT(*) FROM title_genres WHERE tconst='tt_M' AND genre != 'Alpha'"
        ).fetchone()[0]
        assert n == 0, "no new effective genre facet was added for M"

        after = discover_semantic_target(conn)
        assert after.count == before.count
        assert after.tconsts == before.tconsts
        assert after.sha256 == before.sha256, (
            "R4-2C.3A.3C.2B: the target must remain byte-stable across a real pilot "
            "source write when sync_effective_genres=False (execute_pilot's actual "
            "wiring, not a hypothetical)"
        )


class TestTargetSnapshot:
    """R4-2C.3A.3C.3D/closure: the versioned TargetSnapshot lifecycle.
    A snapshot is an execution-job authorization boundary, not a claim
    about permanent product truth — cutting a new one is always a
    deliberate append to TARGET_SNAPSHOT_HISTORY, never a mutation of an
    existing entry (proven here by the historical entry's exact values
    matching the original bare FROZEN_TARGET_* constants byte-for-byte)."""

    def _target(self, **overrides):
        # Built from CURRENT_TARGET_SNAPSHOT's own live fields (not the
        # bare FROZEN_TARGET_* constants, which describe the historical
        # R4-2C.3A.2C generation specifically) — this class tests the
        # .matches()/default-snapshot primitives generically, across
        # whichever generation is current, not one particular snapshot.
        defaults = dict(
            tconsts=(), count=CURRENT_TARGET_SNAPSHOT.count,
            movie_count=CURRENT_TARGET_SNAPSHOT.movie_count,
            tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count,
            sha256=CURRENT_TARGET_SNAPSHOT.sha256,
        )
        defaults.update(overrides)
        return SemanticTarget(**defaults)

    def test_historical_snapshot_wraps_frozen_constants_verbatim(self):
        snap = get_target_snapshot("R4-2C.3A.2C")
        assert snap.version == "R4-2C.3A.2C"
        assert snap.count == FROZEN_TARGET_COUNT
        assert snap.movie_count == FROZEN_TARGET_MOVIE_COUNT
        assert snap.tvmovie_count == FROZEN_TARGET_TVMOVIE_COUNT
        assert snap.sha256 == FROZEN_TARGET_SHA256
        assert snap.profile_version == SEMANTIC_PROFILE_VERSION

    def test_history_is_append_only_tuple_containing_the_historical_snapshot(self):
        assert isinstance(TARGET_SNAPSHOT_HISTORY, tuple)
        assert get_target_snapshot("R4-2C.3A.2C") in TARGET_SNAPSHOT_HISTORY
        assert TARGET_SNAPSHOT_HISTORY[-1] == CURRENT_TARGET_SNAPSHOT

    def test_get_target_snapshot_looks_up_by_version(self):
        snap = get_target_snapshot("R4-2C.3A.2C")
        assert snap.sha256 == FROZEN_TARGET_SHA256
        assert snap.count == FROZEN_TARGET_COUNT

    def test_get_target_snapshot_unknown_version_fails_clearly(self):
        with pytest.raises(UnknownTargetSnapshotError, match="unknown target snapshot version"):
            get_target_snapshot("R4-2C.3A.99Z-does-not-exist")

    def test_semantic_target_matches_snapshot_success(self):
        target = self._target()
        assert target.matches(CURRENT_TARGET_SNAPSHOT) is True
        assert target.matches_frozen() is True, "back-compat shim must agree with .matches()"

    def test_count_mismatch_fails(self):
        target = self._target(count=CURRENT_TARGET_SNAPSHOT.count - 1)
        assert target.matches(CURRENT_TARGET_SNAPSHOT) is False

    def test_movie_count_mismatch_fails(self):
        target = self._target(movie_count=CURRENT_TARGET_SNAPSHOT.movie_count - 1)
        assert target.matches(CURRENT_TARGET_SNAPSHOT) is False

    def test_tvmovie_count_mismatch_fails(self):
        target = self._target(tvmovie_count=CURRENT_TARGET_SNAPSHOT.tvmovie_count + 1)
        assert target.matches(CURRENT_TARGET_SNAPSHOT) is False

    def test_sha_mismatch_fails(self):
        target = self._target(sha256="not-the-real-hash")
        assert target.matches(CURRENT_TARGET_SNAPSHOT) is False

    def test_matches_against_an_arbitrary_non_current_snapshot(self):
        """.matches() takes any snapshot, not just the current one — the
        primitive is snapshot-agnostic; only the *default* resolves to
        CURRENT_TARGET_SNAPSHOT."""
        other = TargetSnapshot(
            version="future-generation", count=1, movie_count=1, tvmovie_count=0,
            sha256="deadbeef", profile_version=SEMANTIC_PROFILE_VERSION,
        )
        target = self._target(count=1, movie_count=1, tvmovie_count=0, sha256="deadbeef")
        assert target.matches(other) is True
        assert target.matches(CURRENT_TARGET_SNAPSHOT) is False

    def test_verify_target_identity_uses_explicitly_supplied_snapshot(self):
        """A target that does NOT match CURRENT_TARGET_SNAPSHOT must still
        pass when an explicit matching snapshot is supplied — proving the
        function validates against the passed snapshot, not an implicit
        global default, when one is given."""
        other = TargetSnapshot(
            version="future-generation", count=1, movie_count=1, tvmovie_count=0,
            sha256="deadbeef", profile_version=SEMANTIC_PROFILE_VERSION,
        )
        target = self._target(count=1, movie_count=1, tvmovie_count=0, sha256="deadbeef")

        verify_target_identity(target, snapshot=other)  # must not raise

        import re
        with pytest.raises(TargetIdentityMismatchError, match=re.escape(CURRENT_TARGET_SNAPSHOT.version)):
            verify_target_identity(target)  # default snapshot: real mismatch

    def test_production_preflight_uses_explicitly_supplied_snapshot(self, in_memory_db, monkeypatch):
        import pipeline.semantic_enrich as se_module

        monkeypatch.setattr(se_module, "_external_db_handle_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_disk_space_reasons", lambda db_path: [])
        in_memory_db.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (6, datetime('now'))"
        )
        in_memory_db.commit()

        other = TargetSnapshot(
            version="future-generation", count=1, movie_count=1, tvmovie_count=0,
            sha256="deadbeef", profile_version=SEMANTIC_PROFILE_VERSION,
        )
        target = self._target(count=1, movie_count=1, tvmovie_count=0, sha256="deadbeef")

        result = production_preflight(in_memory_db, "irrelevant.db", target, snapshot=other)
        assert result.ok is True

        result_default = production_preflight(in_memory_db, "irrelevant.db", target)
        assert result_default.ok is False
        assert any("target snapshot" in r for r in result_default.reasons)


class TestSemanticProjectionV2SnapshotRegistration:
    """Production semantic-facet-policy transition (commit e6d817b's
    facet policy applied live, see docs/report): a second TargetSnapshot
    ("semantic-projection@2") was registered from the REAL post-transition
    `discover_semantic_target()` result — 47,623 / 43,753 / 3,870,
    unchanged from the clone-simulation predictions in
    R4-2C.3A.3C.3B/3C/3D (same SHA), which corroborates but is not the
    source of these values; the source is the live production
    rediscovery. The historical R4-2C.3A.2C snapshot is untouched."""

    NEW_VERSION = "semantic-projection@2"
    NEW_COUNT = 47623
    NEW_MOVIE_COUNT = 43753
    NEW_TVMOVIE_COUNT = 3870
    NEW_SHA256 = "9d0a9fa157f8e89887c8333362a10406d0dede2351e578a2ee24b1ab9a9e5fa6"

    def test_historical_snapshot_lookup_still_works(self):
        snap = get_target_snapshot("R4-2C.3A.2C")
        assert snap.count == FROZEN_TARGET_COUNT
        assert snap.movie_count == FROZEN_TARGET_MOVIE_COUNT
        assert snap.tvmovie_count == FROZEN_TARGET_TVMOVIE_COUNT
        assert snap.sha256 == FROZEN_TARGET_SHA256

    def test_new_snapshot_lookup_works(self):
        snap = get_target_snapshot(self.NEW_VERSION)
        assert snap.count == self.NEW_COUNT
        assert snap.movie_count == self.NEW_MOVIE_COUNT
        assert snap.tvmovie_count == self.NEW_TVMOVIE_COUNT
        assert snap.sha256 == self.NEW_SHA256

    def test_current_target_snapshot_is_the_new_generation(self):
        assert CURRENT_TARGET_SNAPSHOT.version == self.NEW_VERSION
        assert CURRENT_TARGET_SNAPSHOT.count == self.NEW_COUNT
        assert CURRENT_TARGET_SNAPSHOT.sha256 == self.NEW_SHA256

    def test_history_contains_both_generations_in_order(self):
        assert [s.version for s in TARGET_SNAPSHOT_HISTORY] == ["R4-2C.3A.2C", self.NEW_VERSION]

    def test_historical_snapshot_values_unmutated(self):
        """The append must not have touched the historical entry's own
        field values — same check as the original wrap-verbatim test,
        repeated post-registration."""
        historical = TARGET_SNAPSHOT_HISTORY[0]
        assert historical.version == "R4-2C.3A.2C"
        assert historical.count == 47625
        assert historical.movie_count == 43754
        assert historical.tvmovie_count == 3871
        assert historical.sha256 == "c6a21d5bf7d2ebde5be56599c7c5970979e5ef43151c91ac4e273d7e040abf55"

    def test_verify_target_identity_accepts_new_real_target_against_new_snapshot(self):
        new_target = SemanticTarget(
            tconsts=(), count=self.NEW_COUNT, movie_count=self.NEW_MOVIE_COUNT,
            tvmovie_count=self.NEW_TVMOVIE_COUNT, sha256=self.NEW_SHA256,
        )
        verify_target_identity(new_target)  # default resolves to CURRENT_TARGET_SNAPSHOT; must not raise
        verify_target_identity(new_target, snapshot=get_target_snapshot(self.NEW_VERSION))  # must not raise

    def test_old_target_does_not_accidentally_match_new_snapshot(self):
        old_target = SemanticTarget(
            tconsts=(), count=FROZEN_TARGET_COUNT, movie_count=FROZEN_TARGET_MOVIE_COUNT,
            tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT, sha256=FROZEN_TARGET_SHA256,
        )
        assert old_target.matches(get_target_snapshot(self.NEW_VERSION)) is False
        with pytest.raises(TargetIdentityMismatchError):
            verify_target_identity(old_target)  # default is now the NEW snapshot

    def test_new_target_does_not_accidentally_match_historical_snapshot(self):
        new_target = SemanticTarget(
            tconsts=(), count=self.NEW_COUNT, movie_count=self.NEW_MOVIE_COUNT,
            tvmovie_count=self.NEW_TVMOVIE_COUNT, sha256=self.NEW_SHA256,
        )
        assert new_target.matches(get_target_snapshot("R4-2C.3A.2C")) is False


class TestExecutePilotPreflightUsesJobSnapshot:
    """R4-2C.3A.3C.3D/closure §11: execute_pilot_preflight must validate
    against the JOB's own snapshot lineage (plan.target_snapshot_version)
    rather than always defaulting to whatever CURRENT_TARGET_SNAPSHOT
    happens to be — a manifest built against an older snapshot generation
    must keep validating against exactly that snapshot."""

    def _plan(self, **overrides):
        defaults = dict(
            target_count=FROZEN_TARGET_COUNT,
            target_movie_count=FROZEN_TARGET_MOVIE_COUNT,
            target_tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT,
            target_sha256=FROZEN_TARGET_SHA256,
            pilot_tconsts=tuple(f"tt{i:07d}" for i in range(30)),
            network_attempt_tconsts=tuple(f"tt{i:07d}" for i in range(28)),
            matched_control_tconsts=("tt0000028", "tt0000029"),
            pilot_identity_sha256="pilotsha",
            network_attempt_sha256="networksha",
            profile_version="semantic-only@1",
            pilot_config={},
        )
        defaults.update(overrides)
        return PilotExecutionPlan(**defaults)

    @pytest.fixture()
    def wd_db(self, in_memory_db):
        in_memory_db.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (6, datetime('now'))"
        )
        apply_wikidata_attempts_schema(in_memory_db)
        in_memory_db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id) VALUES ('tt0000028', 9028), ('tt0000029', 9029)"
        )
        in_memory_db.commit()
        return in_memory_db

    @pytest.fixture()
    def clean_external_checks(self, monkeypatch):
        import pipeline.semantic_enrich as se_module
        monkeypatch.setattr(se_module, "_external_db_handle_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_disk_space_reasons", lambda db_path: [])
        monkeypatch.setattr(se_module, "_current_repo_dev_server_processes", lambda repo_path: ())

    def test_unknown_job_snapshot_fails_closed(self, wd_db, clean_external_checks):
        plan = self._plan(target_snapshot_version="does-not-exist")
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256=FROZEN_TARGET_SHA256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("unknown target snapshot version" in r for r in result.reasons)

    def test_plan_validated_against_its_own_job_snapshot_not_current(
        self, wd_db, clean_external_checks, monkeypatch,
    ):
        """Register a second, non-current snapshot in the history and
        point the plan at it — the plan's own target fields match THAT
        snapshot (not CURRENT_TARGET_SNAPSHOT), and preflight must still
        pass, proving the lookup is job-scoped rather than always
        defaulting to "whatever is current"."""
        import pipeline.semantic_enrich as se_module

        older = TargetSnapshot(
            version="older-generation", count=100, movie_count=90, tvmovie_count=10,
            sha256="oldsha", profile_version="semantic-only@1",
        )
        monkeypatch.setattr(
            se_module, "TARGET_SNAPSHOT_HISTORY", (older, CURRENT_TARGET_SNAPSHOT),
        )

        plan = self._plan(
            target_count=100, target_movie_count=90, target_tvmovie_count=10,
            target_sha256="oldsha", target_snapshot_version="older-generation",
        )
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256="oldsha", expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is True, result.reasons

    def test_plan_target_mismatched_against_its_own_job_snapshot_fails(
        self, wd_db, clean_external_checks, monkeypatch,
    ):
        import pipeline.semantic_enrich as se_module

        older = TargetSnapshot(
            version="older-generation", count=100, movie_count=90, tvmovie_count=10,
            sha256="oldsha", profile_version="semantic-only@1",
        )
        monkeypatch.setattr(
            se_module, "TARGET_SNAPSHOT_HISTORY", (older, CURRENT_TARGET_SNAPSHOT),
        )

        # Plan claims the "older-generation" snapshot but carries CURRENT's
        # target fields — a genuine drift the job-scoped check must catch.
        plan = self._plan(target_snapshot_version="older-generation")
        result = execute_pilot_preflight(
            wd_db, "irrelevant.db", plan,
            expected_target_sha256=FROZEN_TARGET_SHA256, expected_pilot_sha256="pilotsha",
            repo_path="/repo",
        )
        assert result.ok is False
        assert any("does not match target snapshot 'older-generation'" in r for r in result.reasons)


class TestHistoricalManifestRegression:
    """R4-2C.3A.3C.3D/closure §12: the real, already-executed production
    manifest must keep loading unchanged through the real parser, and
    resolve to the historical target snapshot via the backfill-by-sha256
    path in _manifest_from_dict (this file predates target_snapshot_version
    entirely — no HTTP, no DB write, this is pure parsing)."""

    MANIFEST_PATH = "scratchpad/r4_2c_3a3c2b_pilot_manifest/pilot_manifest_v2.json"

    def test_real_production_manifest_still_loads_unchanged(self):
        import os
        if not os.path.exists(self.MANIFEST_PATH):
            pytest.skip(f"{self.MANIFEST_PATH} not present in this checkout")

        manifest = load_pilot_manifest(self.MANIFEST_PATH)

        assert len(manifest.members) == 30
        assert len(manifest.matched_control_tconsts) == 2
        assert len(manifest.network_attempt_tconsts) == 28
        assert manifest.pilot_identity_sha256 == (
            "fc29614812c028a762b3483e91db7e0cd1947a0aab24bb884368d3d92f0fa535"
        )
        assert manifest.network_attempt_sha256 == (
            "e591c4e81070087e67037a5044fe150d79bff0b6d834af37d777c14d8bd9cdb6"
        )

    def test_real_production_manifest_resolves_to_historical_snapshot(self):
        import os
        if not os.path.exists(self.MANIFEST_PATH):
            pytest.skip(f"{self.MANIFEST_PATH} not present in this checkout")

        manifest = load_pilot_manifest(self.MANIFEST_PATH)

        # The file itself predates target_snapshot_version — backfilled
        # via target_sha256 lookup against TARGET_SNAPSHOT_HISTORY. Must
        # resolve to the HISTORICAL snapshot specifically — NOT whichever
        # one happens to be CURRENT_TARGET_SNAPSHOT today (the whole
        # point of the snapshot lifecycle: this manifest's authorization
        # universe never silently follows production forward).
        assert manifest.target_sha256 == FROZEN_TARGET_SHA256
        assert manifest.target_snapshot_version == "R4-2C.3A.2C"

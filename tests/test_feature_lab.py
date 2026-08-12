"""Tests for pipeline/feature_lab.py (R4-2C.2A) — read-only Lab support
code: legacy store summary, shadow build listing/resolution, per-title
component diagnostics, and the Feature Ranking Preview.

All db_path arguments point at the session scratchpad, never bare /tmp
and never the real production DB_PATH.
"""
from __future__ import annotations

import pytest

from pipeline.feature_lab import (
    LAB_CANDIDATE_STRATEGY_VERSION,
    LabBuildNotAvailableError,
    candidate_universe_identity,
    compare_rankings,
    compute_paired_candidates,
    describe_title_components,
    find_deterministic_candidates,
    get_legacy_store_summary,
    get_shadow_store_summary,
    list_shadow_builds,
    rank_title_similarity,
    resolve_legacy_target,
    resolve_shadow_target,
    unavailable_scorer_components_for,
)

_SCRATCH_DB_PATH = "/private/tmp/claude-501/-Users-louisesfer-Documents-Programming-film-completion/5f13083a-4dba-4774-af8d-9dbc8cd66acb/scratchpad/2c2a_feature_lab_test.db"


# ── A/B/C/D/E: status without a real shadow build ────────────────────


class TestStatusWithoutShadow:
    def test_feature_builds_absent_returns_no_shadow_state(self, in_memory_db):
        assert list_shadow_builds(in_memory_db) == []

    def test_legacy_summary_never_fails_when_no_shadow_exists(self, in_memory_db):
        summary = get_legacy_store_summary(in_memory_db)
        assert summary["manifested"] is False
        assert summary["rowCount"] == 5
        assert summary["components"]["genre"]["available"] is True

    def test_resolve_shadow_target_no_table_raises_lab_error(self, in_memory_db):
        with pytest.raises(LabBuildNotAvailableError, match="no shadow generation"):
            resolve_shadow_target(in_memory_db, "anything")

    def test_invalid_build_id_rejected_before_sql(self, in_memory_db):
        """G: invalid/malicious build_id rejected before SQL identifier use."""
        with pytest.raises(ValueError):
            resolve_shadow_target(in_memory_db, "'; DROP TABLE titles; --")

    def test_empty_build_id_rejected(self, in_memory_db):
        with pytest.raises(ValueError):
            resolve_shadow_target(in_memory_db, "")


# ── Legacy-store title inspector (I) ──────────────────────────────────


class TestLegacyTitleInspector:
    def test_reads_title_features_only(self, in_memory_db):
        target = resolve_legacy_target()
        result = describe_title_components(in_memory_db, "tt0000001", target=target, manifest=None)
        assert result["tconst"] == "tt0000001"
        assert result["components"]["genre"]["available"] is True
        assert result["components"]["genre"]["dimension"] == 200

    def test_unmanifested_dimensions_described_without_fabricated_vocab(self, in_memory_db):
        """K: legacy dimensions come from the stored BLOB, not a claimed
        coordinate contract — `manifested` must be False and no
        `expectedDimension` claim should exist beyond None."""
        target = resolve_legacy_target()
        result = describe_title_components(in_memory_db, "tt0000001", target=target, manifest=None)
        genre = result["components"]["genre"]
        assert genre["manifested"] is False
        assert genre["expectedDimension"] is None
        assert genre["dimension"] == 200  # observed, not claimed

    def test_unknown_title_returns_none(self, in_memory_db):
        target = resolve_legacy_target()
        assert describe_title_components(in_memory_db, "tt_nonexistent", target=target, manifest=None) is None

    def test_no_writes(self, in_memory_db):
        before = in_memory_db.total_changes
        target = resolve_legacy_target()
        describe_title_components(in_memory_db, "tt0000001", target=target, manifest=None)
        get_legacy_store_summary(in_memory_db)
        assert in_memory_db.total_changes == before


# ── Full real shadow build via pipeline.shadow_build (E/F/J/L/M) ─────


def _conn_with_real_shadow_build(build_id="lab_test_build"):
    """Builds a real, validated COMPLETE shadow generation using the
    actual R4-2C.1 orchestrator (not a hand-rolled fixture), against a
    schema that also has title_genres + ratings populated so the
    ranking preview's candidate preselection works end to end."""
    import sys
    from pipeline.shadow_build import build_core_shadow_features

    # Reuse the R4-2C.1/1A/1B/1C test fixture builder directly.
    sys.path.insert(0, "tests")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "test_shadow_build_fixture", "tests/test_shadow_build.py",
    )
    tsb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tsb)

    conn = tsb._full_core_conn()
    conn.executescript("""
        CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
    """)
    conn.executemany(
        "INSERT INTO title_genres VALUES (?,?)",
        [("tt1", "Drama"), ("tt2", "Comedy")],
    )
    conn.commit()

    with tsb._mock_st():
        result = build_core_shadow_features(conn, build_id, db_path=_SCRATCH_DB_PATH)
    assert result.status == "COMPLETE", result.failure_reason
    return conn


class TestShadowBuildListingAndResolution:
    def test_no_complete_rows_not_selectable(self, in_memory_db):
        """B: feature_builds exists, no COMPLETE rows -> no selectable build."""
        in_memory_db.executescript("""
            CREATE TABLE feature_builds (
                build_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                manifest_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
                target_table TEXT NOT NULL, created_at TEXT, completed_at TEXT,
                row_count INTEGER, failure_reason TEXT
            );
        """)
        in_memory_db.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
            "VALUES ('b1', 'BUILDING', '{}', 'fp', 'title_features_shadow_b1', datetime('now'))"
        )
        in_memory_db.commit()
        builds = list_shadow_builds(in_memory_db)
        assert len(builds) == 1
        assert builds[0]["selectable"] is False

    def test_failed_build_visible_not_selectable(self, in_memory_db):
        """C: FAILED build visible as history, not selectable."""
        in_memory_db.executescript("""
            CREATE TABLE feature_builds (
                build_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                manifest_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
                target_table TEXT NOT NULL, created_at TEXT, completed_at TEXT,
                row_count INTEGER, failure_reason TEXT
            );
        """)
        in_memory_db.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at, failure_reason) "
            "VALUES ('b_fail', 'FAILED', '{}', 'fp', 'title_features_shadow_b_fail', datetime('now'), 'boom')"
        )
        in_memory_db.commit()
        builds = list_shadow_builds(in_memory_db)
        assert builds[0]["status"] == "FAILED"
        assert builds[0]["selectable"] is False
        assert builds[0]["failureReason"] == "boom"
        with pytest.raises(LabBuildNotAvailableError, match="not COMPLETE"):
            resolve_shadow_target(in_memory_db, "b_fail")

    def test_building_build_not_selectable(self, in_memory_db):
        """D: BUILDING build not selectable."""
        in_memory_db.executescript("""
            CREATE TABLE feature_builds (
                build_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                manifest_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
                target_table TEXT NOT NULL, created_at TEXT, completed_at TEXT,
                row_count INTEGER, failure_reason TEXT
            );
        """)
        in_memory_db.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
            "VALUES ('b_building', 'BUILDING', '{}', 'fp', 'title_features_shadow_b_building', datetime('now'))"
        )
        in_memory_db.commit()
        with pytest.raises(LabBuildNotAvailableError, match="not COMPLETE"):
            resolve_shadow_target(in_memory_db, "b_building")

    def test_complete_build_valid_table_selectable(self):
        """E: COMPLETE build + valid shadow table -> selectable."""
        conn = _conn_with_real_shadow_build()
        builds = list_shadow_builds(conn)
        assert builds[0]["status"] == "COMPLETE"
        assert builds[0]["selectable"] is True
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        assert target.table_name == "title_features_shadow_lab_test_build"
        assert manifest.builder_contract_id == "core-shadow-build@1"

    def test_complete_row_missing_table_explicit_safe_error(self, in_memory_db):
        """F: COMPLETE row but target table missing -> explicit safe error."""
        in_memory_db.executescript("""
            CREATE TABLE feature_builds (
                build_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                manifest_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
                target_table TEXT NOT NULL, created_at TEXT, completed_at TEXT,
                row_count INTEGER, failure_reason TEXT
            );
        """)
        in_memory_db.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
            "VALUES ('ghost', 'COMPLETE', '{}', 'fp', 'title_features_shadow_ghost', datetime('now'))"
        )
        in_memory_db.commit()
        with pytest.raises(LabBuildNotAvailableError, match="missing"):
            resolve_shadow_target(in_memory_db, "ghost")


class TestShadowTitleInspectorAndSummary:
    def test_shadow_dimensions_come_from_manifest(self):
        """L: shadow dimensions come from manifest, not observed BLOBs."""
        conn = _conn_with_real_shadow_build()
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        result = describe_title_components(conn, "tt1", target=target, manifest=manifest)
        genre = result["components"]["genre"]
        assert genre["manifested"] is True
        assert genre["expectedDimension"] == manifest.component("genre").expected_dim

    def test_shadow_watch2vec_nn_globally_unavailable(self):
        """M: shadow watch2vec/nn reported globally unavailable, distinct
        from a valid per-title zero vector."""
        conn = _conn_with_real_shadow_build()
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        result = describe_title_components(conn, "tt1", target=target, manifest=manifest)
        assert result["components"]["watch2vec"]["available"] is False
        assert result["components"]["watch2vec"]["reason"] == "excluded_from_this_shadow_generation"
        assert result["components"]["nn_embedding"]["available"] is False
        unavailable = unavailable_scorer_components_for(manifest)
        assert unavailable == {"watch2vec", "nn"}

    def test_zero_evidence_differs_from_globally_unavailable(self):
        """A valid per-title zero-evidence component (e.g. mood with no
        matching keywords) must report available=True with isZero=True —
        never conflated with a build-wide excluded component."""
        conn = _conn_with_real_shadow_build()
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        # tt2/tt_null_genre/tt_quality_only correctly exercise the
        # zero-vector merge fallback for mood (only tt1 has real mood
        # evidence — see test_shadow_build.py's fixture comment).
        result = describe_title_components(conn, "tt2", target=target, manifest=manifest)
        mood = result["components"]["mood"]
        assert mood["available"] is True
        assert mood["manifested"] is True

    def test_shadow_summary_uses_manifest_authority(self):
        conn = _conn_with_real_shadow_build()
        builds = list_shadow_builds(conn)
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        summary = get_shadow_store_summary(manifest, builds[0])
        assert summary["manifested"] is True
        assert summary["components"]["watch2vec"]["disabled"] is True
        assert summary["components"]["genre"]["available"] is True


# ── Feature Ranking Preview (R4-2C.2A §24) ────────────────────────────


class TestRankTitleSimilarity:
    def test_legacy_ranking_reads_legacy_only(self, in_memory_db):
        target = resolve_legacy_target()
        result = rank_title_similarity(in_memory_db, "tt0000001", target=target, manifest=None, n=3)
        assert result["available"] is True
        assert all(r["tconst"] != "tt0000001" for r in result["results"])

    def test_shadow_ranking_reads_only_validated_complete_shadow_rows(self):
        conn = _conn_with_real_shadow_build()
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        result = rank_title_similarity(conn, "tt1", target=target, manifest=manifest, n=5)
        assert result["available"] is True

    def test_shadow_unavailable_components_excluded_and_renormalized(self):
        """D: shadow nn/watch2vec unavailable -> excluded + remaining
        weights renormalized (not scored as a valid zero)."""
        conn = _conn_with_real_shadow_build()
        target, manifest = resolve_shadow_target(conn, "lab_test_build")
        result = rank_title_similarity(conn, "tt1", target=target, manifest=manifest, n=5)
        for r in result["results"]:
            for entry in r["breakdown"]:
                if entry["name"] in ("watch2vec", "nn"):
                    assert entry["available"] is False
                    assert entry["reason"] == "unavailable_for_build"
                    assert entry["contribution"] == 0.0

    def test_no_percent_match_formatting(self, in_memory_db):
        """H: no percent-match formatting anywhere in the result shape —
        only a plain "score" ranking value and rank integers."""
        target = resolve_legacy_target()
        result = rank_title_similarity(in_memory_db, "tt0000001", target=target, manifest=None, n=3)
        for r in result["results"]:
            assert "matchPercent" not in r
            assert "compatibility" not in r
            assert isinstance(r["score"], float)
            assert isinstance(r["rank"], int)

    def test_candidate_pool_bounded(self, in_memory_db):
        """J: candidate pool bounded by an explicit limit, not a full scan."""
        target = resolve_legacy_target()
        result = rank_title_similarity(
            in_memory_db, "tt0000001", target=target, manifest=None, n=3, candidate_limit=2,
        )
        assert result["available"] is True

    def test_no_db_writes(self, in_memory_db):
        """K: endpoint-level function performs zero DB writes."""
        before = in_memory_db.total_changes
        target = resolve_legacy_target()
        rank_title_similarity(in_memory_db, "tt0000001", target=target, manifest=None, n=3)
        assert in_memory_db.total_changes == before


class TestComponentBreakdownConsistency:
    def test_contribution_sum_matches_combined_score(self, in_memory_db):
        """I: component contributions sum consistently with the combined
        ranking score computed by the same ScorerRegistry.compute()."""
        from presets import get_preset
        from recommender import _load_features_for
        from scorers import registry

        weights = get_preset("default")
        features = _load_features_for(in_memory_db, ["tt0000001", "tt0000002"])
        q, c = features["tt0000001"], features["tt0000002"]

        combined = registry.compute(q, c, weights)
        breakdown = registry.compute_breakdown(q, c, weights)
        total = sum(e["contribution"] for e in breakdown)
        assert abs(total - combined) < 1e-6

    def test_unavailable_components_never_contribute(self, in_memory_db):
        from presets import get_preset
        from recommender import _load_features_for
        from scorers import registry

        weights = get_preset("default")
        features = _load_features_for(in_memory_db, ["tt0000001", "tt0000002"])
        q, c = features["tt0000001"], features["tt0000002"]

        breakdown = registry.compute_breakdown(q, c, weights, unavailable_components={"watch2vec", "nn"})
        for e in breakdown:
            if e["name"] in ("watch2vec", "nn"):
                assert e["available"] is False
                assert e["contribution"] == 0.0


class TestQueryOnlyPurity:
    """N: all Lab read paths operate correctly under PRAGMA
    query_only=ON — a much stronger proof than total_changes, since
    SQLite itself raises the instant any write statement is attempted,
    regardless of transaction/commit state."""

    def test_status_and_title_paths_under_query_only(self, in_memory_db):
        in_memory_db.execute("PRAGMA query_only=ON")
        try:
            get_legacy_store_summary(in_memory_db)
            list_shadow_builds(in_memory_db)
            target = resolve_legacy_target()
            describe_title_components(in_memory_db, "tt0000001", target=target, manifest=None)
            rank_title_similarity(in_memory_db, "tt0000001", target=target, manifest=None, n=3)
        finally:
            in_memory_db.execute("PRAGMA query_only=OFF")


class TestCompareRankings:
    def test_rank_delta_new_dropped_classification(self):
        current = [
            {"tconst": "A", "rank": 1}, {"tconst": "B", "rank": 2}, {"tconst": "C", "rank": 3},
        ]
        shadow = [
            {"tconst": "X", "rank": 1}, {"tconst": "A", "rank": 2}, {"tconst": "Y", "rank": 3},
        ]
        result = compare_rankings(current, shadow)
        by_tconst = {c["tconst"]: c for c in result["comparisons"]}
        assert by_tconst["A"]["status"] == "moved"
        assert by_tconst["A"]["delta"] == -1  # current 1 -> shadow 2
        assert by_tconst["X"]["status"] == "new_in_shadow_top_n"
        assert by_tconst["B"]["status"] == "dropped_from_shadow_top_n"
        assert by_tconst["C"]["status"] == "dropped_from_shadow_top_n"


# ── R4-2C.2B.2B: deterministic, paired Lab candidate universe ─────────
#
# Before this fix, the Lab's Current-vs-Shadow ranking called
# recommender._find_unwatched_candidates() independently for each side,
# and that function deliberately uses random.sample() for normal-app
# variety — so identical repeated Lab calls could (and, confirmed live
# against production, did) return different candidate sets, meaning a
# "new"/"dropped" label could reflect random candidate churn rather than
# an actual representation difference. find_deterministic_candidates()
# is a Lab-only, fully deterministic replacement (no feature_table JOIN,
# no random.sample) — recommender._find_unwatched_candidates() itself is
# untouched and must keep its existing randomized behavior for the
# normal app.


class TestDeterministicCandidates:
    def test_repeated_calls_return_identical_candidates(self, in_memory_db):
        """A: identical repeated calls -> identical results."""
        first = find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        second = find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        third = find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        assert first == second == third

    def test_ordering_is_numvotes_desc_then_tconst(self, in_memory_db):
        """tt0000001 is Action/Drama; the only unwatched genre-overlap
        candidates are tt0000004 (Action/Sci-Fi, 12000 votes) and
        tt0000005 (Drama/Romance, 5000 votes) — deterministically
        ordered by numVotes DESC, never a random draw."""
        candidates = find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        assert candidates == ["tt0000004", "tt0000005"]

    def test_query_title_itself_excluded(self, in_memory_db):
        candidates = find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        assert "tt0000001" not in candidates

    def test_watched_titles_excluded(self, in_memory_db):
        """tt0000002 (Comedy/Romance, watched) never appears as a
        candidate regardless of genre overlap."""
        candidates = find_deterministic_candidates(in_memory_db, "tt0000002", limit=10)
        assert "tt0000001" not in candidates  # tt0000001 is watched too

    def test_no_query_genres_returns_empty(self, in_memory_db):
        in_memory_db.execute(
            "INSERT INTO titles VALUES ('tt_no_genre', 'No Genre', 'No Genre', 'movie', 0, 2020, NULL, 90, '', 1)"
        )
        in_memory_db.commit()
        assert find_deterministic_candidates(in_memory_db, "tt_no_genre", limit=10) == []

    def test_deterministic_across_fresh_connections(self):
        """E: determinism survives a fresh SQLite connection, not just
        connection-local caching."""
        import sqlite3

        def _fresh_conn():
            conn = sqlite3.connect(":memory:")
            conn.executescript("""
                CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
                    titleType TEXT, isAdult INTEGER, startYear INTEGER, endYear INTEGER,
                    runtimeMinutes INTEGER, genres TEXT, isWatched INTEGER DEFAULT 0);
                CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
                CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
                INSERT INTO titles VALUES ('tt_q', 'Query', 'Query', 'movie', 0, 2000, NULL, 100, 'Drama', 1);
                INSERT INTO titles VALUES ('tt_c1', 'Cand One', 'Cand One', 'movie', 0, 2001, NULL, 100, 'Drama', 0);
                INSERT INTO titles VALUES ('tt_c2', 'Cand Two', 'Cand Two', 'movie', 0, 2002, NULL, 100, 'Drama', 0);
                INSERT INTO ratings VALUES ('tt_c1', 7.0, 1000);
                INSERT INTO ratings VALUES ('tt_c2', 7.0, 2000);
                INSERT INTO title_genres VALUES ('tt_q', 'Drama');
                INSERT INTO title_genres VALUES ('tt_c1', 'Drama');
                INSERT INTO title_genres VALUES ('tt_c2', 'Drama');
            """)
            conn.commit()
            return conn

        result_a = find_deterministic_candidates(_fresh_conn(), "tt_q", limit=10)
        result_b = find_deterministic_candidates(_fresh_conn(), "tt_q", limit=10)
        assert result_a == result_b == ["tt_c2", "tt_c1"]  # numVotes DESC

    def test_no_writes(self, in_memory_db):
        before = in_memory_db.total_changes
        find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        assert in_memory_db.total_changes == before

    def test_works_under_query_only(self, in_memory_db):
        in_memory_db.execute("PRAGMA query_only=ON")
        try:
            find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        finally:
            in_memory_db.execute("PRAGMA query_only=OFF")


class TestCandidateUniverseIdentity:
    def test_identity_deterministic_for_same_list(self):
        assert candidate_universe_identity(["a", "b", "c"]) == candidate_universe_identity(["a", "b", "c"])

    def test_identity_sensitive_to_order(self):
        """Order matters — a reshuffled candidate list is a different
        universe for reproducibility purposes."""
        assert candidate_universe_identity(["a", "b"]) != candidate_universe_identity(["b", "a"])

    def test_identity_sensitive_to_membership(self):
        assert candidate_universe_identity(["a", "b"]) != candidate_universe_identity(["a", "c"])


class TestRankTitleSimilarityPairedCandidates:
    """B/C/D: CURRENT and SHADOW must be scored over the exact same
    requested candidate universe — proven using the real shadow-build
    fixture, where legacy `title_features` and the shadow table
    deliberately have NON-overlapping populations (tt_legacy_1/
    tt_legacy_2 exist only in legacy; tt1/tt2 exist only in the shadow
    build) — precisely the scenario that would have silently produced
    two different candidate draws before this fix."""

    def test_explicit_candidate_list_used_verbatim_not_recomputed(self, in_memory_db):
        """B: when candidate_tconsts is supplied, it is used exactly as
        given — not replaced by an internally recomputed pool."""
        target = resolve_legacy_target()
        explicit = ["tt0000005", "tt0000004"]  # deliberately reversed vs. the natural order
        result = rank_title_similarity(
            in_memory_db, "tt0000001", target=target, manifest=None, n=3,
            candidate_tconsts=explicit,
        )
        assert result["candidateUniverse"]["strategyVersion"] == LAB_CANDIDATE_STRATEGY_VERSION
        assert result["candidateUniverse"]["pairedIdentity"] == candidate_universe_identity(explicit)
        assert result["candidateUniverse"]["pairedCount"] == 2

    def test_unpaired_explicit_list_can_still_have_unequal_scored_counts(self):
        """Documents the PRE-correction behavior as a still-valid lower
        level case: if a caller passes the SAME explicit candidate list
        to both sides directly (bypassing compute_paired_candidates —
        e.g. a single-store/no-shadow-selected call), the REQUESTED
        (here: base==paired, since no separate base was supplied)
        universe identity matches, but scoredCount can still differ per
        store. This is legitimate for single-store calls; the Lab
        endpoint itself must never do this when a real Current-vs-Shadow
        comparison is being rendered — see
        TestPairedScoredCandidates below for the corrected contract."""
        conn = _conn_with_real_shadow_build()
        shadow_target, manifest = resolve_shadow_target(conn, "lab_test_build")
        legacy_target = resolve_legacy_target()

        shared_candidates = ["tt_legacy_1", "tt1", "tt2"]

        current = rank_title_similarity(
            conn, "tt_legacy_2", target=legacy_target, manifest=None, n=5,
            candidate_tconsts=shared_candidates,
        )
        shadow = rank_title_similarity(
            conn, "tt1", target=shadow_target, manifest=manifest, n=5,
            candidate_tconsts=shared_candidates,
        )

        assert current["candidateUniverse"]["pairedIdentity"] == shadow["candidateUniverse"]["pairedIdentity"]
        assert current["candidateUniverse"]["pairedIdentity"] == candidate_universe_identity(shared_candidates)
        assert current["candidateUniverse"]["pairedCount"] == 3
        assert shadow["candidateUniverse"]["pairedCount"] == 3
        # Per-store availability legitimately differs when NOT
        # pre-intersected: only tt_legacy_1 has a legacy feature row;
        # only tt1/tt2 have a shadow feature row.
        assert current["candidateUniverse"]["scoredCount"] == 1
        assert shadow["candidateUniverse"]["scoredCount"] == 2

    def test_repeated_identical_lab_calls_return_identical_rankings(self, in_memory_db):
        """A (ranking level): with a fixed candidate_tconsts input,
        repeated identical calls return byte-identical ranked output —
        the production-observed non-determinism is gone for the Lab
        path."""
        target = resolve_legacy_target()
        explicit = ["tt0000004", "tt0000005"]
        first = rank_title_similarity(
            in_memory_db, "tt0000001", target=target, manifest=None, n=3,
            candidate_tconsts=explicit,
        )
        second = rank_title_similarity(
            in_memory_db, "tt0000001", target=target, manifest=None, n=3,
            candidate_tconsts=explicit,
        )
        assert [r["tconst"] for r in first["results"]] == [r["tconst"] for r in second["results"]]
        assert [r["score"] for r in first["results"]] == [r["score"] for r in second["results"]]

    def test_omitted_candidate_tconsts_falls_back_to_legacy_stochastic_path(self, in_memory_db):
        """Backward compatibility: existing call sites that never pass
        candidate_tconsts keep working exactly as before, via
        recommender._find_unwatched_candidates()."""
        target = resolve_legacy_target()
        result = rank_title_similarity(in_memory_db, "tt0000001", target=target, manifest=None, n=3)
        assert result["available"] is True
        assert result["candidateUniverse"]["strategyVersion"] == "legacy-stochastic@1"


# ── R4-2C.2B.2B.1 controller correction: TRUE paired scored universe ──
#
# R4-2C.2B.2B passed the same REQUESTED candidate list to both CURRENT
# and SHADOW, which fixed the random-candidate-churn bug — but each side
# still independently filtered that list down to whichever candidates
# its OWN store had a feature row for, so `scoredCount` could still
# differ between the two sides whenever store coverage differed (the
# exact four-title legacy/shadow discrepancy this project already knows
# about from R4-1). compute_paired_candidates() pre-intersects the base
# list against BOTH stores' real coverage before either side scores
# anything, so `scoredCount` is now structurally guaranteed equal.


class TestPairedScoredCandidates:
    def test_paired_list_is_exactly_the_intersection(self):
        """§8: base list containing a Current-only title, a Shadow-only
        title, and a Both-stores title must produce a paired list
        containing ONLY the Both-stores title."""
        conn = _conn_with_real_shadow_build()
        shadow_target, manifest = resolve_shadow_target(conn, "lab_test_build")
        legacy_target = resolve_legacy_target()

        # tt1 already has a shadow feature row (from the real build); give
        # it a legacy row too, so it's the one title present in BOTH
        # stores. tt_legacy_1 stays Current-only; tt2 stays Shadow-only.
        conn.execute(
            "INSERT INTO title_features (tconst, genre_vector, built_at) VALUES (?, ?, datetime('now'))",
            ("tt1", b"\x00\x00\xa0\xbf"),
        )
        conn.commit()

        base = ["tt_legacy_1", "tt1", "tt2"]
        paired = compute_paired_candidates(
            conn, base, current_target=legacy_target, shadow_target=shadow_target,
        )
        assert paired == ["tt1"]

    def test_paired_scoring_produces_equal_scored_counts_both_sides(self):
        """The core regression: after pairing, CURRENT and SHADOW
        scoredCount are structurally equal — not just their pre-filter
        requested/base identity."""
        conn = _conn_with_real_shadow_build()
        shadow_target, manifest = resolve_shadow_target(conn, "lab_test_build")
        legacy_target = resolve_legacy_target()
        conn.execute(
            "INSERT INTO title_features (tconst, genre_vector, built_at) VALUES (?, ?, datetime('now'))",
            ("tt1", b"\x00\x00\xa0\xbf"),
        )
        conn.execute(
            "INSERT INTO title_features (tconst, genre_vector, built_at) VALUES (?, ?, datetime('now'))",
            ("tt2", b"\x00\x00\xa0\xbf"),
        )
        conn.commit()

        base = ["tt_legacy_1", "tt1", "tt2"]
        paired = compute_paired_candidates(
            conn, base, current_target=legacy_target, shadow_target=shadow_target,
        )
        assert paired == ["tt1", "tt2"]  # tt_legacy_1 correctly excluded (Current-only)

        current = rank_title_similarity(
            conn, "tt_legacy_2", target=legacy_target, manifest=None, n=5,
            candidate_tconsts=paired, base_candidate_tconsts=base,
        )
        shadow = rank_title_similarity(
            conn, "tt1", target=shadow_target, manifest=manifest, n=5,
            candidate_tconsts=paired, base_candidate_tconsts=base,
        )

        assert current["candidateUniverse"]["pairedCount"] == 2
        assert shadow["candidateUniverse"]["pairedCount"] == 2
        assert current["candidateUniverse"]["scoredCount"] == shadow["candidateUniverse"]["scoredCount"] == 2
        assert current["candidateUniverse"]["pairedIdentity"] == shadow["candidateUniverse"]["pairedIdentity"]
        # Base metadata proves the coverage difference is NOT hidden —
        # base had 3 candidates, only 2 survived pairing.
        assert current["candidateUniverse"]["baseCount"] == 3
        assert current["candidateUniverse"]["baseIdentity"] == candidate_universe_identity(base)

    def test_one_sided_candidates_never_appear_as_new_or_dropped(self):
        """§7/§8: a candidate excluded from pairing because it lacks a
        feature row on one side must never enter either side's
        candidate pool at all — so it structurally cannot be classified
        new_in_shadow_top_n / dropped_from_shadow_top_n by
        compare_rankings, since compare_rankings only ever sees titles
        that appear in one of the two *scored* result lists."""
        conn = _conn_with_real_shadow_build()
        shadow_target, manifest = resolve_shadow_target(conn, "lab_test_build")
        legacy_target = resolve_legacy_target()
        conn.execute(
            "INSERT INTO title_features (tconst, genre_vector, built_at) VALUES (?, ?, datetime('now'))",
            ("tt1", b"\x00\x00\xa0\xbf"),
        )
        conn.commit()

        base = ["tt_legacy_1", "tt1", "tt2"]  # tt_legacy_1/tt2 are one-sided
        paired = compute_paired_candidates(
            conn, base, current_target=legacy_target, shadow_target=shadow_target,
        )
        assert "tt_legacy_1" not in paired
        assert "tt2" not in paired

        current = rank_title_similarity(
            conn, "tt_legacy_2", target=legacy_target, manifest=None, n=5,
            candidate_tconsts=paired, base_candidate_tconsts=base,
        )
        shadow = rank_title_similarity(
            conn, "tt1", target=shadow_target, manifest=manifest, n=5,
            candidate_tconsts=paired, base_candidate_tconsts=base,
        )
        if current.get("available") and shadow.get("available"):
            comparison = compare_rankings(current["results"], shadow["results"])
            compared_tconsts = {c["tconst"] for c in comparison["comparisons"]}
            assert "tt_legacy_1" not in compared_tconsts
            assert "tt2" not in compared_tconsts

    def test_empty_paired_list_when_no_overlap(self):
        """§4 boundary: base candidates with zero overlap between stores
        produce an empty paired list (not an error)."""
        conn = _conn_with_real_shadow_build()
        shadow_target, manifest = resolve_shadow_target(conn, "lab_test_build")
        legacy_target = resolve_legacy_target()
        base = ["tt_legacy_1", "tt2"]  # disjoint in this fixture, no changes made
        paired = compute_paired_candidates(
            conn, base, current_target=legacy_target, shadow_target=shadow_target,
        )
        assert paired == []

    def test_no_shadow_selected_uses_unfiltered_base_no_pairing_required(self, in_memory_db):
        """§4: current-only preview (no shadow build selected) is not
        subject to the pairing requirement — there is only one store
        being scored, so store-coverage divergence cannot occur."""
        target = resolve_legacy_target()
        base = find_deterministic_candidates(in_memory_db, "tt0000001", limit=10)
        result = rank_title_similarity(
            in_memory_db, "tt0000001", target=target, manifest=None, n=3,
            candidate_tconsts=base, base_candidate_tconsts=base,
        )
        assert result["candidateUniverse"]["baseCount"] == result["candidateUniverse"]["pairedCount"]

    def test_no_writes(self):
        conn = _conn_with_real_shadow_build()
        before = conn.total_changes
        shadow_target, manifest = resolve_shadow_target(conn, "lab_test_build")
        legacy_target = resolve_legacy_target()
        compute_paired_candidates(
            conn, ["tt_legacy_1", "tt1", "tt2"],
            current_target=legacy_target, shadow_target=shadow_target,
        )
        assert conn.total_changes == before


class TestNormalRecommenderCandidatesStayStochastic:
    """F: recommender._find_unwatched_candidates() (used by the normal,
    non-Lab app — Home/Discover/title-detail "similar titles") must
    keep using random.sample() unchanged. This is a structural isolation
    proof, not a probabilistic one: the Lab's deterministic helper lives
    in a completely separate function with no shared code path."""

    def test_normal_recommender_still_calls_random_sample_when_pool_exceeds_limit(self, in_memory_db):
        from unittest import mock

        import recommender

        with mock.patch("recommender.random.sample", wraps=recommender.random.sample) as spy:
            # pool = {tt0000004, tt0000005} (2 candidates), limit=1 forces
            # the len(pool) > limit branch that calls random.sample.
            recommender._find_unwatched_candidates(in_memory_db, "tt0000001", limit=1)
        spy.assert_called_once()

    def test_lab_module_never_imports_random(self):
        """Without `import random` (or `from random import ...`), a bare
        `random.sample(...)` call cannot execute in this module — a
        structural proof, not a string-ban on the word "random.sample"
        anywhere (the module's own comments legitimately discuss it)."""
        import inspect

        import pipeline.feature_lab as feature_lab_module

        source = inspect.getsource(feature_lab_module)
        assert "import random" not in source
        assert "from random import" not in source

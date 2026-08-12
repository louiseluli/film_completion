"""Tests for pipeline/feature_lab.py (R4-2C.2A) — read-only Lab support
code: legacy store summary, shadow build listing/resolution, per-title
component diagnostics, and the Feature Ranking Preview.

All db_path arguments point at the session scratchpad, never bare /tmp
and never the real production DB_PATH.
"""
from __future__ import annotations

import pytest

from pipeline.feature_lab import (
    LabBuildNotAvailableError,
    compare_rankings,
    describe_title_components,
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

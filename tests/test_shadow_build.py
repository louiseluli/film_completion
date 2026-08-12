"""Tests for pipeline/shadow_build.py (R4-2C.1 / R4-2C.1A) — fresh CORE
manifest assembly + the shadow feature-generation orchestrator.

Central acceptance test (TestHappyPathEndToEnd): a fully built and
validated shadow generation marked COMPLETE while a pre-existing legacy
`title_features` table (with sentinel rows) remains exactly unchanged.

All db_path arguments point at the session scratchpad, never bare /tmp
and never the real production DB_PATH.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from unittest import mock

import numpy as np
import pytest

from db_lifecycle import DatabaseBusyError, exclusive_database_rebuild
from db_migrations import apply_feature_store_schema
from pipeline.feature_contract import compute_genre_source_population_identity
from pipeline.feature_manifest import ComponentAvailability, FeatureBuildManifest
from pipeline.feature_store_target import FeatureStoreTarget
from pipeline.shadow_build import (
    CORE_COMPONENT_NAMES,
    CORE_SHADOW_BUILDER_CONTRACT_ID,
    FeatureStoreSchemaMissingError,
    InvalidShadowTargetError,
    ManifestConsistencyError,
    ShadowBuildBusyError,
    ShadowBuildError,
    ShadowBuildResult,
    ShadowValidationError,
    SourceDriftDetectedError,
    UnresolvedCoreManifestError,
    _insert_building_row,
    _validate_shadow_table,
    build_core_shadow_features,
    compute_core_source_snapshots,
    discover_fresh_core_build_manifest,
    require_feature_store_schema,
    transition_feature_build_status,
)

_SCRATCH_DB_PATH = "/private/tmp/claude-501/-Users-louisesfer-Documents-Programming-film-completion/5f13083a-4dba-4774-af8d-9dbc8cd66acb/scratchpad/2c1_shadow_build_test.db"


def _full_core_conn(*, with_schema: bool = True) -> sqlite3.Connection:
    """A scratch DB shaped like production (title_features already
    exists, with sentinel rows) and populated with realistic multi-title
    data across all seven CORE components, including titles exclusive
    to just one component. `with_schema=True` (default) explicitly
    installs the feature-store schema — the shadow orchestrator no
    longer does this itself (R4-2C.1A controller closure #3)."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0,
            titleType TEXT, startYear INTEGER, runtimeMinutes INTEGER, primaryTitle TEXT,
            originalTitle TEXT);
        CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
        CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT,
            original_language TEXT, origin_country TEXT, collection_id INTEGER,
            composite_rating REAL, overview TEXT, tagline TEXT,
            tmdb_vote_average REAL, tmdb_vote_count INTEGER, poster_path TEXT);
        CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
        CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, result TEXT);
        CREATE TABLE principals (tconst TEXT, ordering INTEGER, nconst TEXT, category TEXT, job TEXT, characters TEXT);
        CREATE TABLE title_supplemental_credits (
            tconst TEXT NOT NULL, nconst TEXT NOT NULL, category TEXT, job TEXT,
            characters TEXT, source TEXT, source_title_id TEXT,
            source_credit_id TEXT, source_order INTEGER
        );
        CREATE VIEW effective_principals AS
        SELECT p.tconst, p.nconst, p.ordering, p.category, p.job, p.characters,
               'imdb' AS credit_source, NULL AS source_title_id,
               NULL AS source_credit_id, NULL AS source_order
        FROM principals p
        UNION ALL
        SELECT sc.tconst, sc.nconst, NULL AS ordering, sc.category, sc.job, sc.characters,
               sc.source AS credit_source, sc.source_title_id, sc.source_credit_id, sc.source_order
        FROM title_supplemental_credits sc
        WHERE NOT EXISTS (
            SELECT 1 FROM principals p2
            WHERE p2.tconst = sc.tconst AND p2.nconst = sc.nconst AND p2.category = sc.category
        );
        CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
        CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT);
        CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE title_features (
            tconst TEXT PRIMARY KEY, genre_vector BLOB, keyword_vector BLOB,
            text_embedding BLOB, metadata_vector BLOB, person_set TEXT,
            built_at TEXT, mood_vector BLOB, quality_vector BLOB,
            nn_embedding BLOB, watch2vec BLOB
        );
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT DEFAULT (datetime('now')));
        INSERT INTO schema_version (version) VALUES (6);
        INSERT INTO title_features (tconst, genre_vector, built_at)
            VALUES ('tt_legacy_1', X'0000A0BF', '2026-08-09T02:05:56');
        INSERT INTO title_features (tconst, genre_vector, built_at)
            VALUES ('tt_legacy_2', X'0000A0BF', '2026-08-09T02:05:56');

        INSERT INTO titles (tconst, genres, isWatched, titleType, startYear, primaryTitle)
            VALUES ('tt1', 'Drama', 1, 'movie', 2000, 'Movie One');
        INSERT INTO titles (tconst, genres, isWatched, titleType, startYear, primaryTitle)
            VALUES ('tt2', 'Comedy', 1, 'movie', 2005, 'Movie Two');
        INSERT INTO titles (tconst, genres, isWatched, titleType, startYear, primaryTitle)
            VALUES ('tt_null_genre', NULL, 1, 'movie', 2010, 'No Genre Movie');
        INSERT INTO titles (tconst, isWatched, titleType)
            VALUES ('tt_quality_only', 0, 'movie');

        INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt1', 7.5, 1000);
        INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt2', 6.0, 500);
        INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt_null_genre', 5.5, 200);
        INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt_quality_only', 8.0, 900);

        INSERT INTO title_enrichment (tconst, overview, tagline, original_language, origin_country)
            VALUES ('tt1', 'A dramatic story.', 'Tag1', 'en', '["US"]');
        INSERT INTO title_enrichment (tconst, overview, tagline, original_language, origin_country)
            VALUES ('tt2', 'A comedic story.', 'Tag2', 'fr', '["FR"]');

        INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'heist');
        INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'revenge');
        INSERT INTO title_keywords (tconst, keyword) VALUES ('tt2', 'heist');
        INSERT INTO title_keywords (tconst, keyword) VALUES ('tt2', 'comedy_duo');
        -- Real mood-matching keyword (MOOD_KEYWORD_GROUPS['dark']) on
        -- tt1 only, so _build_mood_vectors's own
        -- `if not all_tconsts_with_mood: return {}, 0` early exit is
        -- NOT hit — tt2/tt_null_genre/tt_quality_only correctly
        -- exercise the zero-vector merge fallback for mood instead.
        INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'murder');

        INSERT INTO principals (tconst, ordering, nconst, category) VALUES ('tt1', 1, 'nm001', 'actor');
        INSERT INTO principals (tconst, ordering, nconst, category) VALUES ('tt2', 1, 'nm002', 'actor');

        CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT, birthYear INTEGER, deathYear INTEGER, primaryProfession TEXT);
        INSERT INTO persons (nconst, primaryName) VALUES ('nm001', 'Test Actor One');
        INSERT INTO persons (nconst, primaryName) VALUES ('nm002', 'Test Actor Two');
        """
    )
    conn.commit()
    if with_schema:
        apply_feature_store_schema(conn)
        conn.commit()
    return conn


def _fake_sentence_transformer():
    fake_model = mock.MagicMock()

    def _fake_encode(texts, **kwargs):
        return np.zeros((len(texts), 384), dtype=np.float32)

    fake_model.encode.side_effect = _fake_encode
    return fake_model


def _mock_st():
    return mock.patch(
        "sentence_transformers.SentenceTransformer", return_value=_fake_sentence_transformer(),
    )


class TestDiscoverFreshCoreBuildManifest:
    def test_all_core_components_resolved(self):
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        for name in CORE_COMPONENT_NAMES:
            component = manifest.component(name)
            assert component is not None
            assert component.unresolved_required_identities == ()

    def test_watch2vec_and_nn_disabled_not_merely_omitted(self):
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        assert manifest.component("watch2vec").availability == ComponentAvailability.DISABLED
        assert manifest.component("nn_embedding").availability == ComponentAvailability.DISABLED

    def test_read_only(self):
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        before = conn.total_changes
        discover_fresh_core_build_manifest(conn, snapshots)
        assert conn.total_changes == before

    def test_read_only_under_pragma_query_only(self):
        """R4-2C.1B controller closure #9: `total_changes` only proves no
        change was *committed by this connection's own statements*; it
        would not necessarily catch every write attempt (e.g. one made
        and then implicitly rolled back). `PRAGMA query_only=ON` is a
        stronger, structural proof — SQLite itself raises
        `OperationalError: attempt to write a readonly database` the
        instant ANY write statement is executed, regardless of
        transaction/commit state."""
        conn = _full_core_conn()
        conn.execute("PRAGMA query_only=ON")
        try:
            snapshots = compute_core_source_snapshots(conn)
            manifest = discover_fresh_core_build_manifest(conn, snapshots)
        finally:
            conn.execute("PRAGMA query_only=OFF")
        assert manifest.build_context is not None

    def test_deterministic_fingerprint(self):
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        a = discover_fresh_core_build_manifest(conn, snapshots)
        b = discover_fresh_core_build_manifest(conn, snapshots)
        assert a.fingerprint() == b.fingerprint()

    def test_distinct_builder_contract_id(self):
        """R4-2C.1A controller closure #14."""
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        assert manifest.builder_contract_id == CORE_SHADOW_BUILDER_CONTRACT_ID
        assert manifest.builder_contract_id != "build_features@1"

    def test_build_context_carries_row_universe_identity(self):
        """R4-2C.1A controller closure #10: the row universe must be
        PERSISTED in the manifest, not just held in memory."""
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        assert manifest.build_context is not None
        assert manifest.build_context["core_row_universe_sha256"] == snapshots.row_universe.sha256
        assert manifest.build_context["core_row_universe_row_count"] == snapshots.row_universe.row_count
        assert manifest.build_context["core_row_universe_identity_version"] == snapshots.row_universe.identity_version

        roundtripped = FeatureBuildManifest.from_json(manifest.to_json())
        assert roundtripped.build_context == manifest.build_context
        assert roundtripped.fingerprint() == manifest.fingerprint()

    def test_different_row_universe_changes_fingerprint(self):
        conn_a = _full_core_conn()
        conn_b = _full_core_conn()
        conn_b.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt_extra', 5.0, 100)"
        )
        conn_b.commit()
        manifest_a = discover_fresh_core_build_manifest(conn_a, compute_core_source_snapshots(conn_a))
        manifest_b = discover_fresh_core_build_manifest(conn_b, compute_core_source_snapshots(conn_b))
        assert manifest_a.fingerprint() != manifest_b.fingerprint()

    def test_genre_source_identity_is_versioned_like_the_other_six_components(self):
        """R4-2C.1B controller closure #6: `CoreSourceSnapshots.genre` must
        carry the same `identity_version:sha256` shape the other six
        components already use (via `SourceSnapshot.identity()`), not a
        bare hexdigest. A pure hashing-ALGORITHM version bump (same
        underlying genre rows, same bare hash) must still change the
        semantic component identity and therefore the manifest
        fingerprint — proving the version prefix genuinely participates
        in identity, not just cosmetic string formatting."""
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        assert ":" in snapshots.genre
        version, _, bare_hash = snapshots.genre.partition(":")
        assert version == "genre-source-population@1"
        assert bare_hash == compute_genre_source_population_identity(conn)

        manifest_before = discover_fresh_core_build_manifest(conn, snapshots)
        with mock.patch(
            "pipeline.feature_contract.GENRE_SOURCE_POPULATION_IDENTITY_VERSION",
            "genre-source-population@2-hypothetical",
        ):
            bumped_snapshots = compute_core_source_snapshots(conn)
            manifest_after = discover_fresh_core_build_manifest(conn, bumped_snapshots)
        assert bumped_snapshots.genre != snapshots.genre
        assert bumped_snapshots.genre.partition(":")[2] == bare_hash
        assert manifest_after.fingerprint() != manifest_before.fingerprint()

    def test_full_fresh_core_manifest_semantics(self):
        """R4-2C.1B controller closure #14: a single consolidated proof
        of every required property of a fresh CORE manifest, in one
        place — the individual properties above are each proven in
        isolation elsewhere in this class, but never all together
        against the same manifest instance."""
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)

        # 1. Every CORE component is fully resolved.
        for name in CORE_COMPONENT_NAMES:
            component = manifest.component(name)
            assert component is not None, name
            assert component.unresolved_required_identities == (), name

        # 2. Every CORE component's source_population_identity carries the
        # "identity_version:sha256" shape (all seven, genre included as of
        # this closure batch — not a bare hash for one and versioned for
        # the other six).
        for name in CORE_COMPONENT_NAMES:
            pop_identity = manifest.component(name).config_identity.get("source_population_identity")
            assert pop_identity is not None, name
            assert ":" in pop_identity, name

        # 3. build_context carries the row-universe identity, matching the
        # snapshot it was assembled from.
        assert manifest.build_context is not None
        assert manifest.build_context["core_row_universe_sha256"] == snapshots.row_universe.sha256
        assert manifest.build_context["core_row_universe_row_count"] == snapshots.row_universe.row_count
        assert manifest.build_context["core_row_universe_identity_version"] == snapshots.row_universe.identity_version

        # 4. Distinct builder_contract_id — never confusable with the
        # legacy build_features@1 manifest.
        assert manifest.builder_contract_id == CORE_SHADOW_BUILDER_CONTRACT_ID
        assert manifest.builder_contract_id != "build_features@1"

        # 5. watch2vec/nn_embedding are DISABLED, not merely omitted.
        assert manifest.component("watch2vec").availability == ComponentAvailability.DISABLED
        assert manifest.component("nn_embedding").availability == ComponentAvailability.DISABLED

        # 6. Fingerprint sensitivity to a row-universe change (an extra
        # row visible to a CORE population source).
        conn_drifted = _full_core_conn()
        conn_drifted.execute(
            "INSERT INTO ratings (tconst, averageRating, numVotes) VALUES ('tt_semantic_extra', 5.0, 100)"
        )
        conn_drifted.commit()
        drifted_manifest = discover_fresh_core_build_manifest(
            conn_drifted, compute_core_source_snapshots(conn_drifted)
        )
        assert drifted_manifest.fingerprint() != manifest.fingerprint()

        # 7. Fingerprint sensitivity to a source-identity change with the
        # SAME row universe (a keyword added to an already-covered title
        # changes the keyword source population's content hash without
        # changing which titles are in the universe).
        conn_source_changed = _full_core_conn()
        conn_source_changed.execute(
            "INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'an_extra_keyword')"
        )
        conn_source_changed.commit()
        source_changed_manifest = discover_fresh_core_build_manifest(
            conn_source_changed, compute_core_source_snapshots(conn_source_changed)
        )
        assert source_changed_manifest.fingerprint() != manifest.fingerprint()


class TestRowFactoryRobustness:
    """R4-2C.2B.1A — the first real production shadow-build attempt
    failed with `TypeError: tuple indices must be integers or slices,
    not str` inside `_build_mood_vectors` (`row["tconst"]`), because
    the one-time production harness's connection never set
    `row_factory = sqlite3.Row` — a caller-side configuration
    `build_core_shadow_features` silently assumed but never established
    or documented. Every prior caller (the legacy `build_features.py`
    CLI, this test file's own `_full_core_conn()` fixture) happened to
    set it independently, so all 830 tests at the time passed while
    production failed on first real use. Fixed by normalizing
    `conn.row_factory = sqlite3.Row` unconditionally at the top of
    `build_core_shadow_features`, before any query/build work — safe
    for positional-only consumers since `sqlite3.Row` supports `row[0]`
    identically to a plain tuple."""

    def test_shadow_build_succeeds_with_default_tuple_connection(self):
        """A: the exact production scenario — caller never sets
        row_factory. B: the previously-failing component (mood, whose
        fixture tt1 row carries a real mood-matching keyword) now
        completes."""
        conn = _full_core_conn()
        conn.row_factory = None  # simulate the exact production harness gap
        with _mock_st():
            result = build_core_shadow_features(conn, "tuple_conn_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason

        row = conn.execute(
            f"SELECT mood_vector FROM {result.target_table} WHERE tconst = 'tt1'"
        ).fetchone()
        assert row[0] is not None, "mood builder must have produced a real vector, not failed silently"

    def test_shadow_build_still_succeeds_with_row_sqlite3_connection(self):
        """C: the previously-working caller shape (row_factory already
        set) must remain unaffected by this fix."""
        conn = _full_core_conn()
        assert conn.row_factory is sqlite3.Row
        with _mock_st():
            result = build_core_shadow_features(conn, "row_conn_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason

    def test_schema_gate_unaffected_by_row_factory(self):
        """D: require_feature_store_schema's own fail-closed behavior
        (R4-2A) is untouched by this fix — it still refuses before
        conn.row_factory is ever set by the orchestrator, since the
        schema-missing check happens before that point."""
        conn = _full_core_conn(with_schema=False)
        conn.row_factory = None
        with pytest.raises(FeatureStoreSchemaMissingError):
            build_core_shadow_features(conn, "no_schema_tuple_build", db_path=_SCRATCH_DB_PATH)

    def test_deliberately_injected_unrelated_failure_still_reaches_failed_and_cleans_up(self):
        """F: an unrelated injected exception (not the row-factory bug)
        must still be caught, rolled back, and transitioned to FAILED —
        proving the new log.exception() call doesn't interfere with the
        existing rollback/cleanup path."""
        import pipeline.shadow_build as shadow_build_module

        conn = _full_core_conn()
        conn.row_factory = None  # exercise the same production-shaped caller

        def _boom(*args, **kwargs):
            raise RuntimeError("deliberately injected unrelated failure")

        with mock.patch.object(shadow_build_module, "_build_core_components", side_effect=_boom):
            result = build_core_shadow_features(conn, "injected_failure_build", db_path=_SCRATCH_DB_PATH)

        assert result.status == "FAILED"
        assert result.failure_reason == "deliberately injected unrelated failure"
        row = conn.execute(
            "SELECT status, failure_reason FROM feature_builds WHERE build_id='injected_failure_build'"
        ).fetchone()
        assert row[0] == "FAILED"
        assert row[1] == "deliberately injected unrelated failure"
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_features_shadow_injected_failure_build'"
        ).fetchone()

    def test_row_factory_restored_after_return_success_and_failure(self):
        """The orchestrator borrows the caller's connection — it must
        not leave a permanent row_factory mutation behind on either the
        success or the failure path."""
        import pipeline.shadow_build as shadow_build_module

        conn = _full_core_conn()
        conn.row_factory = None
        with _mock_st():
            result = build_core_shadow_features(conn, "restore_check_ok", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason
        assert conn.row_factory is None, "row_factory must be restored to the caller's original value"

        conn2 = _full_core_conn()
        conn2.row_factory = None

        def _boom(*args, **kwargs):
            raise RuntimeError("injected")

        with mock.patch.object(shadow_build_module, "_build_core_components", side_effect=_boom):
            result2 = build_core_shadow_features(conn2, "restore_check_fail", db_path=_SCRATCH_DB_PATH)
        assert result2.status == "FAILED"
        assert conn2.row_factory is None, "row_factory must be restored even on the failure path"

    def test_full_protected_state_unchanged_with_tuple_connection_build(self):
        """E/G/H/I/J together: the complete happy path via the
        previously-failing caller shape must still leave legacy
        title_features/feature_metadata untouched, create zero ACTIVE
        builds, and correctly exclude watch2vec/nn_embedding."""
        conn = _full_core_conn()
        conn.row_factory = None
        legacy_before = conn.execute(
            "SELECT tconst, genre_vector, built_at FROM title_features ORDER BY tconst"
        ).fetchall()

        with _mock_st():
            result = build_core_shadow_features(conn, "full_proof_tuple_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason

        legacy_after = conn.execute(
            "SELECT tconst, genre_vector, built_at FROM title_features ORDER BY tconst"
        ).fetchall()
        assert legacy_after == legacy_before

        assert conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM feature_builds WHERE status='ACTIVE'").fetchone()[0] == 0

        row = conn.execute(
            f"SELECT watch2vec, nn_embedding FROM {result.target_table} WHERE tconst = 'tt1'"
        ).fetchone()
        assert row[0] is None
        assert row[1] is None


class TestHappyPathEndToEnd:
    """The central R4-2C.1 acceptance test."""

    def test_legacy_title_features_untouched_shadow_complete_not_active(self):
        conn = _full_core_conn()
        legacy_rows_before = conn.execute(
            "SELECT tconst, genre_vector, built_at FROM title_features ORDER BY tconst"
        ).fetchall()
        legacy_count_before = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        assert legacy_count_before == 2

        with _mock_st():
            result = build_core_shadow_features(conn, "e2e_test_build", db_path=_SCRATCH_DB_PATH)

        assert isinstance(result, ShadowBuildResult)
        assert result.status == "COMPLETE", result.failure_reason
        assert result.target_table == "title_features_shadow_e2e_test_build"
        assert result.row_count is not None and result.row_count > 0

        legacy_rows_after = conn.execute(
            "SELECT tconst, genre_vector, built_at FROM title_features ORDER BY tconst"
        ).fetchall()
        assert legacy_rows_after == legacy_rows_before
        assert conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0] == legacy_count_before
        assert conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0] == 0

        shadow_count = conn.execute(f"SELECT COUNT(*) FROM {result.target_table}").fetchone()[0]
        assert shadow_count == result.row_count
        assert shadow_count > 0

        row = conn.execute(
            "SELECT status FROM feature_builds WHERE build_id = ?", ("e2e_test_build",)
        ).fetchone()
        assert row[0] == "COMPLETE"
        assert conn.execute("SELECT COUNT(*) FROM feature_builds WHERE status = 'ACTIVE'").fetchone()[0] == 0

        null_check = conn.execute(
            f"SELECT COUNT(*) FROM {result.target_table} "
            "WHERE watch2vec IS NOT NULL OR nn_embedding IS NOT NULL"
        ).fetchone()[0]
        assert null_check == 0
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_taste_clusters'"
        ).fetchone()

    def test_lifecycle_status_consistency_after_complete(self):
        """R4-2C.1A controller closure #4: DB status and the manifest's
        own embedded status must agree, and the fingerprint must be
        unchanged from what was frozen at BUILDING time."""
        conn = _full_core_conn()
        with _mock_st():
            result = build_core_shadow_features(conn, "lifecycle_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason

        row = conn.execute(
            "SELECT status, manifest_json, fingerprint, failure_reason FROM feature_builds WHERE build_id=?",
            ("lifecycle_build",),
        ).fetchone()
        db_status, manifest_json, fingerprint, failure_reason = row
        manifest = FeatureBuildManifest.from_json(manifest_json)
        assert db_status == "COMPLETE"
        assert manifest.status == "COMPLETE"
        assert manifest.fingerprint() == fingerprint
        assert failure_reason is None

    def test_shadow_rows_cover_the_exact_row_universe(self):
        conn = _full_core_conn()
        pre_snapshots = compute_core_source_snapshots(conn)
        with _mock_st():
            result = build_core_shadow_features(conn, "universe_check_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason
        stored_tconsts = sorted(
            r[0] for r in conn.execute(f"SELECT tconst FROM {result.target_table}").fetchall()
        )
        assert len(stored_tconsts) == pre_snapshots.row_universe.row_count
        assert "tt_quality_only" in stored_tconsts
        assert "tt_null_genre" in stored_tconsts

    def test_null_genre_title_gets_zero_genre_vector_not_missing(self):
        conn = _full_core_conn()
        with _mock_st():
            result = build_core_shadow_features(conn, "null_genre_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason
        row = conn.execute(
            f"SELECT genre_vector FROM {result.target_table} WHERE tconst = 'tt_null_genre'"
        ).fetchone()
        assert row is not None
        assert row[0] is not None
        arr = np.frombuffer(row[0], dtype=np.float32)
        assert np.all(arr == 0.0)


class TestManifestOnlyReconstruction:
    """R4-2C.1A controller closure #11 — the actual acceptance proof for
    'the build phase consumes the persisted manifest, not fresh
    discovery'."""

    def test_zero_fresh_discovery_calls_during_build_phase(self):
        """Construct a manifest, THEN mutate a coordinate-defining
        source (genre_mapping — part of the genre CONTRACT), THEN call
        `_build_core_components()` DIRECTLY with the pre-mutation
        manifest (not through the full orchestrator, which would do its
        own fresh discovery on a fresh invocation — a separate, correct
        behavior already covered elsewhere). If `_build_core_components`
        still called `discover_genre_encoder_contract`/`discover_fresh_
        wd_qid_contract`/etc. itself instead of reconstructing from the
        manifest it was given, the newly-inserted canonical genre would
        appear in the built vector. It must not."""
        from pipeline.shadow_build import _build_core_components

        conn = _full_core_conn()
        pre_snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, pre_snapshots)
        frozen_genre_dim = manifest.component("genre").expected_dim
        assert frozen_genre_dim is not None

        # A fresh (re-)discovery AT THIS POINT would see one more
        # canonical genre than the already-frozen manifest did — sanity
        # check that the mutation is genuinely visible to discovery.
        conn.execute(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) "
            "VALUES ('wikidata', 'Q999', 'new concept', 'BrandNewCanonicalGenre')"
        )
        conn.commit()
        live_recount = discover_fresh_core_build_manifest(conn, compute_core_source_snapshots(conn))
        assert live_recount.component("genre").expected_dim == frozen_genre_dim + 1

        with _mock_st():
            component_data = _build_core_components(conn, manifest)  # the ORIGINAL, pre-mutation manifest

        built_genre_dim = len(next(iter(component_data["genre"][0].values())))
        assert built_genre_dim == frozen_genre_dim
        assert built_genre_dim != live_recount.component("genre").expected_dim

    def test_reconstructed_genre_contract_matches_frozen_manifest_dimension(self):
        """A cleaner, non-drift-triggering proof: reconstruct the genre
        contract from the persisted manifest directly (as
        _build_core_components does) and confirm its dimension exactly
        matches what was frozen — no live re-derivation involved."""
        from pipeline.feature_contract import GenreEncoderContract

        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        genre_component = manifest.component("genre")

        reconstructed = GenreEncoderContract.from_component_spec(genre_component)
        assert reconstructed.dimension == genre_component.expected_dim


class TestTextEncoderIdentityVerification:
    """R4-2C.1B controller closure #10: `_verify_text_component_matches_
    current_builder` previously checked model_name/model_revision_
    identity/text_input_recipe_version but not `normalize_embeddings`,
    which changes embedding geometry (cosine vs. dot-product similarity
    are not interchangeable across it) just as much as a model/revision
    change would. A manifest frozen under a different normalization
    setting than what's live now must fail closed, not silently build
    with today's normalization regardless of what the frozen manifest
    claims."""

    def test_normalize_embeddings_mismatch_fails_closed(self):
        from dataclasses import replace as dc_replace

        from pipeline.shadow_build import _build_core_components

        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        text_component = manifest.component("text")
        assert text_component.config_identity["normalize_embeddings"] == "true"

        mismatched_text = dc_replace(
            text_component,
            config_identity={**text_component.config_identity, "normalize_embeddings": "false"},
        )
        mismatched_components = tuple(
            mismatched_text if c.name == "text" else c for c in manifest.components
        )
        mismatched_manifest = dc_replace(manifest, components=mismatched_components)

        with pytest.raises(ShadowBuildError, match="normalize_embeddings"):
            _build_core_components(conn, mismatched_manifest)

    def test_matching_normalize_embeddings_builds_successfully(self):
        from pipeline.shadow_build import _build_core_components

        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        with _mock_st():
            component_data = _build_core_components(conn, manifest)
        assert "text" in component_data


class TestFailurePaths:
    def test_active_target_structurally_unreachable(self):
        import inspect

        from pipeline.feature_store_target import FeatureStoreTarget
        from pipeline.shadow_build import build_core_shadow_features as orchestrator

        assert FeatureStoreTarget.active().table_name == "title_features"
        sig = inspect.signature(orchestrator)
        assert "target" not in sig.parameters
        assert set(sig.parameters) <= {"conn", "build_id", "db_path"}

    def test_empty_build_id_rejected(self):
        conn = _full_core_conn()
        with pytest.raises(ValueError):
            build_core_shadow_features(conn, "", db_path=_SCRATCH_DB_PATH)

    def test_duplicate_build_id_rejected(self):
        conn = _full_core_conn()
        with _mock_st():
            first = build_core_shadow_features(conn, "dup_build", db_path=_SCRATCH_DB_PATH)
            assert first.status == "COMPLETE", first.failure_reason
            with pytest.raises(InvalidShadowTargetError):
                build_core_shadow_features(conn, "dup_build", db_path=_SCRATCH_DB_PATH)

    def test_existing_target_table_rejected(self):
        conn = _full_core_conn()
        conn.execute("CREATE TABLE title_features_shadow_preexisting (tconst TEXT PRIMARY KEY)")
        conn.commit()
        with pytest.raises(InvalidShadowTargetError):
            build_core_shadow_features(conn, "preexisting", db_path=_SCRATCH_DB_PATH)

    def test_source_drift_mid_build_fails_and_leaves_no_active_row(self):
        conn = _full_core_conn()
        call_count = {"n": 0}
        import pipeline.shadow_build as shadow_build_module

        real_compute = shadow_build_module.compute_core_source_snapshots

        def _drifting_compute(c):
            call_count["n"] += 1
            snapshots = real_compute(c)
            if call_count["n"] == 2:
                snapshots = replace(
                    snapshots,
                    row_universe=replace(snapshots.row_universe, row_count=snapshots.row_universe.row_count + 1),
                )
            return snapshots

        with mock.patch.object(shadow_build_module, "compute_core_source_snapshots", side_effect=_drifting_compute), _mock_st():
            result = build_core_shadow_features(conn, "drift_build", db_path=_SCRATCH_DB_PATH)

        assert result.status == "FAILED"
        row = conn.execute(
            "SELECT status, manifest_json, failure_reason FROM feature_builds WHERE build_id = ?",
            ("drift_build",),
        ).fetchone()
        db_status, manifest_json, failure_reason = row
        assert db_status == "FAILED"
        assert FeatureBuildManifest.from_json(manifest_json).status == "FAILED"
        assert failure_reason  # persisted, non-empty
        assert "source data changed" in failure_reason.lower()
        assert conn.execute("SELECT COUNT(*) FROM feature_builds WHERE status = 'ACTIVE'").fetchone()[0] == 0
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_features_shadow_drift_build'"
        ).fetchone()

    def test_legacy_feature_metadata_never_read_as_coordinate_authority(self):
        conn = _full_core_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('keyword_tfidf_vocab', ?)",
            (json.dumps({"legacy_only_term_zzz": 0}),),
        )
        conn.commit()
        with _mock_st():
            result = build_core_shadow_features(conn, "legacy_conflict_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason
        manifest_row = conn.execute(
            "SELECT manifest_json FROM feature_builds WHERE build_id = ?", ("legacy_conflict_build",)
        ).fetchone()
        manifest_json = json.loads(manifest_row[0])
        keyword_identity = next(
            c["config_identity"] for c in manifest_json["components"] if c["name"] == "keyword"
        )
        assert "legacy_only_term_zzz" not in keyword_identity["keyword_tfidf_vocab_ordered_json"]
        legacy_value = conn.execute(
            "SELECT value FROM feature_metadata WHERE key = 'keyword_tfidf_vocab'"
        ).fetchone()[0]
        assert json.loads(legacy_value) == {"legacy_only_term_zzz": 0}

    def test_watch2vec_and_nn_and_clusters_never_invoked(self):
        import pipeline.build_features as bf

        def _raise(*args, **kwargs):
            raise AssertionError("watch2vec/nn/cluster routine was invoked by the core shadow build")

        conn = _full_core_conn()
        with mock.patch.object(bf, "_build_watch2vec", side_effect=_raise), _mock_st():
            result = build_core_shadow_features(conn, "no_watch2vec_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason

    def test_unresolved_core_manifest_never_reaches_building(self):
        """R4-2C.1A: an unresolved required identity must prevent BUILDING
        from ever being registered — no silent component disabling."""
        from pipeline.feature_contract import DiscoveryState, TfidfDiscoveryResult

        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        with mock.patch(
            "pipeline.shadow_build.discover_genre_wd_tfidf_fit",
            return_value=TfidfDiscoveryResult(state=DiscoveryState.SOURCE_ABSENT),
        ):
            with pytest.raises(UnresolvedCoreManifestError):
                discover_fresh_core_build_manifest(conn, snapshots)
        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0


class TestOrchestratorValidationFailureLifecycle:
    """R4-2C.1B controller closure #12: `TestNegativeValidation` proves
    each corruption branch fires when `_validate_shadow_table` is called
    DIRECTLY against an already-built table. This proves the same
    failure, injected genuinely mid-build (real merge/store, real
    validation, unmocked), cascades through the FULL orchestrator's
    lifecycle correctly: DB status FAILED, manifest status FAILED,
    failure_reason persisted, shadow table dropped, zero ACTIVE rows,
    fingerprint unchanged, legacy title_features untouched."""

    def test_validation_failure_mid_build_produces_complete_failed_lifecycle(self):
        import pipeline.shadow_build as shadow_build_module

        conn = _full_core_conn()
        legacy_rows_before = conn.execute(
            "SELECT tconst, genre_vector, built_at FROM title_features ORDER BY tconst"
        ).fetchall()

        real_merge_and_store = shadow_build_module._merge_and_store

        def _merge_then_corrupt(c, table_name, component_data):
            row_count = real_merge_and_store(c, table_name, component_data)
            # Genuine post-merge, pre-validation corruption: an
            # otherwise-correctly-built row's genre_vector is truncated,
            # exactly the kind of storage corruption
            # `_validate_shadow_table`'s byte-length check exists to catch.
            c.execute(f"UPDATE {table_name} SET genre_vector = X'0000' WHERE tconst = 'tt1'")
            return row_count

        with mock.patch.object(
            shadow_build_module, "_merge_and_store", side_effect=_merge_then_corrupt,
        ), _mock_st():
            result = build_core_shadow_features(conn, "validation_failure_build", db_path=_SCRATCH_DB_PATH)

        assert result.status == "FAILED"
        assert isinstance(result.failure_reason, str) and "byte length" in result.failure_reason

        row = conn.execute(
            "SELECT status, manifest_json, fingerprint, failure_reason FROM feature_builds WHERE build_id = ?",
            ("validation_failure_build",),
        ).fetchone()
        db_status, manifest_json, fingerprint, failure_reason = row
        assert db_status == "FAILED"
        failed_manifest = FeatureBuildManifest.from_json(manifest_json)
        assert failed_manifest.status == "FAILED"
        assert failure_reason and "byte length" in failure_reason
        # Fingerprint invariance through the FAILED transition, mirroring
        # test_fingerprint_invariant_through_transition's COMPLETE-path
        # proof: marking a build FAILED must never alter what its own
        # manifest's fingerprint would be.
        assert failed_manifest.fingerprint() == fingerprint

        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_features_shadow_validation_failure_build'"
        ).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM feature_builds WHERE status = 'ACTIVE'").fetchone()[0] == 0

        legacy_rows_after = conn.execute(
            "SELECT tconst, genre_vector, built_at FROM title_features ORDER BY tconst"
        ).fetchall()
        assert legacy_rows_after == legacy_rows_before


class TestSchemaMissing:
    def test_schema_missing_refuses_before_any_write(self):
        conn = _full_core_conn(with_schema=False)
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
        ).fetchone()
        legacy_count_before = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]

        with pytest.raises(FeatureStoreSchemaMissingError):
            build_core_shadow_features(conn, "no_schema_build", db_path=_SCRATCH_DB_PATH)

        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
        ).fetchone()
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_features_shadow_no_schema_build'"
        ).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0] == legacy_count_before

    def test_schema_present_after_explicit_install_succeeds(self):
        conn = _full_core_conn(with_schema=False)
        apply_feature_store_schema(conn)
        conn.commit()
        with _mock_st():
            result = build_core_shadow_features(conn, "schema_now_present_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason

    def test_older_schema_missing_failure_reason_column_refused(self):
        """R4-2C.1B controller closure #7: a `feature_builds` table that
        exists but predates the `failure_reason` column (an older/partial
        install) must be refused, not silently allowed to proceed onto a
        lifecycle it can't actually support."""
        conn = _full_core_conn(with_schema=False)
        conn.executescript(
            """
            CREATE TABLE feature_builds (
                build_id      TEXT PRIMARY KEY,
                status        TEXT NOT NULL,
                manifest_json TEXT NOT NULL,
                fingerprint   TEXT NOT NULL,
                target_table  TEXT NOT NULL,
                created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                completed_at  TEXT,
                row_count     INTEGER
            );
            CREATE UNIQUE INDEX idx_feature_builds_one_active
                ON feature_builds(status) WHERE status = 'ACTIVE';
            CREATE UNIQUE INDEX idx_feature_builds_one_building
                ON feature_builds(status) WHERE status = 'BUILDING';
            """
        )
        conn.commit()
        legacy_count_before = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]

        with pytest.raises(FeatureStoreSchemaMissingError, match="failure_reason"):
            build_core_shadow_features(conn, "partial_schema_build", db_path=_SCRATCH_DB_PATH)

        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_features_shadow_partial_schema_build'"
        ).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0] == legacy_count_before

    def test_older_schema_missing_building_index_refused(self):
        """R4-2C.1B controller closure #7: a `feature_builds` table with
        every required column but missing the R4-2C.1A
        `idx_feature_builds_one_building` mutual-exclusion index must be
        refused — without it, two concurrent shadow builds are no longer
        DB-level impossible, only application-convention-discouraged."""
        conn = _full_core_conn(with_schema=False)
        conn.executescript(
            """
            CREATE TABLE feature_builds (
                build_id      TEXT PRIMARY KEY,
                status        TEXT NOT NULL,
                manifest_json TEXT NOT NULL,
                fingerprint   TEXT NOT NULL,
                target_table  TEXT NOT NULL,
                created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                completed_at  TEXT,
                row_count     INTEGER,
                failure_reason TEXT
            );
            CREATE UNIQUE INDEX idx_feature_builds_one_active
                ON feature_builds(status) WHERE status = 'ACTIVE';
            """
        )
        conn.commit()

        with pytest.raises(FeatureStoreSchemaMissingError, match="idx_feature_builds_one_building"):
            build_core_shadow_features(conn, "no_building_index_build", db_path=_SCRATCH_DB_PATH)

        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0


class TestMalformedLifecycleIndexRejected:
    """R4-2C.1C controller blocker #2: checking that an index of the
    right NAME exists is not enough — the one-ACTIVE/one-BUILDING
    invariant depends on it being UNIQUE, PARTIAL, indexing exactly
    `status`, and carrying exactly the right predicate. Each test here
    installs the full correct schema via `apply_feature_store_schema`,
    then DROPS and rebuilds one index as a same-named but semantically
    malformed variant, proving `require_feature_store_schema` rejects
    it anyway."""

    def _conn_with_full_schema_but_replaced_building_index(self, replacement_index_sql):
        conn = _full_core_conn(with_schema=False)
        apply_feature_store_schema(conn)
        conn.execute("DROP INDEX idx_feature_builds_one_building")
        conn.execute(replacement_index_sql)
        conn.commit()
        return conn

    def test_non_unique_building_index_rejected(self):
        conn = self._conn_with_full_schema_but_replaced_building_index(
            "CREATE INDEX idx_feature_builds_one_building "
            "ON feature_builds(status) WHERE status = 'BUILDING'"
        )
        with pytest.raises(FeatureStoreSchemaMissingError, match="not UNIQUE"):
            build_core_shadow_features(conn, "malformed_a", db_path=_SCRATCH_DB_PATH)
        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0

    def test_unique_but_non_partial_building_index_rejected(self):
        conn = self._conn_with_full_schema_but_replaced_building_index(
            "CREATE UNIQUE INDEX idx_feature_builds_one_building ON feature_builds(status)"
        )
        with pytest.raises(FeatureStoreSchemaMissingError, match="not PARTIAL"):
            build_core_shadow_features(conn, "malformed_b", db_path=_SCRATCH_DB_PATH)
        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0

    def test_wrong_predicate_building_index_rejected(self):
        conn = self._conn_with_full_schema_but_replaced_building_index(
            "CREATE UNIQUE INDEX idx_feature_builds_one_building "
            "ON feature_builds(status) WHERE status = 'FAILED'"
        )
        with pytest.raises(FeatureStoreSchemaMissingError, match="predicate"):
            build_core_shadow_features(conn, "malformed_c", db_path=_SCRATCH_DB_PATH)
        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0

    def test_wrong_indexed_column_building_index_rejected(self):
        conn = self._conn_with_full_schema_but_replaced_building_index(
            "CREATE UNIQUE INDEX idx_feature_builds_one_building "
            "ON feature_builds(build_id) WHERE status = 'BUILDING'"
        )
        with pytest.raises(FeatureStoreSchemaMissingError, match="column"):
            build_core_shadow_features(conn, "malformed_d", db_path=_SCRATCH_DB_PATH)
        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0

    def test_non_unique_active_index_also_rejected(self):
        """At least one proof that the ACTIVE index is checked with the
        same rigor as BUILDING, not just BUILDING."""
        conn = _full_core_conn(with_schema=False)
        apply_feature_store_schema(conn)
        conn.execute("DROP INDEX idx_feature_builds_one_active")
        conn.execute(
            "CREATE INDEX idx_feature_builds_one_active "
            "ON feature_builds(status) WHERE status = 'ACTIVE'"
        )
        conn.commit()
        with pytest.raises(FeatureStoreSchemaMissingError, match="not UNIQUE"):
            build_core_shadow_features(conn, "malformed_e", db_path=_SCRATCH_DB_PATH)
        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0

    def test_correctly_shaped_indexes_from_real_migration_accepted(self):
        """The positive control: apply_feature_store_schema()'s real
        output (unmodified) must pass the semantic check — this is the
        same assertion test_schema_present_after_explicit_install_succeeds
        already makes end-to-end; this one isolates just the gate call."""
        conn = _full_core_conn(with_schema=False)
        apply_feature_store_schema(conn)
        conn.commit()
        require_feature_store_schema(conn)  # must not raise


class TestConcurrentBuilds:
    def test_two_builds_cannot_both_be_building_two_connections(self, tmp_path):
        """DB-level (not merely in-process) proof: two separate
        connections to the SAME file-backed scratch DB."""
        scratch_file = str(tmp_path / "concurrent_test.db")
        conn_a = sqlite3.connect(scratch_file)
        conn_a.executescript(
            "CREATE TABLE dummy (x INTEGER);"
        )
        apply_feature_store_schema(conn_a)
        conn_a.commit()

        conn_a.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('build_a', 'BUILDING', '{}', 'fpA', 'shadow_a')"
        )
        conn_a.commit()

        conn_b = sqlite3.connect(scratch_file)
        with pytest.raises(sqlite3.IntegrityError):
            conn_b.execute(
                "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
                "VALUES ('build_b', 'BUILDING', '{}', 'fpB', 'shadow_b')"
            )
        conn_a.close()
        conn_b.close()

    def test_build_busy_error_raised_by_orchestrator(self):
        conn = _full_core_conn()
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('already_building', 'BUILDING', '{}', 'fpX', 'title_features_shadow_already_building')"
        )
        conn.commit()
        with _mock_st():
            with pytest.raises(ShadowBuildBusyError):
                build_core_shadow_features(conn, "second_build", db_path=_SCRATCH_DB_PATH)

    def test_after_first_completes_second_can_begin(self):
        conn = _full_core_conn()
        with _mock_st():
            first = build_core_shadow_features(conn, "first_build", db_path=_SCRATCH_DB_PATH)
            assert first.status == "COMPLETE", first.failure_reason
            second = build_core_shadow_features(conn, "second_build_ok", db_path=_SCRATCH_DB_PATH)
            assert second.status == "COMPLETE", second.failure_reason


class TestDatabaseLifecycleLock:
    """R4-2C.1B controller closure #8: previously only a docstring
    assertion claimed the shadow orchestrator participates in
    `db_lifecycle`'s SHARED lock and is therefore genuinely incompatible
    with a concurrent canonical rebuild. This proves it against a real
    file-backed scratch DB and a real flock-backed lock file — an
    EXCLUSIVE holder (`exclusive_database_rebuild`) must make the shadow
    build fail fast with `DatabaseBusyError` before any lifecycle row,
    shadow table, or write occurs."""

    def test_exclusive_rebuild_blocks_concurrent_shadow_build(self, tmp_path):
        scratch_file = str(tmp_path / "lock_test.db")
        conn = _full_core_conn()

        with exclusive_database_rebuild(scratch_file):
            with pytest.raises(DatabaseBusyError):
                build_core_shadow_features(conn, "blocked_by_rebuild", db_path=scratch_file)

        assert conn.execute("SELECT COUNT(*) FROM feature_builds").fetchone()[0] == 0
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='title_features_shadow_blocked_by_rebuild'"
        ).fetchone()

    def test_shadow_build_succeeds_once_rebuild_lock_released(self, tmp_path):
        scratch_file = str(tmp_path / "lock_test_release.db")
        conn = _full_core_conn()

        with exclusive_database_rebuild(scratch_file):
            pass  # lock released on context exit

        with _mock_st():
            result = build_core_shadow_features(conn, "after_rebuild_lock_released", db_path=scratch_file)
        assert result.status == "COMPLETE", result.failure_reason


class TestTwoBuildErrorClassification:
    """R4-2C.1B controller closure #13: `_insert_building_row`'s
    IntegrityError handler distinguishes two collisions by SQLite's
    exact, column-qualified message text — `feature_builds.status` (a
    second BUILDING row) -> ShadowBuildBusyError, `feature_builds.
    build_id` (the id itself already exists, any status) ->
    InvalidShadowTargetError. The existing orchestrator-level tests only
    exercise the build_id path indirectly through the earlier
    target-table-exists check (line ~802), which fires first whenever a
    COMPLETEd build's shadow table still exists — so the build_id branch
    inside `_insert_building_row` itself was never directly proven.
    These call `_insert_building_row` directly to isolate exactly which
    branch fires for each collision, independent of the orchestrator's
    own earlier short-circuiting checks."""

    def test_status_building_collision_raises_busy_not_invalid_target(self):
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        target_a = FeatureStoreTarget.shadow("build_a")
        _insert_building_row(conn, "build_a", manifest, target_a)
        conn.commit()

        target_b = FeatureStoreTarget.shadow("build_b")
        with pytest.raises(ShadowBuildBusyError):
            _insert_building_row(conn, "build_b", manifest, target_b)

    def test_build_id_collision_raises_invalid_target_not_busy(self):
        """A build_id that already exists in feature_builds (here, as a
        COMPLETE row — any status collides on the primary key) must be
        classified as InvalidShadowTargetError, never ShadowBuildBusyError
        — a completed build's id is a naming conflict, not contention."""
        conn = _full_core_conn()
        snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, snapshots)
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('reused_id', 'COMPLETE', ?, ?, 'title_features_shadow_reused_id')",
            (manifest.to_json(), manifest.fingerprint()),
        )
        conn.commit()

        target = FeatureStoreTarget.shadow("reused_id")
        with pytest.raises(InvalidShadowTargetError):
            _insert_building_row(conn, "reused_id", manifest, target)


class TestNegativeValidation:
    """Corrupts a valid, already-built shadow table and proves each
    ShadowValidationError branch fires — called directly against
    `_validate_shadow_table`, not through the full orchestrator (faster,
    and isolates exactly which invariant each test is proving)."""

    def _built_manifest_and_table(self, conn):
        with _mock_st():
            result = build_core_shadow_features(conn, "corruption_target", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE", result.failure_reason
        manifest_row = conn.execute(
            "SELECT manifest_json FROM feature_builds WHERE build_id='corruption_target'"
        ).fetchone()
        manifest = FeatureBuildManifest.from_json(manifest_row[0])
        return manifest, result.target_table

    def test_wrong_byte_length_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET genre_vector = X'0000' WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="byte length"):
            _validate_shadow_table(conn, table, manifest)

    def test_nan_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        dim = manifest.component("genre").expected_dim
        bad = np.full(dim, np.nan, dtype=np.float32).tobytes()
        conn.execute(f"UPDATE {table} SET genre_vector = ? WHERE tconst='tt1'", (bad,))
        conn.commit()
        with pytest.raises(ShadowValidationError, match="non-finite"):
            _validate_shadow_table(conn, table, manifest)

    def test_inf_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        dim = manifest.component("genre").expected_dim
        bad = np.full(dim, np.inf, dtype=np.float32).tobytes()
        conn.execute(f"UPDATE {table} SET genre_vector = ? WHERE tconst='tt1'", (bad,))
        conn.commit()
        with pytest.raises(ShadowValidationError, match="non-finite"):
            _validate_shadow_table(conn, table, manifest)

    def test_minus_inf_detected(self):
        """R4-2C.1B controller closure #11: only +inf was previously
        tested — np.isfinite() rejects both +inf and -inf, but that
        symmetry was never explicitly locked by a test."""
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        dim = manifest.component("genre").expected_dim
        bad = np.full(dim, -np.inf, dtype=np.float32).tobytes()
        conn.execute(f"UPDATE {table} SET genre_vector = ? WHERE tconst='tt1'", (bad,))
        conn.commit()
        with pytest.raises(ShadowValidationError, match="non-finite"):
            _validate_shadow_table(conn, table, manifest)

    def test_invalid_manifest_dtype_string_detected(self):
        """R4-2C.1B controller closure #11: `_validate_shadow_table`
        reads `dtype = np.dtype(component.dtype)` from the manifest, not
        a hardcoded float32 — an invalid/corrupted dtype string in the
        manifest itself must fail validation, not raise an unhandled
        TypeError."""
        from dataclasses import replace as dc_replace

        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        genre_component = manifest.component("genre")
        bad_genre = dc_replace(genre_component, dtype="not_a_real_dtype")
        bad_manifest = dc_replace(
            manifest,
            components=tuple(
                bad_genre if c.name == "genre" else c for c in manifest.components
            ),
        )
        with pytest.raises(ShadowValidationError, match="unrecognized manifest dtype"):
            _validate_shadow_table(conn, table, bad_manifest)

    def test_valid_but_wrong_dtype_mismatch_detected(self):
        """R4-2C.1B controller closure #11: a manifest dtype that is
        itself a VALID numpy dtype string, but the WRONG one for what
        was actually stored (float64 claimed, float32 actually written)
        must still be caught — via the resulting byte-length mismatch,
        since a silently-wrong dtype would misinterpret every value in
        the array without necessarily crashing outright."""
        from dataclasses import replace as dc_replace

        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        genre_component = manifest.component("genre")
        assert genre_component.dtype == "float32"
        wrong_dtype_genre = dc_replace(genre_component, dtype="float64")
        wrong_dtype_manifest = dc_replace(
            manifest,
            components=tuple(
                wrong_dtype_genre if c.name == "genre" else c for c in manifest.components
            ),
        )
        with pytest.raises(ShadowValidationError, match="byte length"):
            _validate_shadow_table(conn, table, wrong_dtype_manifest)

    def test_replaced_tconst_same_count_different_universe_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET tconst = 'tt_swapped' WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="row-universe hash"):
            _validate_shadow_table(conn, table, manifest)

    def test_missing_row_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"DELETE FROM {table} WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="row count"):
            _validate_shadow_table(conn, table, manifest)

    def test_extra_row_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"INSERT INTO {table} (tconst) VALUES ('tt_extra_unexpected')")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="row count"):
            _validate_shadow_table(conn, table, manifest)

    def test_null_positive_dim_blob_detected(self):
        """R4-2C.1A controller closure #18: NULL for an ENABLED
        positive-dimension component is corruption, not a legitimate
        empty state."""
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET genre_vector = NULL WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="NULL blob"):
            _validate_shadow_table(conn, table, manifest)

    def test_invalid_person_json_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET person_set = 'not valid json{{{{' WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="invalid JSON"):
            _validate_shadow_table(conn, table, manifest)

    def test_person_json_wrong_shape_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET person_set = '{{\"not\": \"a list\"}}' WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="expected a JSON list"):
            _validate_shadow_table(conn, table, manifest)

    def test_non_null_watch2vec_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET watch2vec = X'0000' WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="watch2vec/nn_embedding"):
            _validate_shadow_table(conn, table, manifest)

    def test_non_null_nn_embedding_detected(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        conn.execute(f"UPDATE {table} SET nn_embedding = X'0000' WHERE tconst='tt1'")
        conn.commit()
        with pytest.raises(ShadowValidationError, match="watch2vec/nn_embedding"):
            _validate_shadow_table(conn, table, manifest)

    def test_valid_table_passes(self):
        conn = _full_core_conn()
        manifest, table = self._built_manifest_and_table(conn)
        _validate_shadow_table(conn, table, manifest)  # must not raise


class TestManifestStatusTransitionHelper:
    def test_fingerprint_invariant_through_transition(self):
        conn = _full_core_conn()
        with _mock_st():
            result = build_core_shadow_features(conn, "fp_invariant_build", db_path=_SCRATCH_DB_PATH)
        assert result.status == "COMPLETE"
        fingerprint = conn.execute(
            "SELECT fingerprint FROM feature_builds WHERE build_id='fp_invariant_build'"
        ).fetchone()[0]

        manifest_json = conn.execute(
            "SELECT manifest_json FROM feature_builds WHERE build_id='fp_invariant_build'"
        ).fetchone()[0]
        assert FeatureBuildManifest.from_json(manifest_json).fingerprint() == fingerprint

    def test_transition_raises_on_missing_build(self):
        conn = _full_core_conn()
        with pytest.raises(ManifestConsistencyError):
            transition_feature_build_status(conn, "nonexistent", to_status="COMPLETE")

    def test_transition_detects_status_disagreement(self):
        conn = _full_core_conn()
        manifest = FeatureBuildManifest(
            manifest_format_version=1, feature_store_contract_version=1,
            builder_contract_id="x@1", components=(), status="BUILDING",
        )
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table) "
            "VALUES ('mismatched', 'COMPLETE', ?, ?, 't')",
            (manifest.to_json(), manifest.fingerprint()),
        )
        conn.commit()
        with pytest.raises(ManifestConsistencyError):
            transition_feature_build_status(conn, "mismatched", to_status="FAILED")


class TestReadOnlyGateStillBlocksLegacyProduction:
    def test_build_all_features_still_blocked_on_legacy_store(self):
        from pipeline.build_features import build_all_features
        from pipeline.feature_manifest import FeatureStoreCompatibilityError

        conn = _full_core_conn()
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=False)
        assert conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0] == 2

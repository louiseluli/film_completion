"""Tests for pipeline/build_features.py's R4-2A safety gate.

Covers the controller-mandated test matrix items A, B, J, M:
  A. legacy store + plain build -> blocked before mutation
  B. legacy store + --force -> blocked before active-table deletion
  J. core compatibility failure prevents autoencoder and taste-cluster
     invocation
  M. destructive DELETE FROM active title_features cannot occur before
     safety validation

All against temporary in-memory SQLite databases — never the 36.9 GB
production database.
"""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

from pipeline.build_features import build_all_features, main
from pipeline.feature_manifest import FeatureStoreCompatibilityError


def _legacy_db() -> sqlite3.Connection:
    """A DB shaped like today's production database: title_features
    exists (with rows) but there is no feature_builds table at all —
    exactly the LEGACY/UNMANIFESTED case."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0,
            titleType TEXT, startYear INTEGER, runtimeMinutes INTEGER
        );
        CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
        CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, overview TEXT, tagline TEXT,
            tmdb_genres TEXT, original_language TEXT, origin_country TEXT,
            collection_id INTEGER, composite_rating REAL, tmdb_vote_average REAL,
            tmdb_vote_count INTEGER);
        CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
        CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT);
        CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
        CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, result TEXT);
        CREATE TABLE principals (tconst TEXT, ordering INTEGER, nconst TEXT, category TEXT);
        CREATE TABLE title_awards (id INTEGER PRIMARY KEY, tconst TEXT, result TEXT);
        CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE title_features (
            tconst TEXT PRIMARY KEY, genre_vector BLOB, keyword_vector BLOB,
            text_embedding BLOB, metadata_vector BLOB, person_set TEXT,
            built_at TEXT, mood_vector BLOB, quality_vector BLOB,
            nn_embedding BLOB, watch2vec BLOB
        );
        -- Simulates the legacy 1,636,327-row store with a few rows so a
        -- destructive DELETE, if it ran, would be observable.
        INSERT INTO title_features (tconst, genre_vector, built_at)
            VALUES ('tt0000001', X'00000000', '2026-08-09T02:05:56');
        INSERT INTO title_features (tconst, genre_vector, built_at)
            VALUES ('tt0000002', X'00000000', '2026-08-09T02:05:56');

        -- Pre-set at schema v6 (matching real production today) so
        -- _ensure_schema's apply_migrations() call has nothing pending
        -- and doesn't need this fixture to carry every table every
        -- historical migration touches (persons, title_genres, etc.).
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT DEFAULT (datetime('now')));
        INSERT INTO schema_version (version) VALUES (6);
    """)
    conn.commit()
    return conn


def _manifested_incompatible_db() -> sqlite3.Connection:
    """A store that IS manifested (has feature_builds, with an ACTIVE
    COMPLETE build) but whose fingerprint does not match what the
    current builder code would produce — the "dimension mismatch" /
    "incompatible manifested store" case, distinct from the plain
    legacy/unmanifested case above."""
    from db_migrations import apply_feature_store_schema
    from pipeline.feature_manifest import (
        ComponentAvailability,
        ComponentSpec,
        FeatureBuildManifest,
    )

    conn = _legacy_db()
    apply_feature_store_schema(conn)

    stale_manifest = FeatureBuildManifest(
        manifest_format_version=1,
        feature_store_contract_version=1,
        builder_contract_id="build_features@1",
        components=(
            ComponentSpec("genre", ComponentAvailability.ENABLED, expected_dim=28),
        ),
        build_id="stale-build",
        status="COMPLETE",
        created_at="2026-08-09T02:05:56",
    )
    conn.execute(
        "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
        "VALUES (?, 'ACTIVE', ?, ?, 'title_features', ?)",
        (
            stale_manifest.build_id,
            stale_manifest.to_json(),
            stale_manifest.fingerprint(),
            stale_manifest.created_at,
        ),
    )
    conn.commit()
    return conn


class TestZeroMutationAcrossAllGateFailureCases:
    """R4-2A.1 controller closure gate: integration-style proof (real
    build_all_features() calls against real temporary databases, using
    conn.total_changes — which counts every INSERT/UPDATE/DELETE since
    the connection opened — not mocks) that all four required
    gate-failure cases perform ZERO mutations."""

    def test_legacy_plain_zero_mutations(self):
        conn = _legacy_db()
        before = conn.total_changes
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=False)
        assert conn.total_changes == before

    def test_legacy_force_zero_mutations(self):
        conn = _legacy_db()
        before = conn.total_changes
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=True)
        assert conn.total_changes == before

    def test_incompatible_manifested_store_zero_mutations(self):
        """Distinct from the legacy case: this store HAS a manifest, but
        it doesn't fingerprint-match — same zero-mutation requirement."""
        conn = _manifested_incompatible_db()
        before = conn.total_changes
        with pytest.raises(FeatureStoreCompatibilityError, match="fingerprint"):
            build_all_features(conn, force=False)
        assert conn.total_changes == before

    def test_component_dimension_mismatch_zero_mutations(self):
        """The dimension-mismatch case is expressed as a fingerprint
        mismatch (dimension is part of the contract, per R4-1B) — same
        fixture as above, since a stored genre expected_dim=28 while the
        real builder would compute 340+ is exactly this scenario. Proven
        again here as its own named case per the controller's explicit
        test-matrix item, not merely folded into the fingerprint test."""
        conn = _manifested_incompatible_db()
        before_title_features = {
            r[0] for r in conn.execute("SELECT tconst FROM title_features").fetchall()
        }
        before_changes = conn.total_changes
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=False)
        after_title_features = {
            r[0] for r in conn.execute("SELECT tconst FROM title_features").fetchall()
        }
        assert conn.total_changes == before_changes
        assert after_title_features == before_title_features


class TestLegacyStorePlainBuildBlocked:
    """A. legacy store + plain build -> blocked before mutation."""

    def test_plain_build_raises_before_any_write(self):
        """R4-2A.2 note: the requested-manifest check now runs BEFORE the
        active-store lookup (see check_build_compatibility's required-
        identity gate), and today's build_current_contract_manifest()
        always carries an unresolved source-population identity (no real
        source hashing is implemented yet — R4-2B/2C work). So for this
        legacy fixture the FIRST diagnosed reason is now "required
        identity not computed", not "LEGACY/UNMANIFESTED" — both are true
        simultaneously; which one surfaces first is a deliberate ordering
        choice (requested-side checked first, since it needs no DB
        access at all), not a regression. The dedicated legacy-detection
        path is separately tested in test_feature_manifest.py using a
        hand-built manifest with no unresolved identity, isolating that
        specific reason."""
        conn = _legacy_db()
        before = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        before_metadata = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]

        with pytest.raises(FeatureStoreCompatibilityError, match="not computed"):
            build_all_features(conn, force=False)

        after = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        after_metadata = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert after == before, "title_features must be untouched"
        assert after_metadata == before_metadata, "feature_metadata must be untouched"


class TestLegacyStoreForceBlocked:
    """B. legacy store + --force -> blocked before active-table deletion."""

    def test_force_raises_before_delete(self):
        conn = _legacy_db()
        before_rows = {r[0] for r in conn.execute("SELECT tconst FROM title_features").fetchall()}
        assert before_rows == {"tt0000001", "tt0000002"}

        with pytest.raises(FeatureStoreCompatibilityError, match="destructive"):
            build_all_features(conn, force=True)

        after_rows = {r[0] for r in conn.execute("SELECT tconst FROM title_features").fetchall()}
        assert after_rows == before_rows, "force=True must not delete the active store"

    def test_force_raises_even_before_touching_feature_builds_table(self):
        """force=True is refused unconditionally — it must not even reach
        the compatibility-gate query, let alone a writer."""
        conn = _legacy_db()
        # No feature_builds table exists at all in this fixture; if
        # build_all_features tried to query it before raising for force,
        # that would itself raise a different (OperationalError) — the
        # actual raised type must be the dedicated compatibility error.
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=True)


class TestDestructiveDeleteCannotOccur:
    """M. destructive DELETE FROM active title_features cannot occur
    before safety validation — asserted directly via row survival across
    every raising code path, not merely inferred from the exception type."""

    def test_row_count_unchanged_after_plain_attempt(self):
        conn = _legacy_db()
        before = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=False)
        assert conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0] == before

    def test_row_count_unchanged_after_force_attempt(self):
        conn = _legacy_db()
        before = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
        with pytest.raises(FeatureStoreCompatibilityError):
            build_all_features(conn, force=True)
        assert conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0] == before


class TestCascadeProtection:
    """J. core compatibility failure prevents autoencoder and taste-
    cluster invocation. Drives the actual CLI `main()` control flow
    (patching sqlite3.connect and sys.argv) rather than re-implementing
    it, so this is a genuine regression test of main()'s exception
    propagation, not just of build_all_features() in isolation."""

    def test_autoencoder_and_clusters_never_called_when_gate_fails(self, monkeypatch, tmp_path):
        # main() opens its own connection via sqlite3.connect(DB_PATH);
        # redirect that to a fresh legacy in-memory fixture. main()'s
        # `finally: conn.close()` closing it afterward is fine — this
        # test only needs to confirm the downstream mocks were never
        # called, not to inspect DB state after main() returns/raises.
        conn = _legacy_db()

        autoencoder_called = mock.Mock()
        clusters_called = mock.Mock()

        monkeypatch.setattr("pipeline.build_features.sqlite3.connect", lambda *a, **k: conn)
        monkeypatch.setattr("features.autoencoder.build_nn_embeddings", autoencoder_called)
        monkeypatch.setattr("features.taste_clusters.build_taste_clusters", clusters_called)
        monkeypatch.setattr("sys.argv", ["build_features.py"])

        with pytest.raises(FeatureStoreCompatibilityError):
            main()

        autoencoder_called.assert_not_called()
        clusters_called.assert_not_called()

    def test_autoencoder_and_clusters_never_called_with_force(self, monkeypatch):
        conn = _legacy_db()

        autoencoder_called = mock.Mock()
        clusters_called = mock.Mock()

        monkeypatch.setattr("pipeline.build_features.sqlite3.connect", lambda *a, **k: conn)
        monkeypatch.setattr("features.autoencoder.build_nn_embeddings", autoencoder_called)
        monkeypatch.setattr("features.taste_clusters.build_taste_clusters", clusters_called)
        monkeypatch.setattr("sys.argv", ["build_features.py", "--force"])

        with pytest.raises(FeatureStoreCompatibilityError):
            main()

        autoencoder_called.assert_not_called()
        clusters_called.assert_not_called()


class TestReadOnlyModesUnaffected:
    """--stats/--analyze never call build_all_features at all, so they
    must remain unaffected by the compatibility gate."""

    def test_stats_mode_does_not_raise_on_legacy_store(self, monkeypatch):
        conn = _legacy_db()
        monkeypatch.setattr("pipeline.build_features.sqlite3.connect", lambda *a, **k: conn)
        monkeypatch.setattr("sys.argv", ["build_features.py", "--stats"])
        main()  # must not raise

    def test_analyze_mode_does_not_raise_on_legacy_store(self, monkeypatch):
        conn = _legacy_db()
        monkeypatch.setattr("pipeline.build_features.sqlite3.connect", lambda *a, **k: conn)
        monkeypatch.setattr("sys.argv", ["build_features.py", "--analyze"])
        main()  # must not raise

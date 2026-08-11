"""Tests for pipeline/feature_manifest.py (R4-2A).

Covers the controller-mandated test matrix items C, D, E, F, G, H, I, L:
  C. existing manifested compatible store -> compatibility gate passes
  D. incompatible manifest fingerprint -> blocked
  E. component dimension mismatch -> blocked (expressed as a fingerprint
     change, since dimension is part of the contract)
  F. incomplete/FAILED build -> cannot be used as compatible
  G. canonical manifest serialization is deterministic
  H. contract hash changes when meaningful component/vocab/config changes
  I. timestamp/build_id does NOT change the contract hash
  L. legacy store is never silently upgraded/fabricated into a compatible
     modern manifest
"""
from __future__ import annotations

import sqlite3

import pytest

from pipeline.feature_manifest import (
    ComponentAvailability,
    ComponentSpec,
    FeatureBuildManifest,
    FeatureStoreCompatibilityError,
    check_build_compatibility,
    get_active_manifest,
)


def _spec(
    name: str,
    dim: int = 10,
    availability=ComponentAvailability.ENABLED,
    unresolved_required_identities: tuple[str, ...] = (),
    **config,
) -> ComponentSpec:
    return ComponentSpec(
        name=name,
        availability=availability,
        encoder_version=f"{name}@1",
        expected_dim=dim,
        config_identity=config,
        unresolved_required_identities=unresolved_required_identities,
    )


def _manifest(components, **run_meta) -> FeatureBuildManifest:
    return FeatureBuildManifest(
        manifest_format_version=1,
        feature_store_contract_version=1,
        builder_contract_id="build_features@1",
        components=tuple(components),
        **run_meta,
    )


def _make_feature_builds_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE feature_builds (
            build_id      TEXT PRIMARY KEY,
            status        TEXT NOT NULL,
            manifest_json TEXT NOT NULL,
            fingerprint   TEXT NOT NULL,
            target_table  TEXT NOT NULL,
            created_at    TEXT NOT NULL DEFAULT (datetime('now')),
            completed_at  TEXT,
            row_count     INTEGER
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX idx_feature_builds_one_active "
        "ON feature_builds(status) WHERE status = 'ACTIVE'"
    )
    conn.commit()
    return conn


def _insert_build(
    conn: sqlite3.Connection,
    manifest: FeatureBuildManifest,
    *,
    build_id: str,
    status: str,
    manifest_status: str | None = None,
) -> None:
    """Insert a feature_builds row. `status` is the DB row's lifecycle
    column (what get_active_manifest() filters on); `manifest_status`
    (defaults to `status`) is the run-metadata status embedded *inside*
    the manifest JSON itself — kept as a separate parameter so tests can
    simulate a data-integrity mismatch between the two (e.g. a row marked
    ACTIVE in the table while its own manifest still says FAILED)."""
    embedded_status = manifest_status if manifest_status is not None else status
    manifest_with_meta = FeatureBuildManifest(
        **{**manifest.__dict__, "build_id": build_id, "status": embedded_status, "created_at": "2026-01-01T00:00:00"}
    )
    conn.execute(
        "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
        "VALUES (?, ?, ?, ?, 'title_features', ?)",
        (build_id, status, manifest_with_meta.to_json(), manifest_with_meta.fingerprint(), "2026-01-01T00:00:00"),
    )
    conn.commit()


# ── G. Deterministic serialization ──────────────────────


class TestDeterministicSerialization:
    def test_same_contract_same_fingerprint(self):
        m1 = _manifest([_spec("genre", 28), _spec("keyword", 500)])
        m2 = _manifest([_spec("genre", 28), _spec("keyword", 500)])
        assert m1.fingerprint() == m2.fingerprint()

    def test_component_order_does_not_affect_fingerprint(self):
        m1 = _manifest([_spec("genre", 28), _spec("keyword", 500)])
        m2 = _manifest([_spec("keyword", 500), _spec("genre", 28)])
        assert m1.fingerprint() == m2.fingerprint()

    def test_config_identity_dict_order_does_not_affect_fingerprint(self):
        c1 = ComponentSpec("genre", ComponentAvailability.ENABLED, expected_dim=28,
                            config_identity={"a": "1", "b": "2"})
        c2 = ComponentSpec("genre", ComponentAvailability.ENABLED, expected_dim=28,
                            config_identity={"b": "2", "a": "1"})
        assert _manifest([c1]).fingerprint() == _manifest([c2]).fingerprint()

    def test_json_roundtrip_preserves_fingerprint(self):
        m = _manifest([_spec("genre", 28)], build_id="b1", status="COMPLETE")
        restored = FeatureBuildManifest.from_json(m.to_json())
        assert restored.fingerprint() == m.fingerprint()


# ── I. Timestamp/build_id excluded from fingerprint ─────


class TestRunMetadataExcludedFromFingerprint:
    def test_build_id_does_not_change_fingerprint(self):
        components = [_spec("genre", 28)]
        m1 = _manifest(components, build_id="build-alpha", created_at="2026-01-01")
        m2 = _manifest(components, build_id="build-beta", created_at="2027-06-15")
        assert m1.fingerprint() == m2.fingerprint()

    def test_status_does_not_change_fingerprint(self):
        components = [_spec("genre", 28)]
        m1 = _manifest(components, status="BUILDING")
        m2 = _manifest(components, status="COMPLETE")
        assert m1.fingerprint() == m2.fingerprint()

    def test_row_count_does_not_change_fingerprint(self):
        components = [_spec("genre", 28)]
        m1 = _manifest(components, row_count=100)
        m2 = _manifest(components, row_count=999999)
        assert m1.fingerprint() == m2.fingerprint()


# ── H. Meaningful changes DO change the fingerprint ─────


class TestMeaningfulChangesChangeFingerprint:
    def test_dimension_change_changes_fingerprint(self):
        m1 = _manifest([_spec("genre", 28)])
        m2 = _manifest([_spec("genre", 340)])
        assert m1.fingerprint() != m2.fingerprint()

    def test_vocab_hash_change_changes_fingerprint(self):
        m1 = _manifest([_spec("genre", 28, vocab_hash="aaa")])
        m2 = _manifest([_spec("genre", 28, vocab_hash="bbb")])
        assert m1.fingerprint() != m2.fingerprint()

    def test_component_added_changes_fingerprint(self):
        m1 = _manifest([_spec("genre", 28)])
        m2 = _manifest([_spec("genre", 28), _spec("watch2vec", 64)])
        assert m1.fingerprint() != m2.fingerprint()

    def test_availability_change_changes_fingerprint(self):
        m1 = _manifest([_spec("watch2vec", 64, availability=ComponentAvailability.ENABLED)])
        m2 = _manifest([_spec("watch2vec", None, availability=ComponentAvailability.DISABLED)])
        assert m1.fingerprint() != m2.fingerprint()

    def test_encoder_version_change_changes_fingerprint(self):
        c1 = ComponentSpec("genre", ComponentAvailability.ENABLED, encoder_version="genre@1", expected_dim=28)
        c2 = ComponentSpec("genre", ComponentAvailability.ENABLED, encoder_version="genre@2", expected_dim=28)
        assert _manifest([c1]).fingerprint() != _manifest([c2]).fingerprint()


# ── L. Legacy store never silently fabricated as compatible ──


class TestLegacyStoreDetection:
    def test_no_feature_builds_table_is_legacy(self):
        """Today's production DB (schema v6) has no feature_builds table
        at all — must be treated as legacy, not error out ambiguously."""
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_features (tconst TEXT PRIMARY KEY)")
        conn.commit()
        assert get_active_manifest(conn) is None

    def test_empty_feature_builds_table_is_legacy(self):
        conn = _make_feature_builds_db()
        assert get_active_manifest(conn) is None

    def test_no_active_row_is_legacy_even_with_complete_builds(self):
        """A COMPLETE build that was never explicitly marked ACTIVE must
        not be silently treated as the active contract."""
        conn = _make_feature_builds_db()
        m = _manifest([_spec("genre", 28)])
        _insert_build(conn, m, build_id="b1", status="COMPLETE")
        assert get_active_manifest(conn) is None

    def test_legacy_store_fails_compatibility_check(self):
        conn = _make_feature_builds_db()
        requested = _manifest([_spec("genre", 340)])
        with pytest.raises(FeatureStoreCompatibilityError, match="LEGACY/UNMANIFESTED"):
            check_build_compatibility(conn, requested)


# ── C, D, E, F. Compatibility gate behavior ─────────────


class TestCompatibilityGate:
    def test_compatible_complete_active_store_passes(self):
        conn = _make_feature_builds_db()
        m = _manifest([_spec("genre", 340)])
        _insert_build(conn, m, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")
        requested = _manifest([_spec("genre", 340)])
        check_build_compatibility(conn, requested)  # must not raise

    def test_fingerprint_mismatch_blocked(self):
        conn = _make_feature_builds_db()
        active = _manifest([_spec("genre", 28)])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")
        requested = _manifest([_spec("genre", 340)])  # different dim -> different fingerprint
        with pytest.raises(FeatureStoreCompatibilityError, match="fingerprint"):
            check_build_compatibility(conn, requested)

    def test_dimension_mismatch_is_a_fingerprint_mismatch(self):
        """Dimension is part of the contract, so a dimension mismatch is
        expressed as (and caught by) the fingerprint check — this is the
        exact R4-1 scenario: stored genre_vector=28 vs current encoder=340."""
        conn = _make_feature_builds_db()
        active = _manifest([_spec("genre", 28)])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")
        requested = _manifest([_spec("genre", 340)])
        with pytest.raises(FeatureStoreCompatibilityError):
            check_build_compatibility(conn, requested)

    def test_building_status_blocked(self):
        conn = _make_feature_builds_db()
        active = _manifest([_spec("genre", 28)])
        _insert_build(conn, active, build_id="b1", status="ACTIVE")
        conn.execute("UPDATE feature_builds SET status='BUILDING' WHERE build_id='b1'")
        conn.commit()
        # get_active_manifest only looks at status='ACTIVE' rows, so a
        # row flipped to BUILDING is no longer found as active at all —
        # confirm this also fails closed (as a legacy/no-active-build case).
        requested = _manifest([_spec("genre", 28)])
        with pytest.raises(FeatureStoreCompatibilityError):
            check_build_compatibility(conn, requested)

    def test_incomplete_build_never_reaches_active_status_by_construction(self):
        """FAILED builds must never be marked ACTIVE — this is an
        application-level invariant (the unique partial index only
        prevents *two* ACTIVE rows, not a FAILED one becoming ACTIVE), so
        we test the resulting gate behavior on a build that WAS
        (incorrectly) marked ACTIVE in the table while its own manifest
        run-metadata still says FAILED — a data-integrity mismatch the
        gate must still catch, not trust the table row alone."""
        conn = _make_feature_builds_db()
        m = _manifest([_spec("genre", 28)])
        _insert_build(conn, m, build_id="b1", status="ACTIVE", manifest_status="FAILED")
        requested = _manifest([_spec("genre", 28)])
        with pytest.raises(FeatureStoreCompatibilityError, match="COMPLETE"):
            check_build_compatibility(conn, requested)

    def test_building_embedded_status_blocked_even_if_row_marked_active(self):
        """Same pattern as the FAILED case above, for BUILDING: a row
        marked ACTIVE in the table while its manifest run-metadata still
        says BUILDING (i.e. never actually finished) must be blocked,
        not trusted."""
        conn = _make_feature_builds_db()
        m = _manifest([_spec("genre", 28)])
        _insert_build(conn, m, build_id="b1", status="ACTIVE", manifest_status="BUILDING")
        requested = _manifest([_spec("genre", 28)])
        with pytest.raises(FeatureStoreCompatibilityError, match="COMPLETE"):
            check_build_compatibility(conn, requested)

    def test_only_one_active_build_enforced_by_schema(self):
        conn = _make_feature_builds_db()
        m1 = _manifest([_spec("genre", 28)])
        m2 = _manifest([_spec("genre", 340)])
        _insert_build(conn, m1, build_id="b1", status="ACTIVE")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_build(conn, m2, build_id="b2", status="ACTIVE")

    def test_error_message_never_suggests_force_as_a_fix(self):
        """R4-1 finding: --force must not be presented as a safe escape
        hatch from an incompatible store. The message may mention
        `--force` only to say it does NOT help."""
        conn = _make_feature_builds_db()
        requested = _manifest([_spec("genre", 340)])
        with pytest.raises(FeatureStoreCompatibilityError) as exc_info:
            check_build_compatibility(conn, requested)
        message = str(exc_info.value).lower()
        for bad_phrase in ("use --force", "re-run with --force", "rerun with --force", "just use --force"):
            assert bad_phrase not in message


# ── Lifecycle model — single source of truth ────────────
#
# R4-2A.1 controller closure: the chosen model is `feature_builds.status`
# ON THE BUILD ROW ITSELF (BUILDING|COMPLETE|FAILED|ACTIVE|RETIRED),
# enforced for the ACTIVE case by the partial unique index
# (idx_feature_builds_one_active). There is deliberately NO separate
# `feature_store_state`/`active_build_id` pointer table — the order's own
# guidance to "avoid two competing sources of truth" is satisfied by not
# introducing a second place that could disagree with `status='ACTIVE'`.
# get_active_manifest() reads status='ACTIVE' directly; nothing else
# needs to be kept in sync.


class TestLifecycleModelSingleSourceOfTruth:
    def test_no_competing_active_pointer_table_or_column_exists(self):
        """Static confirmation that no second "which build is active"
        mechanism was introduced anywhere in this batch's schema/code —
        status='ACTIVE' on feature_builds is the only source of truth."""
        import pathlib
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        for relpath in ("db_migrations.py", "pipeline/feature_manifest.py", "pipeline/feature_contract.py"):
            text = (repo_root / relpath).read_text()
            assert "feature_store_state" not in text
            assert "active_build_id" not in text

    def test_get_active_manifest_is_the_only_reader_of_active_state(self):
        """get_active_manifest() queries status='ACTIVE' directly — no
        intermediate pointer/state lookup exists to introduce drift."""
        import inspect
        from pipeline import feature_manifest
        source = inspect.getsource(feature_manifest.get_active_manifest)
        assert "status = 'ACTIVE'" in source or "status='ACTIVE'" in source


# ── Required-identity fail-closed rule (R4-2A.2) ────────
#
# The exact gap this closes: two manifests can be fingerprint-IDENTICAL
# while both carrying an unresolved ("not-computed") required identity —
# fingerprint equality was proven (read-only repro, no code changes at
# that point) to let such a pair pass check_build_compatibility(), which
# would incorrectly treat two builds with genuinely different (but both
# un-hashed) source populations as proven-compatible. The fix: any
# ENABLED component with a non-empty `unresolved_required_identities`
# blocks compatibility outright, checked BEFORE fingerprint comparison,
# for both the requested and the active manifest independently.

_UNRESOLVED = ("source_population_identity",)


class TestRequiredIdentityFailClosed:
    def test_a_active_unresolved_requested_unresolved_same_fingerprint_blocked(self):
        """The primary regression: both sides carry the identical
        unresolved sentinel and therefore fingerprint-match — must still
        BLOCK, not pass on fingerprint equality alone."""
        conn = _make_feature_builds_db()
        component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED, vocab="same-sentinel")
        active = _manifest([component])
        requested = _manifest([component])
        assert active.fingerprint() == requested.fingerprint()  # precondition: genuinely identical

        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")
        with pytest.raises(FeatureStoreCompatibilityError, match="not computed"):
            check_build_compatibility(conn, requested)

    def test_b_active_concrete_requested_unresolved_blocked(self):
        conn = _make_feature_builds_db()
        active_component = _spec("genre", 28, vocab="v1")  # resolved
        active = _manifest([active_component])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        requested_component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED, vocab="v1")
        requested = _manifest([requested_component])
        with pytest.raises(FeatureStoreCompatibilityError, match="not computed"):
            check_build_compatibility(conn, requested)

    def test_c_active_unresolved_requested_concrete_blocked(self):
        conn = _make_feature_builds_db()
        active_component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED, vocab="v1")
        active = _manifest([active_component])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        requested_component = _spec("genre", 28, vocab="v1")  # resolved
        requested = _manifest([requested_component])
        with pytest.raises(FeatureStoreCompatibilityError, match="not computed"):
            check_build_compatibility(conn, requested)

    def test_d_both_concrete_matching_identities_can_pass(self):
        """Once identities ARE concrete (empty unresolved_required_identities
        on both sides) and genuinely match, compatibility passes — the new
        gate must not become an unconditional block."""
        conn = _make_feature_builds_db()
        component = _spec("genre", 28, vocab_hash="deadbeef" * 8)  # resolved, real-looking hash
        active = _manifest([component])
        requested = _manifest([component])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        check_build_compatibility(conn, requested)  # must not raise

    def test_e_disabled_component_with_unresolved_identity_does_not_block(self):
        """A DISABLED component's unresolved identity is irrelevant to
        compatibility — it doesn't contribute to the store for this
        contract at all. Only ENABLED components' required identities
        are checked."""
        conn = _make_feature_builds_db()
        enabled_resolved = _spec("genre", 28, vocab="v1")
        disabled_unresolved = _spec(
            "watch2vec", None,
            availability=ComponentAvailability.DISABLED,
            unresolved_required_identities=_UNRESOLVED,
        )
        components = [enabled_resolved, disabled_unresolved]
        active = _manifest(components)
        requested = _manifest(components)
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        check_build_compatibility(conn, requested)  # must not raise

    def test_f_unresolved_identity_failure_mutates_nothing(self):
        conn = _make_feature_builds_db()
        component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED, vocab="same")
        active = _manifest([component])
        requested = _manifest([component])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        before = conn.total_changes
        with pytest.raises(FeatureStoreCompatibilityError):
            check_build_compatibility(conn, requested)
        assert conn.total_changes == before

    def test_g_error_message_names_the_real_problem_not_force(self):
        conn = _make_feature_builds_db()
        component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED, vocab="same")
        active = _manifest([component])
        requested = _manifest([component])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        with pytest.raises(FeatureStoreCompatibilityError) as exc_info:
            check_build_compatibility(conn, requested)
        message = str(exc_info.value)
        assert "not computed" in message
        assert "source" in message.lower() or "freshness" in message.lower()
        for bad_phrase in ("use --force", "re-run with --force", "rerun with --force", "just use --force"):
            assert bad_phrase not in message.lower()

    def test_requested_side_failure_does_not_mislabel_a_real_active_store_as_legacy(self):
        """R4-2A final commit correction: when the requested-side check
        fails, the active store was never queried — it must NOT be
        described as legacy/unmanifested (which claims something
        specific and false: that it was checked and found empty). This
        reproduction has a genuinely ACTIVE, COMPLETE, manifested store —
        the error message must say so was never checked, not that it's
        legacy."""
        conn = _make_feature_builds_db()
        component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED, vocab="same")
        active = _manifest([component])
        requested = _manifest([component])
        _insert_build(conn, active, build_id="b1", status="ACTIVE", manifest_status="COMPLETE")

        with pytest.raises(FeatureStoreCompatibilityError) as exc_info:
            check_build_compatibility(conn, requested)
        message = str(exc_info.value)
        assert "NOT CHECKED" in message
        assert "legacy" not in message.lower()
        assert "unmanifested" not in message.lower()

    def test_legacy_wording_still_correct_when_active_genuinely_absent(self):
        """The opposite case must keep its correct wording: when the
        requested side is resolved (no unresolved identities) and the
        active store genuinely has no manifest at all, the message must
        still say LEGACY/UNMANIFESTED — this diagnostic fix must not have
        blurred that distinct, still-valid case."""
        conn = _make_feature_builds_db()
        requested = _manifest([_spec("genre", 340)])  # no unresolved identities
        with pytest.raises(FeatureStoreCompatibilityError, match="LEGACY/UNMANIFESTED") as exc_info:
            check_build_compatibility(conn, requested)
        assert "NOT CHECKED" not in str(exc_info.value)

    def test_requested_checked_before_any_db_access(self):
        """The requested-side check needs no DB at all — proven by
        passing a connection with no feature_builds table whatsoever and
        confirming the error is about the unresolved identity, not about
        a legacy/missing table (i.e. the requested-side check really did
        run first, exactly as ordered)."""
        conn = sqlite3.connect(":memory:")  # no feature_builds table at all
        component = _spec("genre", 28, unresolved_required_identities=_UNRESOLVED)
        requested = _manifest([component])
        with pytest.raises(FeatureStoreCompatibilityError, match="not computed"):
            check_build_compatibility(conn, requested)

    def test_real_r4_2c_scenario_via_build_current_contract_manifest(self):
        """End-to-end with the actual project contract builder (not just
        hand-built ComponentSpecs) — this is the exact scenario the
        controller's read-only reproduction used, now proven blocked."""
        import json as json_module

        from db_migrations import apply_feature_store_schema
        from pipeline.feature_contract import build_current_contract_manifest

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT)")
        conn.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn.execute("CREATE TABLE user_taste_clusters (cluster_id INTEGER PRIMARY KEY, label TEXT, centroid BLOB, built_at TEXT)")
        conn.commit()
        apply_feature_store_schema(conn)

        requested = build_current_contract_manifest(conn)
        payload = json_module.loads(requested.to_json())
        payload["build_id"] = "b1"
        payload["status"] = "COMPLETE"
        payload["created_at"] = "2026-01-01T00:00:00"
        active = FeatureBuildManifest.from_json(json_module.dumps(payload))
        assert active.fingerprint() == requested.fingerprint()

        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
            "VALUES ('b1', 'ACTIVE', ?, ?, 'title_features', '2026-01-01T00:00:00')",
            (active.to_json(), active.fingerprint()),
        )
        conn.commit()

        with pytest.raises(FeatureStoreCompatibilityError, match="not computed"):
            check_build_compatibility(conn, requested)

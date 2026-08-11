"""
pipeline/feature_manifest.py — versioned, fingerprintable description of
what a `title_features` build actually contains (R4-2A).

Why this exists (R4-1/R4-1B forensic findings, see docs/CONTROLLER_HANDOFF.md):
the live production feature store is a single unmanifested 2026-08-09
build. `feature_metadata` persists only two TF-IDF vocabularies and an
empty Wikidata-QID index — nothing records which code version, source
snapshot, or component dimensions actually produced the stored vectors.
A plain, non-force `build_features.py` run was proven able to (a) persist
updated genre metadata before checking whether any row would change, and
(b) insert new rows at a different dimension than the 1,636,327 existing
ones — silently. This module is the fix: nothing may write to the feature
store without first proving, via a fingerprinted contract, that the
active store and the requested build agree on what a "compatible" store
looks like.

Two kinds of manifest fields, never conflated:

  CONTRACT fields
      Identity of *what the store means* — component list, per-component
      dimension/encoder version/vocabulary identity. Two builds with an
      identical contract are safely interchangeable data-wise. These
      fields, and only these, participate in `fingerprint()`.

  RUN METADATA fields
      Identity of *one build attempt* — build_id, timestamps, row count,
      status, best-effort Git SHA. These vary between every build, even
      of an identical contract, and must never change the fingerprint.

This module intentionally has no SQLite side effects beyond reading (it
never mutates `title_features`/`feature_metadata`) — writing manifests to
a persisted `feature_builds` table is `pipeline.feature_store_schema`'s
job (R4-2A schema, code+tests only this batch, not applied to production).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sqlite3
from dataclasses import dataclass, field
from enum import Enum

# ── Versioning ───────────────────────────────────────────

# Bump when this Python module's manifest *shape* changes (new dataclass
# fields, changed serialization) in a way old persisted JSON can't parse.
MANIFEST_FORMAT_VERSION = 1

# Bump when the conceptual feature-store CONTRACT changes shape (e.g. a
# component is added/removed from the store, not just re-encoded).
FEATURE_STORE_CONTRACT_VERSION = 1

# Identifies the encoding logic itself. Bump whenever build_features.py's
# vector-producing logic changes in a way that would produce a different
# vector for the same source data — not for unrelated bug fixes. This is
# the "builder code identity" the R4-1 handoff explicitly said must not
# rely solely on `git rev-parse HEAD` (dirty checkouts, no Git available).
BUILDER_CONTRACT_ID = "build_features@1"


class ComponentAvailability(str, Enum):
    """Distinguishes "this component was never computed for this build"
    from "this component was computed and happens to be a valid zero
    vector." A DISABLED/UNAVAILABLE component must never be silently
    treated as a meaningful zero-similarity signal by a scorer — that
    conflation is exactly what made watch2vec/nn_embedding's defects
    invisible in the R4-1 forensic pass (see scorers.py's
    `unavailable_components` parameter, added this batch)."""

    ENABLED = "enabled"
    DISABLED = "disabled"       # intentionally excluded from this contract
    UNAVAILABLE = "unavailable"  # legacy/unmanifested store, unknown state


@dataclass(frozen=True)
class ComponentSpec:
    """Contract identity for one `title_features` vector component."""

    name: str
    availability: ComponentAvailability
    encoder_version: str | None = None
    expected_dim: int | None = None
    dtype: str = "float32"
    # Free-form vocabulary/config identity hashes, e.g. {"vocab_hash": "..."}.
    # Deliberately a plain dict of strings, not arbitrary objects, so the
    # whole manifest stays JSON-serializable without a custom encoder.
    config_identity: dict[str, str] = field(default_factory=dict)
    # Names of `config_identity` keys that are REQUIRED for this component
    # (when ENABLED) to be treated as compatible, but whose value is
    # currently a not-computed placeholder rather than a real identity
    # (e.g. feature_contract.py's SOURCE_POPULATION_IDENTITY_NOT_COMPUTED
    # sentinel) — see check_build_compatibility()'s required-identity gate
    # below. Fingerprint equality alone is NOT sufficient when this is
    # non-empty: two manifests can carry the identical not-computed
    # sentinel for a required field and therefore fingerprint-match, even
    # though the two builds' actual (unhashed) source data may differ —
    # that must still fail closed, not be treated as proven-compatible.
    unresolved_required_identities: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "availability": self.availability.value,
            "encoder_version": self.encoder_version,
            "expected_dim": self.expected_dim,
            "dtype": self.dtype,
            "config_identity": dict(sorted(self.config_identity.items())),
            "unresolved_required_identities": sorted(self.unresolved_required_identities),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ComponentSpec":
        return cls(
            name=d["name"],
            availability=ComponentAvailability(d["availability"]),
            encoder_version=d.get("encoder_version"),
            expected_dim=d.get("expected_dim"),
            dtype=d.get("dtype", "float32"),
            config_identity=dict(d.get("config_identity", {})),
            unresolved_required_identities=tuple(d.get("unresolved_required_identities", ())),
        )


@dataclass(frozen=True)
class FeatureBuildManifest:
    """The full identity of one `title_features` build."""

    # ── Contract fields (participate in fingerprint()) ──
    manifest_format_version: int
    feature_store_contract_version: int
    builder_contract_id: str
    components: tuple[ComponentSpec, ...]
    # R4-2C.1: optional, semantic context beyond per-component identity —
    # currently used for the CORE build-wide row-universe identity
    # (identity_version/sha256/row_count). Deliberately OMITTED from
    # contract_dict()/to_json() entirely when falsy (None or {}), not
    # merely serialized as null — a manifest built before this field
    # existed, or one that never sets it, must fingerprint byte-for-byte
    # identically to before this field was added. Only a manifest that
    # actually supplies a non-empty build_context has its fingerprint
    # affected by it.
    build_context: dict | None = None

    # ── Run metadata (excluded from fingerprint()) ──
    build_id: str | None = None
    created_at: str | None = None
    completed_at: str | None = None
    row_count: int | None = None
    status: str | None = None  # BUILDING | COMPLETE | FAILED | ACTIVE | RETIRED
    failure_reason: str | None = None
    git_sha: str | None = None  # best-effort only, never load-bearing

    def component(self, name: str) -> ComponentSpec | None:
        for c in self.components:
            if c.name == name:
                return c
        return None

    def contract_dict(self) -> dict:
        """Only the fields that participate in the fingerprint, as a
        canonical (sorted-key) JSON-serializable structure. Component
        order never affects the result — components are sorted by name."""
        payload = {
            "manifest_format_version": self.manifest_format_version,
            "feature_store_contract_version": self.feature_store_contract_version,
            "builder_contract_id": self.builder_contract_id,
            "components": [
                c.to_dict() for c in sorted(self.components, key=lambda c: c.name)
            ],
        }
        if self.build_context:
            payload["build_context"] = dict(sorted(self.build_context.items()))
        return payload

    def fingerprint(self) -> str:
        """Deterministic SHA-256 hex digest over the contract fields only.
        Same contract -> same fingerprint, regardless of dict insertion
        order, build_id, or timestamps. A meaningful vocabulary/config/
        component change always changes it."""
        canonical = json.dumps(
            self.contract_dict(), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_json(self) -> str:
        """Full serialization including run metadata (for persistence)."""
        payload = self.contract_dict()
        # contract_dict() already omits build_context when falsy; the
        # full persisted record (unlike the fingerprinted payload)
        # always includes the run-metadata keys below, including a
        # present-but-None build_context so a reader can tell "this
        # manifest format supports build_context, and it happens to be
        # empty" apart from "this older manifest predates the field" —
        # though both currently deserialize identically via .get().
        payload.update(
            {
                "build_id": self.build_id,
                "created_at": self.created_at,
                "completed_at": self.completed_at,
                "row_count": self.row_count,
                "status": self.status,
                "failure_reason": self.failure_reason,
                "git_sha": self.git_sha,
            }
        )
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "FeatureBuildManifest":
        d = json.loads(raw)
        return cls(
            manifest_format_version=d["manifest_format_version"],
            feature_store_contract_version=d["feature_store_contract_version"],
            builder_contract_id=d["builder_contract_id"],
            components=tuple(
                ComponentSpec.from_dict(c) for c in d.get("components", [])
            ),
            build_context=d.get("build_context"),
            build_id=d.get("build_id"),
            created_at=d.get("created_at"),
            completed_at=d.get("completed_at"),
            row_count=d.get("row_count"),
            status=d.get("status"),
            failure_reason=d.get("failure_reason"),
            git_sha=d.get("git_sha"),
        )


# ── Compatibility gate ──────────────────────────────────


class FeatureStoreCompatibilityError(Exception):
    """Raised when a feature-store write was about to be attempted but the
    active store's build contract is unknown, incomplete, or does not
    fingerprint-match the requested build. No writer may run after this
    is raised — there is no partial/best-effort write path.

    `--force` is deliberately NOT an escape hatch from this error (R4-1
    found the legacy `--force` destroyed the active store outright before
    any safety check; that behavior is retired, see build_features.py).
    A full versioned/shadow build (R4-2C) is required to safely produce a
    new, self-describing, compatible store.
    """

    def __init__(
        self,
        reason: str,
        *,
        active_manifest: FeatureBuildManifest | None = None,
        requested_manifest: FeatureBuildManifest | None = None,
        active_not_checked: bool = False,
    ):
        """`active_not_checked=True` means the active store was never
        queried at all — used for the requested-side required-identity
        failure, which is deliberately diagnosed before any DB access.
        That is NOT the same claim as "the active store is legacy" (which
        means it WAS queried and found to have no manifest); conflating
        the two would mislabel a real manifested/ACTIVE store as legacy
        merely because the requested contract failed first."""
        self.reason = reason
        self.active_manifest = active_manifest
        self.requested_manifest = requested_manifest
        if active_manifest is not None:
            active_fp = active_manifest.fingerprint()
        elif active_not_checked:
            active_fp = "NOT CHECKED (requested contract invalid)"
        else:
            active_fp = "UNKNOWN (legacy/unmanifested store)"
        requested_fp = requested_manifest.fingerprint() if requested_manifest else "n/a"
        message = (
            f"Feature-store write refused: {reason}\n"
            f"  Active store fingerprint:    {active_fp}\n"
            f"  Requested build fingerprint: {requested_fp}\n"
            "A full versioned/shadow build is required to safely produce a "
            "compatible store (see R4-2C). Re-running with --force does not "
            "bypass this check."
        )
        super().__init__(message)


def _feature_builds_table_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
    ).fetchone()
    return row is not None


def get_active_manifest(conn: sqlite3.Connection) -> FeatureBuildManifest | None:
    """Return the persisted manifest for the currently ACTIVE feature
    build, or None if the store is LEGACY/UNMANIFESTED — no
    `feature_builds` table at all (e.g. today's production DB, schema
    v6), or no row currently marked ACTIVE.

    Deliberately never fabricates a manifest for a legacy store. A store
    with no recorded contract is unmanifested, full stop — its dimensions
    and vocabulary identity are only known via the R4-1 forensic
    diagnostic, not via this mechanism, and reusing those forensic
    findings here would let a legacy store silently "pass" a compatibility
    check it was never actually designed to satisfy.
    """
    if not _feature_builds_table_exists(conn):
        return None
    row = conn.execute(
        "SELECT manifest_json FROM feature_builds WHERE status = 'ACTIVE' "
        "ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return FeatureBuildManifest.from_json(row[0])


def _first_unresolved_required_identity(
    manifest: FeatureBuildManifest,
) -> ComponentSpec | None:
    """The first ENABLED component (in a fixed, deterministic name-sorted
    order) that still has one or more required identity fields unresolved
    (see `ComponentSpec.unresolved_required_identities`), or None if every
    enabled component's required identities are concrete.

    Only ENABLED components are checked — a DISABLED/UNAVAILABLE
    component's identity is irrelevant to compatibility by construction
    (it doesn't contribute to the store at all for this contract), so an
    unresolved identity there must never block a build.
    """
    for component in sorted(manifest.components, key=lambda c: c.name):
        if component.availability != ComponentAvailability.ENABLED:
            continue
        if component.unresolved_required_identities:
            return component
    return None


def check_build_compatibility(
    conn: sqlite3.Connection, requested: FeatureBuildManifest
) -> None:
    """The fail-closed pre-build gate. MUST be called before any feature
    writer executes (see build_features.py::build_all_features, which
    calls this as its first statement, before `_build_genre_vectors` or
    any other builder/metadata write).

    Raises FeatureStoreCompatibilityError unless:
      1. `requested`'s own enabled components have no unresolved required
         identities (checked first — this doesn't even need the DB);
      2. the active store's manifest exists (LEGACY/UNMANIFESTED always
         fails closed);
      3. the active manifest's enabled components likewise have no
         unresolved required identities;
      4. `feature_builds.status` for that row is 'ACTIVE' (the
         authoritative lifecycle state — see get_active_manifest) AND the
         manifest's own embedded run-metadata `status` field says
         'COMPLETE' (a consistency snapshot cross-check: a row that is
         ACTIVE in the table but whose own manifest disagrees is a
         data-integrity mismatch that must still fail closed, not be
         trusted because the table row alone looks right);
      5. the two manifests' contract fingerprints match.

    Fingerprint equality alone (step 5) is deliberately NOT sufficient:
    two manifests can carry the identical not-computed sentinel for a
    required identity field and therefore fingerprint-match even though
    the underlying (unhashed) source data may genuinely differ — steps 1
    and 3 catch that before fingerprint comparison is ever reached.
    """
    unresolved_requested = _first_unresolved_required_identity(requested)
    if unresolved_requested is not None:
        raise FeatureStoreCompatibilityError(
            f"the requested build's {unresolved_requested.name!r} component "
            f"has a required source/freshness identity that is not "
            f"computed yet ({unresolved_requested.unresolved_required_identities}) "
            "— fingerprint equality alone cannot prove compatibility while "
            "a required identity is unknown",
            requested_manifest=requested,
            active_not_checked=True,
        )

    active = get_active_manifest(conn)
    if active is None:
        raise FeatureStoreCompatibilityError(
            "the active title_features store has no persisted build "
            "manifest (LEGACY/UNMANIFESTED) — its contract cannot be "
            "verified compatible with the current builder",
            requested_manifest=requested,
        )

    unresolved_active = _first_unresolved_required_identity(active)
    if unresolved_active is not None:
        raise FeatureStoreCompatibilityError(
            f"the active build's {unresolved_active.name!r} component has "
            f"a required source/freshness identity that is not computed "
            f"({unresolved_active.unresolved_required_identities}) — "
            "fingerprint equality alone cannot prove compatibility while "
            "a required identity is unknown",
            active_manifest=active,
            requested_manifest=requested,
        )

    if active.status != "COMPLETE":
        raise FeatureStoreCompatibilityError(
            f"the active build's status is {active.status!r}, not COMPLETE",
            active_manifest=active,
            requested_manifest=requested,
        )
    if active.fingerprint() != requested.fingerprint():
        raise FeatureStoreCompatibilityError(
            "the active store's contract fingerprint does not match the "
            "current builder's requested contract",
            active_manifest=active,
            requested_manifest=requested,
        )


# ── Best-effort Git SHA (run metadata only, never load-bearing) ──


def capture_git_sha(cwd: str | None = None, timeout: float = 2.0) -> str | None:
    """Best-effort `git rev-parse HEAD`. Returns None on any failure (no
    Git installed, not a repo, timeout, dirty/detached edge cases) —
    callers must never treat this as a required identity source; it is
    optional run metadata, not part of the fingerprinted contract."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode == 0:
            sha = result.stdout.strip()
            return sha or None
    except Exception:
        return None
    return None

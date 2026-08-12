"""
pipeline/shadow_build.py — R4-2C.1: fresh CORE build manifest assembly +
shadow feature-generation orchestration.

CORE = genre, keyword, text, metadata, mood, quality, person.
EXPLICITLY EXCLUDED, structurally (no import, no call site anywhere in
this module): watch2vec, nn_embedding, taste clusters.

DISCOVERY vs BUILD, made airtight (R4-2C.1A controller closure #11): the
R4-2C.1 version of `_build_core_components()` re-ran `discover_genre_wd_
tfidf_fit()`/`discover_fresh_wd_qid_contract()`/`discover_keyword_tfidf_
fit()`/`discover_mood_tfidf_fit()`/`discover_metadata_lang_country_
contract()` against the LIVE database a second time during the BUILD
phase — meaning a build was never actually driven by its own persisted
manifest, only by "whatever fresh discovery happens to return right
now," which could differ from what was frozen at BUILDING time even
though the manifest claimed otherwise. Fixed: the BUILD phase now
reconstructs every coordinate contract EXCLUSIVELY from the persisted
`ComponentSpec`s already sitting in `manifest.components` (via
`GenreEncoderContract.from_component_spec()`, `TfidfDiscoveryResult.
from_serialized()`, `MetadataEncoderContract.from_component_spec()`) —
zero fresh coordinate-discovery calls happen inside `_build_core_
components()`. Discovery happens exactly once, in `discover_fresh_core_
build_manifest()`, before `BUILDING` is even inserted.

This module answers the five questions R4-2B deliberately left open:
  1. which exact source snapshot produced each component
     (pipeline.source_snapshot, consumed here);
  2. which exact title row universe belongs to the generation
     (RowUniverse, persisted into the manifest's `build_context` —
     R4-2C.1A controller closure #10 — not just held in memory);
  3. where new vectors are written so the active `title_features` store
     is never touched (`FeatureStoreTarget.shadow(build_id)` only —
     `.active()` is structurally unreachable through this module's
     public API, which never accepts a `target=` parameter at all);
  4. how a build generation is persisted/lifecycled (`feature_builds`,
     R4-2A schema, reused verbatim — no second lifecycle table; DB
     status and the manifest's own embedded status are kept in
     agreement by a single transition helper, R4-2C.1A controller
     closure #4);
  5. how source drift is detected (pre/post snapshot comparison) and how
     a shadow generation is validated before COMPLETE.

R4-2C.1A also closes: schema-install separation (§3 below), a distinct
CORE_SHADOW_BUILDER_CONTRACT_ID (this orchestration's own identity,
independent of the legacy per-component encoder version), DB-level
mutual exclusion between concurrent BUILDING generations (a partial
unique index, not application-level convention), chunked/streamed
writes and validation, and dtype read from the manifest rather than
hardcoded float32.

Scope note (unchanged): this module's orchestrator is CALLABLE
machinery, exercised only against scratch/test databases in this batch.
Running it against production is a separate R4-2C.2 decision.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import numpy as np

from config import (
    SENTENCE_MODEL_NAME,
    SENTENCE_MODEL_REVISION,
    TEXT_INPUT_RECIPE_VERSION,
    TEXT_NORMALIZE_EMBEDDINGS,
)
from db_lifecycle import shared_database_access
from pipeline.feature_contract import (
    DiscoveryState,
    GenreEncoderContract,
    MetadataEncoderContract,
    TfidfDiscoveryResult,
    build_current_contract_manifest,
    discover_fresh_wd_qid_contract,
    discover_genre_wd_tfidf_fit,
    discover_keyword_tfidf_fit,
    discover_metadata_lang_country_contract,
    discover_mood_tfidf_fit,
    genre_source_population_identity_versioned,
)
from pipeline.feature_manifest import ComponentSpec, FeatureBuildManifest
from pipeline.feature_store_target import FeatureStoreTarget
from pipeline.source_snapshot import (
    RowUniverse,
    SourceSnapshot,
    _dedup_sorted,
    compute_core_row_universe,
    compute_keyword_source_snapshot,
    compute_metadata_source_snapshot,
    compute_mood_source_snapshot,
    compute_person_source_snapshot,
    compute_quality_source_snapshot,
    compute_text_source_snapshot,
    hash_ordered_tconsts,
)

log = logging.getLogger(__name__)

CORE_COMPONENT_NAMES: tuple[str, ...] = (
    "genre", "keyword", "text", "metadata", "mood", "quality", "person",
)
EXCLUDED_COMPONENT_NAMES: tuple[str, ...] = ("watch2vec", "nn_embedding")

# R4-2C.1A (controller closure #14): identifies THIS orchestration's
# semantics (seven-component core scope, watch2vec/nn exclusion,
# zero-fill merge behavior, pre/post snapshot drift protection, shadow
# table layout, validation requirements) — independent of
# BUILDER_CONTRACT_ID ("build_features@1"), which still correctly
# identifies the underlying per-component ENCODING logic that this
# orchestrator reuses unchanged. A manifest built by this module always
# carries this builder_contract_id, never the legacy one, so the two
# are never confusable.
CORE_SHADOW_BUILDER_CONTRACT_ID = "core-shadow-build@1"

_SHADOW_INSERT_CHUNK_SIZE = 2000


class ShadowBuildError(RuntimeError):
    """Base class for every way a shadow build can legitimately refuse
    to proceed. Never raised for something that should have been an
    ordinary Python exception (a real bug) — those propagate as-is."""


class UnresolvedCoreManifestError(ShadowBuildError):
    """A core component's manifest still has an unresolved required
    identity after fresh discovery — fails closed rather than starting
    a build whose contract isn't actually fully known."""


class InvalidShadowTargetError(ShadowBuildError):
    """Raised when a caller (accidentally or otherwise) points the
    shadow orchestrator at the active store, or at an already-existing
    table/build_id."""


class FeatureStoreSchemaMissingError(ShadowBuildError):
    """Raised when the explicit-only feature-store schema
    (`db_migrations.apply_feature_store_schema`) has not been installed
    against this database yet. The shadow orchestrator deliberately
    does NOT install it itself (R4-2C.1A controller closure #3) — schema
    installation and shadow-build execution are two separate, separately
    authorizable operations. Call `db_migrations.apply_feature_store_
    schema(conn)` explicitly first (never against production without
    separate controller authorization)."""


class ShadowBuildBusyError(ShadowBuildError):
    """Raised when another build is currently BUILDING — enforced at
    the SQLite layer by a partial unique index on
    `feature_builds(status) WHERE status='BUILDING'`, not merely an
    application-level check-then-insert convention."""


class SourceDriftDetectedError(ShadowBuildError):
    """Raised when a post-build re-snapshot of any core source or the
    row universe differs from the pre-build snapshot the manifest was
    built against — the source data changed mid-build."""


class ShadowValidationError(ShadowBuildError):
    """Raised when the written shadow table fails structural
    validation."""


class ManifestConsistencyError(ShadowBuildError):
    """Raised when a `feature_builds` row's stored `status` and its own
    embedded `manifest_json.status` disagree, or when a status
    transition would (incorrectly) change the manifest's semantic
    fingerprint. This is the R4-2A invariant this module must never
    violate: database status is authoritative, but the manifest's
    status snapshot must agree with it."""


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


# R4-2C.1B controller closure #7: the exact shape
# db_migrations.apply_feature_store_schema() installs. A DB that has the
# feature_builds TABLE but predates a later _safe_add_column()/index
# addition (e.g. an older scratch DB, or a partially-applied schema
# install that failed partway through) must still be refused — table
# existence alone previously let a build proceed onto a schema that
# can't actually support the R4-2C.1A lifecycle (no failure_reason
# column to persist into, no BUILDING mutual-exclusion index to race
# against). This is a READ-ONLY compatibility check: it never adds the
# missing column/index itself — that remains
# db_migrations.apply_feature_store_schema(conn)'s job, called
# explicitly by the operator, never auto-repaired here.
_REQUIRED_FEATURE_BUILDS_COLUMNS = (
    "build_id", "status", "manifest_json", "fingerprint", "target_table",
    "created_at", "completed_at", "row_count", "failure_reason",
)
# R4-2C.1C (controller closure #2): (index_name, required WHERE-clause
# status literal) for each lifecycle mutual-exclusion index this schema
# depends on. Checking that an index of this NAME exists is not enough
# — the safety invariant depends on it being UNIQUE, PARTIAL, indexing
# exactly `status`, and carrying exactly this predicate; a same-named
# index missing any of those properties would silently fail to enforce
# the invariant it's named after.
_REQUIRED_LIFECYCLE_STATUS_INDEXES = (
    ("idx_feature_builds_one_active", "ACTIVE"),
    ("idx_feature_builds_one_building", "BUILDING"),
)


def _verify_lifecycle_status_index(conn: sqlite3.Connection, index_name: str, expected_status: str) -> None:
    """READ ONLY. Verifies *index_name* is genuinely a UNIQUE PARTIAL
    index on `feature_builds(status)` restricted to
    `status = <expected_status>` — not merely present under the right
    name. Inspects `PRAGMA index_list`/`PRAGMA index_info` for
    existence/uniqueness/partiality/column, and `sqlite_master.sql`
    (the actual CREATE INDEX text SQLite stored) for the predicate,
    since neither PRAGMA exposes a partial index's WHERE clause."""
    index_rows = {
        row[1]: row for row in conn.execute("PRAGMA index_list(feature_builds)")
    }
    row = index_rows.get(index_name)
    if row is None:
        raise FeatureStoreSchemaMissingError(
            f"feature_builds is missing required index {index_name!r} — this "
            f"looks like an older/partial schema install; call "
            f"db_migrations.apply_feature_store_schema(conn) explicitly to "
            f"bring it up to date (never auto-repaired by this orchestrator)"
        )
    # PRAGMA index_list columns: (seq, name, unique, origin, partial)
    is_unique, is_partial = row[2], row[4]
    if not is_unique:
        raise FeatureStoreSchemaMissingError(
            f"feature_builds index {index_name!r} exists but is not UNIQUE — "
            f"the one-{expected_status}-row lifecycle invariant depends on "
            f"uniqueness, not merely an index of this name; call "
            f"db_migrations.apply_feature_store_schema(conn) explicitly on a "
            f"correctly-shaped schema instead of repairing this one"
        )
    if not is_partial:
        raise FeatureStoreSchemaMissingError(
            f"feature_builds index {index_name!r} exists and is UNIQUE but is "
            f"not PARTIAL — a full-table unique index on `status` would "
            f"forbid more than one row of ANY given status entirely, not "
            f"just enforce at-most-one-{expected_status}; this is not the "
            f"schema db_migrations.apply_feature_store_schema(conn) installs"
        )
    indexed_columns = [
        info_row[2] for info_row in conn.execute(f"PRAGMA index_info({index_name})")
    ]
    if indexed_columns != ["status"]:
        raise FeatureStoreSchemaMissingError(
            f"feature_builds index {index_name!r} is UNIQUE and PARTIAL but "
            f"indexes column(s) {indexed_columns!r}, not exactly ['status'] — "
            f"this cannot enforce the one-{expected_status}-row invariant"
        )
    sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index_name,),
    ).fetchone()
    index_sql = (sql_row[0] or "") if sql_row else ""
    normalized_sql = " ".join(index_sql.split()).lower()
    expected_predicate = f"where status = '{expected_status.lower()}'"
    if expected_predicate not in normalized_sql:
        raise FeatureStoreSchemaMissingError(
            f"feature_builds index {index_name!r} is UNIQUE, PARTIAL, and "
            f"indexes `status`, but its predicate does not match the required "
            f"WHERE status = '{expected_status}' — found: {index_sql!r}"
        )


def require_feature_store_schema(conn: sqlite3.Connection) -> None:
    """Fails closed if the explicit-only feature-store schema hasn't
    been installed, OR has been installed at an older/partial shape
    that predates a required column, OR carries a same-named but
    semantically malformed (non-unique/non-partial/wrong-column/
    wrong-predicate) lifecycle index. Called first, before any
    lifecycle row, shadow table, or vector computation. Read-only: never
    auto-repairs a partial/malformed schema — call
    db_migrations.apply_feature_store_schema(conn) explicitly instead."""
    if not _table_exists(conn, "feature_builds"):
        raise FeatureStoreSchemaMissingError(
            "feature_builds table does not exist — call "
            "db_migrations.apply_feature_store_schema(conn) explicitly "
            "before attempting a shadow build (never auto-installed by "
            "this orchestrator)"
        )
    existing_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(feature_builds)")
    }
    missing_columns = [
        name for name in _REQUIRED_FEATURE_BUILDS_COLUMNS if name not in existing_columns
    ]
    if missing_columns:
        raise FeatureStoreSchemaMissingError(
            f"feature_builds table exists but is missing required column(s) "
            f"{missing_columns!r} — this looks like an older/partial schema "
            f"install; call db_migrations.apply_feature_store_schema(conn) "
            f"explicitly to bring it up to date (never auto-repaired by "
            f"this orchestrator)"
        )
    for index_name, expected_status in _REQUIRED_LIFECYCLE_STATUS_INDEXES:
        _verify_lifecycle_status_index(conn, index_name, expected_status)


# ── Source snapshots, bundled ────────────────────────────────────────


@dataclass(frozen=True)
class CoreSourceSnapshots:
    genre: str  # genre_source_population_identity_versioned's "version:sha256"
    keyword: SourceSnapshot
    mood: SourceSnapshot
    text: SourceSnapshot
    metadata: SourceSnapshot
    quality: SourceSnapshot
    person: SourceSnapshot
    row_universe: RowUniverse


def compute_core_source_snapshots(conn: sqlite3.Connection) -> CoreSourceSnapshots:
    """READ ONLY. Computes every CORE component's source snapshot plus
    the build row universe."""
    return CoreSourceSnapshots(
        genre=genre_source_population_identity_versioned(conn),
        keyword=compute_keyword_source_snapshot(conn),
        mood=compute_mood_source_snapshot(conn),
        text=compute_text_source_snapshot(conn),
        metadata=compute_metadata_source_snapshot(conn),
        quality=compute_quality_source_snapshot(conn),
        person=compute_person_source_snapshot(conn),
        row_universe=compute_core_row_universe(conn),
    )


def discover_fresh_core_build_manifest(
    conn: sqlite3.Connection, snapshots: CoreSourceSnapshots,
) -> FeatureBuildManifest:
    """READ ONLY. Assembles a fully-resolved `FeatureBuildManifest` for
    the seven CORE components, using R4-2B's DISCOVER-FRESH coordinate
    discovery plus the supplied `CoreSourceSnapshots`. watch2vec/
    nn_embedding are DISABLED, not merely omitted. The manifest's
    `builder_contract_id` is set to `CORE_SHADOW_BUILDER_CONTRACT_ID`
    (this orchestration's own identity) and `build_context` carries the
    row-universe identity — both participate in the fingerprint, so
    this manifest is never confusable with a legacy `build_features@1`
    manifest even if every component happened to match.

    Fails closed (`UnresolvedCoreManifestError`) if any CORE component
    still carries an unresolved required identity after assembly.
    """
    metadata_contract = replace(
        discover_metadata_lang_country_contract(conn),
        source_population_identity=snapshots.metadata.identity(),
    )
    manifest = build_current_contract_manifest(
        conn,
        watch2vec_enabled=False,
        nn_embedding_enabled=False,
        genre_source_population_identity=snapshots.genre,
        genre_wd_tfidf_fit=discover_genre_wd_tfidf_fit(conn),
        genre_fresh_wd_qid_vocab=discover_fresh_wd_qid_contract(conn),
        keyword_tfidf_fit=discover_keyword_tfidf_fit(conn),
        keyword_source_population_identity=snapshots.keyword.identity(),
        mood_tfidf_fit=discover_mood_tfidf_fit(conn),
        mood_source_population_identity=snapshots.mood.identity(),
        text_source_population_identity=snapshots.text.identity(),
        metadata_contract=metadata_contract,
        quality_source_population_identity=snapshots.quality.identity(),
        person_source_population_identity=snapshots.person.identity(),
    )
    for component in manifest.components:
        if component.name in CORE_COMPONENT_NAMES and component.unresolved_required_identities:
            raise UnresolvedCoreManifestError(
                f"core component {component.name!r} still has unresolved required "
                f"identities after fresh discovery: {component.unresolved_required_identities}"
            )
    manifest = replace(
        manifest,
        builder_contract_id=CORE_SHADOW_BUILDER_CONTRACT_ID,
        build_context={
            "core_row_universe_identity_version": snapshots.row_universe.identity_version,
            "core_row_universe_sha256": snapshots.row_universe.sha256,
            "core_row_universe_row_count": snapshots.row_universe.row_count,
        },
    )
    return manifest


# ── Shadow table schema (mirrors title_features' columns) ───────────

_SHADOW_TABLE_COLUMNS = (
    "tconst          TEXT PRIMARY KEY",
    "genre_vector    BLOB",
    "keyword_vector  BLOB",
    "text_embedding  BLOB",
    "metadata_vector BLOB",
    "person_set      TEXT",
    "mood_vector     BLOB",
    "quality_vector  BLOB",
    "nn_embedding    BLOB",
    "watch2vec       BLOB",
    "built_at        TEXT",
)


def _create_shadow_table(conn: sqlite3.Connection, table_name: str) -> None:
    columns_sql = ",\n            ".join(_SHADOW_TABLE_COLUMNS)
    conn.execute(f"CREATE TABLE {table_name} (\n            {columns_sql}\n        )")


def _drop_table_if_exists(conn: sqlite3.Connection, table_name: str) -> None:
    conn.execute(f"DROP TABLE IF EXISTS {table_name}")


def _to_blob(arr: np.ndarray) -> bytes:
    return arr.astype(np.float32).tobytes()


# ── BUILD phase: reconstruct contracts from the PERSISTED manifest ──


def _verify_text_component_matches_current_builder(component: ComponentSpec) -> None:
    """R4-2C.1A (controller closure #13): `_build_text_embeddings()`
    doesn't accept an injected contract (R4-2B.2 made its model/
    revision pin unconditional, not contract-optional) — so instead of
    injecting, this verifies the PERSISTED manifest's text identity
    still matches what the current builder would actually do. A
    mismatch (a manifest built under a different model/revision/input
    recipe than what's live in this codebase right now) fails closed
    rather than silently building with today's config regardless of
    what the frozen manifest claims."""
    ci = component.config_identity
    mismatches = []
    if ci.get("model_name") != SENTENCE_MODEL_NAME:
        mismatches.append(f"model_name: manifest={ci.get('model_name')!r} current={SENTENCE_MODEL_NAME!r}")
    if ci.get("model_revision_identity") != SENTENCE_MODEL_REVISION:
        mismatches.append(
            f"model_revision_identity: manifest={ci.get('model_revision_identity')!r} "
            f"current={SENTENCE_MODEL_REVISION!r}"
        )
    if ci.get("text_input_recipe_version") != TEXT_INPUT_RECIPE_VERSION:
        mismatches.append(
            f"text_input_recipe_version: manifest={ci.get('text_input_recipe_version')!r} "
            f"current={TEXT_INPUT_RECIPE_VERSION!r}"
        )
    current_normalize = str(TEXT_NORMALIZE_EMBEDDINGS).lower()
    if ci.get("normalize_embeddings") != current_normalize:
        mismatches.append(
            f"normalize_embeddings: manifest={ci.get('normalize_embeddings')!r} "
            f"current={current_normalize!r} (this changes embedding geometry — "
            f"cosine vs. dot-product similarity are not interchangeable across it)"
        )
    if mismatches:
        raise ShadowBuildError(
            "text component's persisted manifest identity does not match what the "
            "current builder would actually produce — refusing to silently substitute "
            "today's config for a differently-pinned frozen manifest: " + "; ".join(mismatches)
        )


def _build_core_components(conn: sqlite3.Connection, manifest: FeatureBuildManifest) -> dict:
    """Invokes each CORE builder with its contract RECONSTRUCTED FROM
    THE PERSISTED MANIFEST — zero fresh coordinate-discovery calls
    happen in this function. Never watch2vec/nn_embedding/taste-cluster
    routines (not imported, not called, structurally absent here)."""
    from pipeline.build_features import (
        _build_genre_vectors,
        _build_keyword_vectors,
        _build_metadata_vectors,
        _build_mood_vectors,
        _build_person_sets,
        _build_quality_vectors,
        _build_text_embeddings,
    )

    genre_component = manifest.component("genre")
    genre_contract = GenreEncoderContract.from_component_spec(genre_component)
    genre_vectors, _genre_names = _build_genre_vectors(conn, contract=genre_contract)

    keyword_component = manifest.component("keyword")
    keyword_ci = keyword_component.config_identity
    keyword_tfidf = TfidfDiscoveryResult.from_serialized(
        state=keyword_ci["keyword_tfidf_state"],
        ordered_terms_json=keyword_ci["keyword_tfidf_vocab_ordered_json"],
        params_json=keyword_ci["keyword_tfidf_params_json"],
    )
    keyword_vectors, keyword_dim = _build_keyword_vectors(conn, contract=keyword_tfidf)

    mood_component = manifest.component("mood")
    mood_ci = mood_component.config_identity
    mood_tfidf = TfidfDiscoveryResult.from_serialized(
        state=mood_ci["mood_tfidf_state"],
        ordered_terms_json=mood_ci["mood_tfidf_vocab_ordered_json"],
        params_json=mood_ci["mood_tfidf_params_json"],
    )
    mood_vectors, mood_dim = _build_mood_vectors(conn, contract=mood_tfidf)

    metadata_component = manifest.component("metadata")
    metadata_contract = MetadataEncoderContract.from_component_spec(metadata_component)
    metadata_vectors, metadata_dim = _build_metadata_vectors(conn, contract=metadata_contract)

    text_component = manifest.component("text")
    _verify_text_component_matches_current_builder(text_component)
    text_vectors, text_dim = _build_text_embeddings(conn)

    quality_vectors, quality_dim = _build_quality_vectors(conn)
    person_sets = _build_person_sets(conn)

    return {
        "genre": (genre_vectors, genre_component.expected_dim),
        "keyword": (keyword_vectors, keyword_dim),
        "text": (text_vectors, text_dim),
        "metadata": (metadata_vectors, metadata_dim),
        "mood": (mood_vectors, mood_dim),
        "quality": (quality_vectors, quality_dim),
        "person": (person_sets, None),
    }


def _ordered_builder_tconst_stream(component_data: dict):
    """R4-2C.1B (controller closure #4): the ONE shared implementation
    of "the deduped, sorted union of all seven builders' own dict
    keys" — used by BOTH the pre-write population check and the actual
    merge/write, each calling this fresh rather than either one
    building (and the other reusing) a single materialized combined
    structure. `sorted(dict.keys())` per component is unavoidable
    (Python dicts aren't sorted) but is bounded by THAT component's own
    population — the same dictionaries the existing per-component
    builders already return (unchanged, out of this closure's scope,
    per the controller's explicit allowance) — not an ADDITIONAL
    full-universe copy. `heapq.merge` + `_dedup_sorted` then combine
    the seven pre-sorted lists in O(7) merge-heap memory, exactly
    mirroring `source_snapshot.compute_core_row_universe`'s own
    algorithm so the two can never silently disagree on tie-breaking/
    dedup semantics."""
    sorted_key_lists = [
        sorted(component_data[name][0].keys()) for name in CORE_COMPONENT_NAMES
    ]
    return _dedup_sorted(heapq.merge(*sorted_key_lists))


def _verify_builder_population_matches_manifest(
    component_data: dict, manifest: FeatureBuildManifest,
) -> None:
    """R4-2C.1A (controller closure #19): computed BEFORE any shadow
    row is written. If the seven builders' own union of tconsts
    disagrees with the row-universe identity frozen into the manifest
    at discovery time, that is a real contract/population-mirror bug
    (source_snapshot's population helpers disagreeing with the
    builders' own row-selection logic) — caught here, before spending
    the time/IO to write a shadow generation that could never have
    validated correctly anyway. Does not return the stream — callers
    that also need to iterate the ordered union (the actual writer)
    call `_ordered_builder_tconst_stream` again themselves, fresh,
    rather than this function materializing and handing back a list."""
    digest, count = hash_ordered_tconsts(_ordered_builder_tconst_stream(component_data))

    build_context = manifest.build_context or {}
    expected_hash = build_context.get("core_row_universe_sha256")
    expected_count = build_context.get("core_row_universe_row_count")
    if digest != expected_hash or count != expected_count:
        raise ShadowValidationError(
            f"builder-produced row union ({count} tconsts) does not match the "
            f"manifest's frozen row universe ({expected_count} tconsts) — refusing "
            "to write a shadow generation that could not validate correctly"
        )


def _merge_and_store(
    conn: sqlite3.Connection,
    table_name: str,
    component_data: dict,
) -> int:
    """Merges the seven CORE component dicts into `table_name` in
    CHUNKS (R4-2C.1A controller closure #15) — never one giant
    in-memory batch before a single `executemany()`. Zero-fallback
    BLOBs are precomputed exactly once, not reserialized per row.
    `watch2vec`/`nn_embedding` are always NULL. Consumes
    `_ordered_builder_tconst_stream` directly — no separate
    full-universe list is passed in or held (R4-2C.1B controller
    closure #4)."""
    genre_vectors, genre_dim = component_data["genre"]
    keyword_vectors, keyword_dim = component_data["keyword"]
    text_vectors, text_dim = component_data["text"]
    metadata_vectors, metadata_dim = component_data["metadata"]
    mood_vectors, mood_dim = component_data["mood"]
    quality_vectors, quality_dim = component_data["quality"]
    person_sets, _ = component_data["person"]

    zero_genre_blob = _to_blob(np.zeros(genre_dim, dtype=np.float32)) if genre_dim else None
    zero_keyword_blob = _to_blob(np.zeros(keyword_dim, dtype=np.float32)) if keyword_dim else None
    zero_text_blob = _to_blob(np.zeros(text_dim, dtype=np.float32)) if text_dim else None
    zero_metadata_blob = _to_blob(np.zeros(metadata_dim, dtype=np.float32)) if metadata_dim else None
    zero_mood_blob = _to_blob(np.zeros(mood_dim, dtype=np.float32)) if mood_dim else None
    zero_quality_blob = _to_blob(np.zeros(quality_dim, dtype=np.float32)) if quality_dim else None

    now = datetime.now(UTC).isoformat()
    insert_sql = f"""
        INSERT INTO {table_name}
            (tconst, genre_vector, keyword_vector, text_embedding, metadata_vector,
             person_set, mood_vector, quality_vector, nn_embedding, watch2vec, built_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    total = 0
    chunk = []
    for t in _ordered_builder_tconst_stream(component_data):
        gv = genre_vectors.get(t)
        kv = keyword_vectors.get(t)
        tv = text_vectors.get(t)
        mv = metadata_vectors.get(t)
        mov = mood_vectors.get(t)
        qv = quality_vectors.get(t)
        ps = person_sets.get(t)

        chunk.append((
            t,
            _to_blob(gv) if gv is not None else zero_genre_blob,
            _to_blob(kv) if kv is not None else zero_keyword_blob,
            _to_blob(tv) if tv is not None else zero_text_blob,
            _to_blob(mv) if mv is not None else zero_metadata_blob,
            json.dumps(ps) if ps else None,
            _to_blob(mov) if mov is not None else zero_mood_blob,
            _to_blob(qv) if qv is not None else zero_quality_blob,
            None,  # nn_embedding: never computed by the core shadow orchestrator
            None,  # watch2vec: never computed by the core shadow orchestrator
            now,
        ))
        if len(chunk) >= _SHADOW_INSERT_CHUNK_SIZE:
            conn.executemany(insert_sql, chunk)
            total += len(chunk)
            chunk = []

    if chunk:
        conn.executemany(insert_sql, chunk)
        total += len(chunk)

    return total


# ── Validation (streamed, dtype from manifest, NULL=corruption) ─────


def _validate_shadow_table(
    conn: sqlite3.Connection,
    table_name: str,
    manifest: FeatureBuildManifest,
) -> None:
    """FULL (not sampled), streamed (not `.fetchall()`'d) structural
    validation. Raises ShadowValidationError on the first failure
    found; never marks COMPLETE without this passing."""
    build_context = manifest.build_context or {}
    expected_count = build_context.get("core_row_universe_row_count")
    expected_hash = build_context.get("core_row_universe_sha256")

    prev_tconst = None
    ordered_cursor = conn.execute(f"SELECT tconst FROM {table_name} ORDER BY tconst")

    def _tconst_stream():
        nonlocal prev_tconst
        for (tconst,) in ordered_cursor:
            if tconst == prev_tconst:
                raise ShadowValidationError(f"{table_name}: duplicate tconst {tconst!r}")
            prev_tconst = tconst
            yield tconst

    stored_hash, stored_count = hash_ordered_tconsts(_tconst_stream())
    if stored_count != expected_count:
        raise ShadowValidationError(
            f"row count {stored_count} does not match expected row-universe count {expected_count}"
        )
    if stored_hash != expected_hash:
        raise ShadowValidationError(
            "stored tconst universe does not match the expected row-universe hash "
            "(same count, different membership)"
        )

    unexpected = conn.execute(
        f"SELECT COUNT(*) FROM {table_name} WHERE watch2vec IS NOT NULL OR nn_embedding IS NOT NULL"
    ).fetchone()[0]
    if unexpected:
        raise ShadowValidationError(
            f"{unexpected} row(s) have a non-NULL watch2vec/nn_embedding value — "
            "the core shadow orchestrator must never compute either"
        )

    dense_columns = {
        "genre": "genre_vector",
        "keyword": "keyword_vector",
        "text": "text_embedding",
        "metadata": "metadata_vector",
        "mood": "mood_vector",
        "quality": "quality_vector",
    }
    for component_name, column in dense_columns.items():
        component = manifest.component(component_name)
        if component.expected_dim is None or not component.expected_dim:
            continue
        try:
            dtype = np.dtype(component.dtype)
        except TypeError as exc:
            raise ShadowValidationError(
                f"{component_name}: unrecognized manifest dtype {component.dtype!r}"
            ) from exc
        expected_bytes = component.expected_dim * dtype.itemsize
        # Streamed: one row at a time via the cursor's own iteration,
        # never .fetchall()'d into a single Python list of BLOBs.
        for tconst, blob in conn.execute(f"SELECT tconst, {column} FROM {table_name}"):
            if blob is None:
                # R4-2C.1A (controller closure #18): an ENABLED,
                # positive-dimension core component always supplies a
                # real (possibly zero) vector at merge time — NULL here
                # means storage corruption, not a legitimate "no
                # evidence" state, and must fail validation rather than
                # being silently skipped.
                raise ShadowValidationError(
                    f"{component_name}[{tconst}]: NULL blob for an ENABLED, "
                    f"positive-dimension ({component.expected_dim}) component — "
                    "the merge always supplies a real (possibly zero) vector, so "
                    "NULL indicates storage corruption, not missing evidence"
                )
            if len(blob) != expected_bytes:
                raise ShadowValidationError(
                    f"{component_name}[{tconst}]: byte length {len(blob)} != "
                    f"expected {expected_bytes} for dim {component.expected_dim} dtype {dtype}"
                )
            arr = np.frombuffer(blob, dtype=dtype)
            if not np.all(np.isfinite(arr)):
                raise ShadowValidationError(
                    f"{component_name}[{tconst}]: contains non-finite values"
                )

    for tconst, ps_json in conn.execute(f"SELECT tconst, person_set FROM {table_name}"):
        if ps_json is None:
            continue
        try:
            parsed = json.loads(ps_json)
        except json.JSONDecodeError as exc:
            raise ShadowValidationError(f"person[{tconst}]: invalid JSON: {exc}") from exc
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ShadowValidationError(f"person[{tconst}]: expected a JSON list of strings")


# ── feature_builds lifecycle (DB status / manifest status kept in sync) ──


def _insert_building_row(
    conn: sqlite3.Connection, build_id: str, manifest: FeatureBuildManifest, target: FeatureStoreTarget,
) -> None:
    run_manifest = replace(manifest, build_id=build_id, status="BUILDING", failure_reason=None)
    try:
        conn.execute(
            "INSERT INTO feature_builds (build_id, status, manifest_json, fingerprint, target_table, created_at) "
            "VALUES (?, 'BUILDING', ?, ?, ?, datetime('now'))",
            (build_id, run_manifest.to_json(), run_manifest.fingerprint(), target.table_name),
        )
    except sqlite3.IntegrityError as exc:
        # SQLite's own message names the exact column the violated
        # UNIQUE constraint is defined over — "feature_builds.status"
        # for the partial one-BUILDING-row index, "feature_builds.
        # build_id" for the primary key. Matched precisely (not a broad
        # substring) so the two failure modes are never conflated.
        message = str(exc)
        if message == "UNIQUE constraint failed: feature_builds.status":
            raise ShadowBuildBusyError(
                "another build is currently BUILDING — at most one BUILDING "
                "generation is allowed at a time (DB-enforced)"
            ) from exc
        if message == "UNIQUE constraint failed: feature_builds.build_id":
            raise InvalidShadowTargetError(f"build_id {build_id!r} already exists in feature_builds") from exc
        raise


def transition_feature_build_status(
    conn: sqlite3.Connection,
    build_id: str,
    *,
    to_status: str,
    row_count: int | None = None,
    failure_reason: str | None = None,
) -> None:
    """R4-2C.1A (controller closure #4): the ONLY way this module
    changes a build's lifecycle status — keeps `feature_builds.status`
    (DB-authoritative) and the manifest's own embedded `status` field in
    permanent agreement, and proves the semantic contract fingerprint is
    unchanged by the transition (only run-metadata may change)."""
    row = conn.execute(
        "SELECT manifest_json, fingerprint, status FROM feature_builds WHERE build_id = ?",
        (build_id,),
    ).fetchone()
    if row is None:
        raise ManifestConsistencyError(f"no feature_builds row for build_id={build_id!r}")
    manifest_json, stored_fingerprint, db_status = row

    manifest = FeatureBuildManifest.from_json(manifest_json)
    if manifest.status != db_status:
        raise ManifestConsistencyError(
            f"build {build_id!r}: feature_builds.status={db_status!r} but the "
            f"manifest's own embedded status={manifest.status!r} — these must "
            "already agree before any further transition is attempted"
        )
    if manifest.fingerprint() != stored_fingerprint:
        raise ManifestConsistencyError(
            f"build {build_id!r}: stored fingerprint disagrees with the parsed "
            "manifest's own computed fingerprint — refusing to transition"
        )

    new_manifest = replace(manifest, status=to_status, failure_reason=failure_reason)
    if new_manifest.fingerprint() != stored_fingerprint:
        raise ManifestConsistencyError(
            f"build {build_id!r}: a status transition unexpectedly changed the "
            "semantic contract fingerprint — status/failure_reason must be run "
            "metadata only"
        )

    conn.execute(
        "UPDATE feature_builds SET status = ?, manifest_json = ?, row_count = ?, "
        "completed_at = datetime('now'), failure_reason = ? WHERE build_id = ?",
        (to_status, new_manifest.to_json(), row_count, failure_reason, build_id),
    )


# ── Orchestrator ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class ShadowBuildResult:
    build_id: str
    status: str  # "COMPLETE" | "FAILED"
    target_table: str
    row_count: int | None
    failure_reason: str | None


def build_core_shadow_features(
    conn: sqlite3.Connection, build_id: str, *, db_path: str | None = None,
) -> ShadowBuildResult:
    """The R4-2C.1 orchestrator. Requires the feature-store schema to
    already be installed (`require_feature_store_schema` — never
    installs it itself). Participates in `db_lifecycle`'s SHARED lock
    so a concurrent canonical rebuild (EXCLUSIVE) cannot race this
    build. Concurrent *shadow* builds against each other are serialized
    at the SQLite layer by a partial unique index on
    `feature_builds(status) WHERE status='BUILDING'` — a second build
    attempted while one is already BUILDING raises `ShadowBuildBusyError`
    before any lifecycle row for it is created.

    R4-2C.2B.1A (first real production attempt, controller closure):
    several CORE builders in `pipeline/build_features.py` (confirmed:
    `_build_mood_vectors`) read result rows by column NAME
    (`row["tconst"]`), which only works if the connection's
    `row_factory` is `sqlite3.Row` — a caller-side configuration this
    function never established or documented, and every prior caller
    (the legacy `build_features.py` CLI, every test fixture) happened
    to set independently. A caller that doesn't — the real one-time
    production harness did not — hits `TypeError: tuple indices must
    be integers or slices, not str` deep inside a builder, with no
    connection-contract violation visible at this function's own
    boundary. Normalized here, unconditionally, before any query or
    build work: `sqlite3.Row` is a strict superset of plain-tuple
    access (`row[0]` keeps working identically), so this is safe for
    every existing positional-only consumer in this call graph. The
    caller's original `row_factory` is restored before this function
    returns (success or failure) — this function borrows the caller's
    connection, so it must not leave a surprising, permanent
    configuration change on an object it doesn't own.
    """
    original_row_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        return _build_core_shadow_features_inner(conn, build_id, db_path=db_path)
    finally:
        conn.row_factory = original_row_factory


def _build_core_shadow_features_inner(
    conn: sqlite3.Connection, build_id: str, *, db_path: str | None = None,
) -> ShadowBuildResult:
    """The actual orchestration body — split out from
    `build_core_shadow_features` purely so that function can guarantee
    `conn.row_factory` is restored via `finally` regardless of which
    return/raise path is taken here."""
    target = FeatureStoreTarget.shadow(build_id)
    if target.is_active or target.table_name == "title_features":  # defense in depth; structurally unreachable
        raise InvalidShadowTargetError("shadow orchestrator must never target the active store")

    with shared_database_access(db_path):
        require_feature_store_schema(conn)

        if _table_exists(conn, target.table_name):
            raise InvalidShadowTargetError(
                f"target table {target.table_name!r} already exists — refusing to reuse/overwrite it"
            )

        pre_snapshots = compute_core_source_snapshots(conn)
        manifest = discover_fresh_core_build_manifest(conn, pre_snapshots)

        _insert_building_row(conn, build_id, manifest, target)
        conn.commit()

        try:
            _create_shadow_table(conn, target.table_name)
            component_data = _build_core_components(conn, manifest)
            _verify_builder_population_matches_manifest(component_data, manifest)
            row_count = _merge_and_store(conn, target.table_name, component_data)
            conn.commit()

            post_snapshots = compute_core_source_snapshots(conn)
            if post_snapshots != pre_snapshots:
                raise SourceDriftDetectedError(
                    "source data changed between build start and build end — "
                    "this build no longer reflects one coherent snapshot"
                )

            _validate_shadow_table(conn, target.table_name, manifest)

            transition_feature_build_status(conn, build_id, to_status="COMPLETE", row_count=row_count)
            conn.commit()
            return ShadowBuildResult(build_id, "COMPLETE", target.table_name, row_count, None)

        except Exception as exc:
            # R4-2C.2B.1A: the first real production attempt persisted
            # only str(exc) (concise, deliberately — see
            # transition_feature_build_status's failure_reason
            # contract) with no traceback anywhere, making root-cause
            # diagnosis unnecessarily hard. log.exception() here writes
            # the full traceback to the logger (not the DB) — before
            # rollback, so the exception's original context is still
            # live — while failure_reason stays exactly as concise as
            # before.
            log.exception("Core shadow build %r failed", build_id)
            conn.rollback()
            transition_feature_build_status(
                conn, build_id, to_status="FAILED", row_count=None, failure_reason=str(exc)[:2000],
            )
            conn.commit()
            _drop_table_if_exists(conn, target.table_name)
            conn.commit()
            return ShadowBuildResult(build_id, "FAILED", target.table_name, None, str(exc))

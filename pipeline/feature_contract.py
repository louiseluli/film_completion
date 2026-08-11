"""
pipeline/feature_contract.py — builds the CURRENT `title_features`
contract (as `pipeline.build_features`'s code would produce it right now)
as a `FeatureBuildManifest`, for comparison against the active store via
`feature_manifest.check_build_compatibility()`.

Kept separate from `feature_manifest.py` deliberately: `feature_manifest`
is generic and reusable (no project config coupling, trivially unit
testable); this module is where the project's actual encoder config
(GENRE_ALIAS, MOOD_KEYWORD_GROUPS, KEYWORD_TF_IDF_MAX_FEATURES, ...) gets
turned into contract identity hashes.

Scope note (R4-2A): only CHEAP, config/vocabulary-level identities are
computed here — static Python constants, and small lookup tables
(`genre_mapping`: ~700 rows, `title_wikidata_genres` DISTINCT QIDs: ~200
rows). Full source-*population* identity (e.g. a hash of the exact
79,649-title quality-pool membership) is deliberately NOT computed here —
that is expensive, build-scoped work that belongs in the R4-2C shadow
build itself, not in a cheap pre-build gate that must run on every
invocation. This module documents that gap rather than silently pretending
to cover it (see `SOURCE_IDENTITY_TODO` below).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import (
    GENRE_ALIAS,
    IMDB_GENRES,
    KEYWORD_TF_IDF_MAX_FEATURES,
    MOOD_KEYWORD_GROUPS,
    SENTENCE_MODEL_NAME,
)

try:
    from config import AUTOENCODER_DIM, WATCH2VEC_DIM
except ImportError:  # pragma: no cover - config always defines these today
    AUTOENCODER_DIM = 128
    WATCH2VEC_DIM = 64

from pipeline.feature_manifest import (
    BUILDER_CONTRACT_ID,
    FEATURE_STORE_CONTRACT_VERSION,
    MANIFEST_FORMAT_VERSION,
    ComponentAvailability,
    ComponentSpec,
    FeatureBuildManifest,
)

# Components whose *source population identity* is not yet hashed here —
# tracked explicitly so this gap is a documented, visible TODO rather than
# a silent omission. Each of these would need a real (expensive) source
# hash computed once, inside a shadow build (R4-2C), not on every gate
# check. See docs/CONTROLLER_HANDOFF.md R4-2A entry for the full list of
# per-component source dependencies R4-1 §22/R4-1B enumerated.
SOURCE_IDENTITY_TODO = (
    "genre: titles.genres population membership, title_enrichment.tmdb_genres, "
    "title_wikidata_genres row contents (only the QID *set* is hashed here, "
    "not per-row content); "
    "keyword: title_keywords population; "
    "mood: title_triggers population + result values; "
    "quality: ratings/awards/enrichment population; "
    "text: overview/tagline population; "
    "person: principals population. "
    "All deferred to a future shadow-build-time source snapshot, not "
    "computed on every cheap compatibility-gate call."
)

# R4-2A.1 controller closure gate ("source identity honesty"): every
# component whose *source population* is not yet hashed (see
# SOURCE_IDENTITY_TODO above) carries this explicit, unmistakable
# sentinel in its config_identity rather than silently omitting the key
# or using a normal-looking placeholder ("", "0", "legacy", ...) that
# could accidentally look like — or accidentally equal — a real computed
# hash. It is deliberately NOT hex-shaped (a real SHA-256 hex digest can
# never contain ":") so a compatibility check comparing it can never be
# fooled into treating it as a legitimate content hash. Two manifests
# built by today's code will both carry this same literal sentinel — an
# honest, disclosed limitation (population drift within an otherwise
# identical vocabulary/config is not yet detected), not a fabricated
# "fresh" signal.
SOURCE_POPULATION_IDENTITY_NOT_COMPUTED = "not-computed:r4-2a"

# R4-2A.2 controller closure gate ("required-identity fail-closed rule"):
# every component that carries the sentinel above for
# "source_population_identity" also declares that key as REQUIRED via
# ComponentSpec.unresolved_required_identities — see
# feature_manifest.check_build_compatibility()'s required-identity gate,
# which blocks BEFORE fingerprint comparison specifically so that two
# manifests carrying the identical not-computed sentinel can never be
# treated as proven-compatible merely because they fingerprint-match.
_SOURCE_POPULATION_REQUIRED: tuple[str, ...] = ("source_population_identity",)


def _hash_json(value) -> str:
    """Deterministic SHA-256 over a canonical JSON serialization."""
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _static_config_hashes() -> dict[str, str]:
    """Hashes of the pure-Python config constants that affect encoding.
    Cheap — no DB access, no model loading."""
    return {
        "genre_alias_hash": _hash_json(dict(sorted(GENRE_ALIAS.items()))),
        "imdb_genres_hash": _hash_json(sorted(IMDB_GENRES)),
        "mood_keyword_groups_hash": _hash_json(
            {k: sorted(v) for k, v in MOOD_KEYWORD_GROUPS.items()}
        ),
    }


def _canonical_genre_vocabulary(conn: sqlite3.Connection) -> list[str]:
    """Mirrors pipeline.build_features._build_canonical_genre_list exactly
    (kept independent on purpose — this module must be able to describe
    the contract without importing the heavy encoder module)."""
    canonical: set[str] = set()
    for g in IMDB_GENRES:
        canonical.add(GENRE_ALIAS.get(g, g))
    try:
        rows = conn.execute(
            "SELECT DISTINCT canonical_name FROM genre_mapping"
        ).fetchall()
        for r in rows:
            canonical.add(r[0])
    except sqlite3.OperationalError:
        pass
    return sorted(canonical)


def _wikidata_qid_vocabulary(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT DISTINCT genre_qid FROM title_wikidata_genres ORDER BY genre_qid"
        ).fetchall()
        return [r[0] for r in rows]
    except sqlite3.OperationalError:
        return []


def build_genre_component(conn: sqlite3.Connection) -> ComponentSpec:
    """The genre component's current contract identity. Dimension is
    computed exactly (canonical + wikidata QID count; the TF-IDF layer's
    dimension is data-fit and NOT predictable without actually fitting —
    documented as such, not guessed)."""
    # expected_dim is intentionally None: the Wikidata-label TF-IDF
    # layer's width is data-fit at build time, not derivable from
    # vocabulary identity alone (see R4-1B fingerprint work).
    canonical = _canonical_genre_vocabulary(conn)
    qids = _wikidata_qid_vocabulary(conn)
    return ComponentSpec(
        name="genre",
        availability=ComponentAvailability.ENABLED,
        encoder_version="genre@1",
        expected_dim=None,
        dtype="float32",
        config_identity={
            **_static_config_hashes(),
            "canonical_vocab_hash": _hash_json(canonical),
            "canonical_vocab_size": str(len(canonical)),
            "wikidata_qid_vocab_hash": _hash_json(qids),
            "wikidata_qid_vocab_size": str(len(qids)),
            "source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
        },
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_keyword_component(conn: sqlite3.Connection) -> ComponentSpec:
    return ComponentSpec(
        name="keyword",
        availability=ComponentAvailability.ENABLED,
        encoder_version="keyword_tfidf@1",
        expected_dim=KEYWORD_TF_IDF_MAX_FEATURES,
        dtype="float32",
        config_identity={
            "max_features": str(KEYWORD_TF_IDF_MAX_FEATURES),
            "source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
        },
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_mood_component() -> ComponentSpec:
    return ComponentSpec(
        name="mood",
        availability=ComponentAvailability.ENABLED,
        encoder_version="mood@1",
        expected_dim=None,  # 7 + 7*len(IMDB_GENRES) + tfidf(<=169), data-fit tail
        dtype="float32",
        config_identity={
            "mood_keyword_groups_hash": _static_config_hashes()["mood_keyword_groups_hash"],
            "imdb_genres_hash": _static_config_hashes()["imdb_genres_hash"],
            "matcher_version": "_mood_keyword_matches@1",
            "source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
        },
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_text_component() -> ComponentSpec:
    return ComponentSpec(
        name="text",
        availability=ComponentAvailability.ENABLED,
        encoder_version=f"sentence_transformer:{SENTENCE_MODEL_NAME}",
        expected_dim=384,
        dtype="float32",
        config_identity={
            "model_name": SENTENCE_MODEL_NAME,
            "source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
        },
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_metadata_component() -> ComponentSpec:
    return ComponentSpec(
        name="metadata",
        availability=ComponentAvailability.ENABLED,
        encoder_version="metadata@1",
        expected_dim=65,
        dtype="float32",
        config_identity={"source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED},
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_quality_component() -> ComponentSpec:
    return ComponentSpec(
        name="quality",
        availability=ComponentAvailability.ENABLED,
        encoder_version="quality@1",
        expected_dim=18,
        dtype="float32",
        config_identity={"source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED},
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_person_component() -> ComponentSpec:
    return ComponentSpec(
        name="person",
        availability=ComponentAvailability.ENABLED,
        encoder_version="person_set@1",
        expected_dim=None,  # JSON list of top-5 nconsts, not a fixed-width BLOB
        dtype="json",
        config_identity={
            "top_k": "5",
            "source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
        },
        unresolved_required_identities=_SOURCE_POPULATION_REQUIRED,
    )


def build_watch2vec_component(*, enabled: bool = True) -> ComponentSpec:
    """`enabled=False` lets R4-2B/2C construct a *proposed* contract that
    excludes watch2vec (per the R4-1B "do not rebuild as-is" finding)
    without needing to touch build_features.py's actual encoder yet."""
    return ComponentSpec(
        name="watch2vec",
        availability=ComponentAvailability.ENABLED if enabled else ComponentAvailability.DISABLED,
        encoder_version="watch2vec@1" if enabled else None,
        expected_dim=WATCH2VEC_DIM if enabled else None,
        dtype="float32",
        config_identity={"dim": str(WATCH2VEC_DIM)} if enabled else {},
    )


def build_nn_embedding_component(*, enabled: bool = True) -> ComponentSpec:
    """Same `enabled=False` escape hatch as watch2vec — see R4-1B's
    90.0%-collapsed-input finding."""
    return ComponentSpec(
        name="nn_embedding",
        availability=ComponentAvailability.ENABLED if enabled else ComponentAvailability.DISABLED,
        encoder_version="autoencoder@1" if enabled else None,
        expected_dim=AUTOENCODER_DIM if enabled else None,
        dtype="float32",
        config_identity={"dim": str(AUTOENCODER_DIM)} if enabled else {},
    )


def build_current_contract_manifest(
    conn: sqlite3.Connection,
    *,
    watch2vec_enabled: bool = True,
    nn_embedding_enabled: bool = True,
) -> FeatureBuildManifest:
    """The contract `pipeline.build_features`'s current code would
    produce if it ran right now, as a `FeatureBuildManifest` with only
    CONTRACT fields populated (no build_id/timestamps — this is a
    *requested* contract to check against, not a persisted build record).

    `watch2vec_enabled`/`nn_embedding_enabled` default to True because
    that honestly reflects what the CURRENT, unmodified builder code
    would do today — R4-2A does not silently redefine the default
    contract to exclude them (that is a policy decision explicitly
    deferred to R4-2B/R4-2C, see docs/CONTROLLER_HANDOFF.md). Callers
    building a *proposed* smaller contract may pass False explicitly.
    """
    components = (
        build_genre_component(conn),
        build_keyword_component(conn),
        build_mood_component(),
        build_text_component(),
        build_metadata_component(),
        build_quality_component(),
        build_person_component(),
        build_watch2vec_component(enabled=watch2vec_enabled),
        build_nn_embedding_component(enabled=nn_embedding_enabled),
    )
    return FeatureBuildManifest(
        manifest_format_version=MANIFEST_FORMAT_VERSION,
        feature_store_contract_version=FEATURE_STORE_CONTRACT_VERSION,
        builder_contract_id=BUILDER_CONTRACT_ID,
        components=components,
    )

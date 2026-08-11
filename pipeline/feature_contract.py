"""
pipeline/feature_contract.py — builds the CURRENT `title_features`
contract (as `pipeline.build_features`'s code would produce it right now)
as a `FeatureBuildManifest`, for comparison against the active store via
`feature_manifest.check_build_compatibility()`.

Controller acceptance test for this work: "two vectors may both be
N-dimensional and still be incompatible if coordinate 117 means a
different thing." R4-2B/R4-2B.1/R4-2B.2 close several concrete places
where dimension could match while column *identity* silently did not —
see individual function/class docstrings for each defect found and
fixed.

R4-2B.2 — DESCRIBE-LEGACY vs DISCOVER-FRESH, made airtight:

  DESCRIBE-LEGACY (what a plain, non-force `build_features.py` run would
  do RIGHT NOW, reusing whatever is already persisted in
  feature_metadata) — `discover_wd_qid_order()`, `_describe_legacy_tfidf()`,
  `build_current_contract_manifest()`'s default (no fresh args
  supplied). These read `feature_metadata` because that is genuinely
  what today's builder would do.

  DISCOVER-FRESH (what a brand-new/shadow build would independently
  produce, ignoring whatever legacy feature_metadata happens to hold) —
  `discover_fresh_wd_qid_contract()`, `discover_genre_wd_tfidf_fit()`,
  `discover_keyword_tfidf_fit()`, `discover_mood_tfidf_fit()`,
  `discover_metadata_lang_country_contract()`. NONE of these read
  feature_metadata, ever — R4-2B.1's review correctly found that
  `build_genre_component()` still routed QID coordinates through the
  LEGACY-reading `discover_wd_qid_order()` unconditionally, defeating
  this split for the one component it mattered most for. Fixed:
  `GenreEncoderContract`/`build_genre_component()` now take an explicit
  `fresh_wd_qid_vocab` parameter — when supplied, it is used INSTEAD of
  calling the legacy describer at all, not merely alongside it.

  A caller wires a DISCOVER-FRESH result into a component via that
  component's optional keyword argument. Omitting every fresh argument
  reproduces R4-2A/R4-2B/R4-2B.1 behavior exactly.

`GenreEncoderContract` / `MetadataEncoderContract` (R4-2B.2, controller
closure #4/#12): typed dataclasses that are the ONE coordinate authority
per component — not scattered untyped dict keys the caller has to know
the names of. Each exposes `to_component_spec()`, a deterministic,
lossless conversion into the existing ComponentSpec/manifest machinery.
`pipeline.build_features._build_genre_vectors`/`_build_metadata_vectors`
now accept these same typed contracts directly (an optional `contract=`
kwarg, default None preserving exact legacy behavior) — so encoding, not
just description, can be driven by exactly one frozen authority.

`DiscoveryState` (R4-2B.2, controller closure #3): every DISCOVER-FRESH
TF-IDF fit returns a `TfidfDiscoveryResult` with an explicit state
(FITTED / EMPTY / UNFITTABLE / SOURCE_ABSENT) rather than the previous
ambiguous `dict | None`, which could not distinguish "discovery wasn't
supplied" from "discovery ran and found nothing fittable" from "the
source table doesn't exist." NEEDS_FIT is a fifth, LEGACY-only state
(nothing persisted yet — the real non-force builder would fit one).

`MetadataKeyState`/`FeatureMetadataRead` (R4-2B.2, controller closure
#9): `feature_metadata` table absent, key absent, value present, and
malformed value are four distinct, individually-tested states — a
missing table no longer collapses into "needs fit" the same way an
absent key does, and malformed persisted JSON now fails closed instead
of silently behaving like "nothing persisted."

Scope note: only CHEAP, config/vocabulary-level identities are computed
by default. Every expensive discovery function here (population hashes,
TF-IDF fits over the live corpus) is documented as such and is never
called by the default `build_current_contract_manifest()` path — a
caller opts in explicitly.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import numpy as np
import sklearn
from sklearn.feature_extraction.text import TfidfVectorizer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import (
    AWARD_CEREMONY_NAMES,
    GENRE_ALIAS,
    IMDB_GENRES,
    KEYWORD_TF_IDF_MAX_FEATURES,
    METADATA_DECADE_BINS,
    METADATA_RATING_BINS,
    METADATA_RUNTIME_BINS,
    MOOD_KEYWORD_GROUPS,
    SENTENCE_MODEL_NAME,
    SENTENCE_MODEL_REVISION,
    TEXT_INPUT_RECIPE_VERSION,
    TEXT_NORMALIZE_EMBEDDINGS,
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
from pipeline.quality_pool import QUALITY_POOL_WHERE


class MalformedPersistedVocabularyError(ValueError):
    """A persisted feature_metadata vocabulary/index (a Wikidata-QID
    index or a fitted TF-IDF vocabulary) failed an integrity check —
    non-int index, negative index, duplicate index, non-contiguous index
    space, or unparseable JSON. Raised rather than silently sorted/
    repaired/treated-as-absent: corrupted persisted state must fail
    closed."""


class UnresolvedFeatureContractError(RuntimeError):
    """Raised by TfidfDiscoveryResult.make_vectorizer() when asked to
    build a vectorizer from a SOURCE_ABSENT/NEEDS_FIT (unresolved)
    result — these must fail closed, never be silently treated as a
    legitimate EMPTY/UNFITTABLE zero-width outcome. A correctly
    behaving caller should never reach this (the R4-2A compatibility
    gate's `unresolved_required_identities` check is supposed to reject
    an unresolved contract before any builder runs); this is the
    backstop if that discipline is ever bypassed."""


def _validate_index_mapping(mapping: dict, *, source: str, require_contiguous: bool) -> None:
    seen: set[int] = set()
    for name, idx in mapping.items():
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise MalformedPersistedVocabularyError(
                f"{source}: index for {name!r} is not an int: {idx!r}"
            )
        if idx < 0:
            raise MalformedPersistedVocabularyError(f"{source}: negative index for {name!r}: {idx}")
        if idx in seen:
            raise MalformedPersistedVocabularyError(
                f"{source}: duplicate index {idx} (conflicting assignment, e.g. two terms/QIDs "
                "claiming the same coordinate)"
            )
        seen.add(idx)
    if require_contiguous and mapping:
        n = len(mapping)
        if seen != set(range(n)):
            raise MalformedPersistedVocabularyError(
                f"{source}: indices are not contiguous 0..{n - 1}: {sorted(seen)}"
            )


# ── Typed discovery state (R4-2B.2 controller closure #3) ───────────


class DiscoveryState(str, Enum):
    """FITTED/EMPTY/UNFITTABLE/SOURCE_ABSENT are the four DISCOVER-FRESH
    states the controller required — genuinely different facts a bare
    `dict | None` could not distinguish:

      FITTED         a vocabulary was actually fit from live data —
                      exact ordered terms/dimension/hash known.
      EMPTY          the source table(s) exist but the corpus is
                      genuinely empty (no non-blank documents) — a
                      legitimate, deterministic 0-width outcome.
      UNFITTABLE     the source/corpus exists but the vectorizer
                      legitimately cannot fit a vocabulary from it
                      (e.g. every candidate term fails min_df, or the
                      real builder's own minimum-document-count gate
                      isn't met) — also a legitimate 0-width outcome,
                      distinct from EMPTY because *something* was there.
      SOURCE_ABSENT  a required table is missing entirely — this is a
                      schema/environment fact, not a data fact, and
                      must fail closed for an ENABLED component rather
                      than be treated as "0 dimensions is fine."

    NEEDS_FIT is a fifth state used ONLY by the LEGACY-describe path
    (`_describe_legacy_tfidf`): nothing is persisted yet, but the real
    non-force builder would fit and save a vocabulary on its next run —
    this is neither "empty" nor "unfittable," it is simply not yet
    attempted, and must fail closed exactly like SOURCE_ABSENT."""

    FITTED = "fitted"
    EMPTY = "empty"
    UNFITTABLE = "unfittable"
    SOURCE_ABSENT = "source_absent"
    NEEDS_FIT = "needs_fit"


_RESOLVED_STATES = (DiscoveryState.FITTED, DiscoveryState.EMPTY, DiscoveryState.UNFITTABLE)


@dataclass(frozen=True)
class TfidfDiscoveryResult:
    """The typed result of fitting (or describing) one TF-IDF
    vocabulary. `params` carries every materially coordinate-relevant
    TfidfVectorizer setting (controller closure #7) — not just the
    kwargs the caller happened to pass — plus the installed sklearn
    version, so a silent sklearn-default change is itself visible in
    the identity."""

    state: DiscoveryState
    ordered_terms: tuple[str, ...] = ()
    params: dict = field(default_factory=dict)

    @property
    def is_resolved(self) -> bool:
        """True for a state an ENABLED component may legitimately treat
        as final (including a genuine 0-width outcome). False for
        NEEDS_FIT/SOURCE_ABSENT, which must fail closed."""
        return self.state in _RESOLVED_STATES

    @property
    def dimension(self) -> int:
        return len(self.ordered_terms)

    def identity(self) -> str:
        """R4-2B.3 (controller closure #C): identity must cover state +
        ordered_terms + params for EVERY state where params are
        meaningful — not just FITTED. Two fresh discoveries that both
        land on UNFITTABLE (or EMPTY) under different vectorizer
        settings (e.g. different min_df) must not silently share a
        build contract merely because both happened to end up 0-width.

        SOURCE_ABSENT/NEEDS_FIT carry no params (no vectorizer was ever
        constructed — there was nothing to configure it against) and
        stay as the plain literal sentinel."""
        if self.state in (DiscoveryState.SOURCE_ABSENT, DiscoveryState.NEEDS_FIT):
            return f"{self.state.value}:r4-2b2"
        payload = {
            "state": self.state.value,
            "ordered_terms": list(self.ordered_terms),
            "params": self.params,
        }
        return f"{self.state.value}:{_hash_json(payload)}"

    def ordered_terms_json(self) -> str:
        return json.dumps(list(self.ordered_terms), separators=(",", ":"))

    def params_json(self) -> str:
        return json.dumps(self.params, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_serialized(
        cls, *, state: str, ordered_terms_json: str, params_json: str,
    ) -> "TfidfDiscoveryResult":
        """R4-2B.4 (controller closure #5): parses the EXACT fields
        build_genre_component()/build_keyword_component()/
        build_mood_component() write into ComponentSpec.config_identity
        (`*_tfidf_state`, `*_tfidf_vocab_ordered_json`,
        `*_tfidf_params_json`) — proves the PERSISTED manifest, not
        just the in-memory object that produced it, is sufficient to
        reconstruct a working TfidfVectorizer."""
        return cls(
            state=DiscoveryState(state),
            ordered_terms=tuple(json.loads(ordered_terms_json)),
            params=json.loads(params_json),
        )

    def make_vectorizer(self) -> TfidfVectorizer | None:
        """R4-2B.3/R4-2B.4 (controller closure #D, #2): reconstructs a
        `TfidfVectorizer` from ONLY this frozen result's `ordered_terms`
        and `params` — never sklearn's current defaults for any
        parameter this result records, and never re-discovers the
        vocabulary (a `vocabulary=` is always supplied, so `.fit`/
        `.fit_transform` on this object can only compute IDF weights
        against whatever corpus a caller later transforms, not select
        which terms exist).

        FITTED -> a reconstructed TfidfVectorizer.
        EMPTY/UNFITTABLE -> None — these are legitimate, RESOLVED
        zero-width outcomes (fresh discovery genuinely ran and found
        nothing to fit), not errors.
        SOURCE_ABSENT/NEEDS_FIT -> raises UnresolvedFeatureContractError.
        These are NOT legitimate zero-width outcomes — a caller must
        never reach this method with an unresolved contract at all (the
        R4-2A compatibility gate is supposed to reject it earlier, via
        `unresolved_required_identities`); this raise is the backstop
        that keeps "no vectorizer" (EMPTY/UNFITTABLE, fine) from ever
        being silently indistinguishable from "we don't actually know
        yet" (SOURCE_ABSENT/NEEDS_FIT, must fail closed) at the one
        place a builder actually turns a contract into vectors.
        """
        if self.state in (DiscoveryState.SOURCE_ABSENT, DiscoveryState.NEEDS_FIT):
            raise UnresolvedFeatureContractError(
                f"cannot build a vectorizer from an unresolved TF-IDF contract "
                f"(state={self.state.value!r}) — this must fail closed, not be "
                "silently treated as a legitimate zero-width result"
            )
        if self.state != DiscoveryState.FITTED:
            return None
        vocabulary = {term: i for i, term in enumerate(self.ordered_terms)}
        reuse_params = {
            name: _deserialize_tfidf_param_value(name, self.params[name])
            for name in _TFIDF_REUSE_RELEVANT_PARAM_NAMES
            if name in self.params
        }
        return TfidfVectorizer(vocabulary=vocabulary, **reuse_params)


# ── feature_metadata 4-state model (R4-2B.2 controller closure #9) ──


class MetadataKeyState(str, Enum):
    TABLE_ABSENT = "table_absent"
    KEY_ABSENT = "key_absent"
    VALUE_PRESENT = "value_present"
    MALFORMED_VALUE = "malformed_value"


@dataclass(frozen=True)
class FeatureMetadataRead:
    state: MetadataKeyState
    value: object | None = None


def _read_feature_metadata(conn: sqlite3.Connection, key: str) -> FeatureMetadataRead:
    """The full 4-state read: distinguishes 'feature_metadata table
    does not exist at all' from 'table exists, this key has never been
    written' from 'value present' from 'value present but not valid
    JSON.' Never raises — MALFORMED_VALUE is returned as data so
    callers can choose exactly how to fail closed (and so this state is
    independently testable, per the controller's explicit ask)."""
    if not _table_exists(conn, "feature_metadata"):
        return FeatureMetadataRead(MetadataKeyState.TABLE_ABSENT)
    row = conn.execute(
        "SELECT value FROM feature_metadata WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return FeatureMetadataRead(MetadataKeyState.KEY_ABSENT)
    try:
        value = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return FeatureMetadataRead(MetadataKeyState.MALFORMED_VALUE)
    return FeatureMetadataRead(MetadataKeyState.VALUE_PRESENT, value)


def _load_json_metadata(conn: sqlite3.Connection, key: str):
    """Backward-compatible convenience wrapper over `_read_feature_metadata`.
    TABLE_ABSENT/KEY_ABSENT both collapse to None — legitimate for a
    "nothing persisted yet" caller. MALFORMED_VALUE now RAISES
    (controller closure #9: "malformed JSON must NOT become ordinary
    'needs fit'") rather than silently returning None as R4-2A/R4-2B/
    R4-2B.1 did."""
    result = _read_feature_metadata(conn, key)
    if result.state == MetadataKeyState.MALFORMED_VALUE:
        raise MalformedPersistedVocabularyError(
            f"feature_metadata[{key!r}]: persisted value is not valid JSON"
        )
    if result.state in (MetadataKeyState.TABLE_ABSENT, MetadataKeyState.KEY_ABSENT):
        return None
    return result.value


SOURCE_POPULATION_IDENTITY_NOT_COMPUTED = "not-computed:r4-2a"
SOURCE_TABLE_ABSENT = "source-table-absent:r4-2b1"
LANG_COUNTRY_VOCAB_IDENTITY_NOT_COMPUTED = "not-computed:r4-2b"
MODEL_REVISION_NOT_PINNED = "not-pinned:r4-2b1"

_SOURCE_POPULATION_REQUIRED: tuple[str, ...] = ("source_population_identity",)

SOURCE_IDENTITY_TODO = (
    "genre: COMPUTABLE via compute_genre_source_population_identity(); "
    "keyword/mood/quality/text/person: population hashes not yet "
    "implemented — deferred to a future shadow-build-time source "
    "snapshot, not computed on every cheap compatibility-gate call."
)


def _hash_json(value) -> str:
    """Deterministic SHA-256 over a canonical JSON serialization.
    NOTE: `sort_keys=True` only reorders dict keys; a Python *list*
    passed in is hashed in the order given, unchanged."""
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _static_config_hashes() -> dict[str, str]:
    """Hashes of the pure-Python config constants that affect encoding.
    *_hash = content/membership identity (sorted before hashing).
    *_order_hash = layout identity (the literal un-sorted list) — for
    the three confirmed cases where a vector's coordinate positions are
    assigned by enumerate()-ing the exact constant: IMDB_GENRES in
    mood's genre×mood cross terms, MOOD_KEYWORD_GROUPS' key order in
    mood's first 7 dims, AWARD_CEREMONY_NAMES in quality's award
    flags."""
    return {
        "genre_alias_hash": _hash_json(dict(sorted(GENRE_ALIAS.items()))),
        "imdb_genres_hash": _hash_json(sorted(IMDB_GENRES)),
        "imdb_genres_order_hash": _hash_json(list(IMDB_GENRES)),
        "mood_keyword_groups_hash": _hash_json(
            {k: sorted(v) for k, v in MOOD_KEYWORD_GROUPS.items()}
        ),
        "mood_group_order_hash": _hash_json(list(MOOD_KEYWORD_GROUPS.keys())),
        "award_ceremony_names_order_hash": _hash_json(list(AWARD_CEREMONY_NAMES)),
    }


def _canonical_genre_vocabulary(conn: sqlite3.Connection) -> list[str]:
    """Mirrors pipeline.build_features._build_canonical_genre_list
    exactly. Has zero persistence in the real builder either — both
    sides re-derive fresh from genre_mapping every call, so a pure live
    re-derivation here is genuinely in agreement with the builder (this
    is the one genre vocabulary layer where DESCRIBE-LEGACY and
    DISCOVER-FRESH are identical by construction — there is no
    persisted state to diverge from)."""
    canonical: set[str] = set()
    for g in IMDB_GENRES:
        canonical.add(GENRE_ALIAS.get(g, g))
    if _table_exists(conn, "genre_mapping"):
        for r in conn.execute("SELECT DISTINCT canonical_name FROM genre_mapping").fetchall():
            canonical.add(r[0])
    return sorted(canonical)


def _genre_mapping_table_state(conn: sqlite3.Connection) -> str:
    return "present" if _table_exists(conn, "genre_mapping") else SOURCE_TABLE_ABSENT


def _wikidata_genres_table_state(conn: sqlite3.Connection) -> str:
    return "present" if _table_exists(conn, "title_wikidata_genres") else SOURCE_TABLE_ABSENT


def _genre_mapping_crosswalk_hash(conn: sqlite3.Connection) -> str:
    """Hash of genre_mapping's full row content (source, source_id,
    source_label, canonical_name) — not just the DISTINCT canonical_name
    set. Table-absent returns SOURCE_TABLE_ABSENT directly rather than
    silently hashing an empty row list."""
    if not _table_exists(conn, "genre_mapping"):
        return SOURCE_TABLE_ABSENT
    rows = conn.execute(
        "SELECT source, source_id, source_label, canonical_name "
        "FROM genre_mapping ORDER BY source, source_id, canonical_name"
    ).fetchall()
    return _hash_json([list(r) for r in rows])


def verify_genre_mapping_unchanged(conn: sqlite3.Connection, expected_crosswalk_hash: str) -> bool:
    """Re-hash genre_mapping right now and compare against a hash
    captured at an earlier discovery time — a primitive for a future
    R4-2C shadow build to call immediately before committing encoded
    rows, so a genre_mapping edit that lands between contract discovery
    and the actual write is detected rather than silently producing
    content that no longer matches the frozen contract's crosswalk hash.
    Not wired into any writer here — this module never writes."""
    return _genre_mapping_crosswalk_hash(conn) == expected_crosswalk_hash


def discover_wd_qid_order(conn: sqlite3.Connection) -> list[str]:
    """DESCRIBE-LEGACY ONLY (controller closure #5) — mirrors
    build_features._build_genre_vectors's persisted-index-reuse logic
    exactly: reuse feature_metadata['genre_wd_qid_idx']'s existing order
    verbatim, then append any newly-seen QIDs (sorted) not in it yet.

    Do NOT use this to build a fresh/shadow generation's contract — see
    discover_fresh_wd_qid_contract() below, which never reads
    feature_metadata at all. This function exists purely to describe
    what today's non-force builder run would do, matching its exact
    (possibly non-alphabetical, history-dependent) column assignment.

    Raises MalformedPersistedVocabularyError if the persisted index is
    corrupt rather than silently repairing it."""
    if _table_exists(conn, "title_wikidata_genres"):
        wd_qids_seen = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT genre_qid FROM title_wikidata_genres ORDER BY genre_qid"
            ).fetchall()
        ]
    else:
        wd_qids_seen = []

    read = _read_feature_metadata(conn, "genre_wd_qid_idx")
    if read.state == MetadataKeyState.MALFORMED_VALUE:
        raise MalformedPersistedVocabularyError(
            "feature_metadata['genre_wd_qid_idx']: persisted value is not valid JSON"
        )
    if read.state == MetadataKeyState.VALUE_PRESENT:
        _validate_index_mapping(read.value, source="genre_wd_qid_idx", require_contiguous=True)
        local_qid_idx = dict(read.value)
        next_local_idx = max(local_qid_idx.values(), default=-1) + 1
        for q in wd_qids_seen:
            if q not in local_qid_idx:
                local_qid_idx[q] = next_local_idx
                next_local_idx += 1
    else:
        local_qid_idx = {q: i for i, q in enumerate(wd_qids_seen)}

    return [q for q, _ in sorted(local_qid_idx.items(), key=lambda kv: kv[1])]


def discover_fresh_wd_qid_contract(conn: sqlite3.Connection) -> tuple[str, ...]:
    """DISCOVER-FRESH (controller closure #5, the headline fix): the
    exact ordered Wikidata-QID vocabulary a brand-new/shadow generation
    should freeze — derived ONLY from the live title_wikidata_genres
    source. NEVER reads feature_metadata['genre_wd_qid_idx']: a new
    generation's coordinate authority must not silently inherit
    whatever an unrelated legacy build happened to persist.

    Deterministic via explicit ORDER BY genre_qid (alphabetical) — with
    no prior generation's history to preserve, alphabetical is simply
    the chosen deterministic tie-break for a from-scratch assignment,
    not a claim that it matches any particular legacy ordering."""
    if not _table_exists(conn, "title_wikidata_genres"):
        return ()
    return tuple(
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT genre_qid FROM title_wikidata_genres ORDER BY genre_qid"
        ).fetchall()
    )


def compute_genre_source_population_identity(conn: sqlite3.Connection) -> str:
    """REAL (not sentinel) source-population identity for the genre
    component.

    Precision note (R4-2B.2 controller closure #15 — reconciles an
    apparent inconsistency between this docstring's earlier wording and
    the R4-1 finding about tt31828554): this hashes the population that
    determines whether a title receives REAL (non-zero, canonical-bit-
    filled) genre CONTENT versus getting no row from
    `_build_genre_vectors` at all. It is emphatically NOT "the exact set
    of titles that end up with a genre_vector value in the final stored
    title_features row" — that broader outcome is decided by a SEPARATE,
    later merge step in `build_all_features` (the "Merge and store"
    section): any title in the UNION of ALL eight builders' populations
    (genre ∪ keyword ∪ text ∪ metadata ∪ person ∪ mood ∪ quality ∪
    watch2vec) gets a title_features row, and if the genre builder
    itself didn't cover that title, the merge falls back to an all-zero
    vector at the CURRENT run's genre dimension — not NULL, not a
    missing row. This is exactly what happened to tt31828554 (NULL raw
    genres): `_build_genre_vectors` never produces an entry for it (its
    genres fail `IS NOT NULL AND != ''`), but the OTHER builders
    (keyword/metadata/quality/mood/person) do cover it via their own,
    different selection criteria, so the merge step still gives it a
    real (all-zero) 340-dim genre_vector in the final stored row.

    This function hashes the population relevant to genre's own
    CONTENT — the quality-pool row universe (tconst, genres — including
    NULL, so a NULL-genre title's ELIGIBILITY for the pool is still
    tracked even though its content contribution is nil either way),
    title_enrichment.tmdb_genres, and title_wikidata_genres. It does
    NOT track the broader union-of-all-builders population that decides
    whether some OTHER component's inclusion drags a title into the
    final store via the zero-fallback merge — that is a whole-build
    merge-orchestration fact belonging to `build_all_features`, not a
    genre-component-specific identity this module should claim to own.

    Explicit ORDER BY, canonical JSON row serialization (not naive
    "|".join), incremental hashlib updates — the full result set is
    never materialized in memory.

    EXPENSIVE — confirmed live at ~9.4s for the full hash (~79,816-row
    quality-pool universe, genres-NULL-inclusive). Never called from the
    cheap per-request compatibility-gate path.
    """
    hasher = hashlib.sha256()

    def _feed(label: str, cursor) -> None:
        hasher.update(label.encode("utf-8"))
        hasher.update(b"\n")
        n = 0
        for row in cursor:
            hasher.update(json.dumps(list(row), separators=(",", ":")).encode("utf-8"))
            hasher.update(b"\n")
            n += 1
        hasher.update(f"__count__:{n}\n".encode("utf-8"))

    _feed(
        "titles[quality_pool:tconst,genres]",
        conn.execute(
            f"""
            SELECT t.tconst, t.genres
            FROM titles t
            WHERE {QUALITY_POOL_WHERE}
            ORDER BY t.tconst
            """
        ),
    )
    _feed(
        "title_enrichment.tmdb_genres",
        conn.execute(
            "SELECT tconst, tmdb_genres FROM title_enrichment "
            "WHERE tmdb_genres IS NOT NULL ORDER BY tconst"
        ),
    )
    _feed(
        "title_wikidata_genres",
        conn.execute(
            "SELECT tconst, genre_qid, genre_label FROM title_wikidata_genres "
            "ORDER BY tconst, genre_qid"
        ),
    )
    return hasher.hexdigest()


# R4-2C.1B (controller closure #6): identifies the hashing ALGORITHM
# compute_genre_source_population_identity() implements (which tables/
# columns, in what order, with what serialization) — bump only if that
# algorithm's shape changes in a way that would hash identical
# underlying data differently, mirroring `pipeline.source_snapshot.
# SOURCE_SNAPSHOT_IDENTITY_VERSION`'s convention exactly.
GENRE_SOURCE_POPULATION_IDENTITY_VERSION = "genre-source-population@1"


def genre_source_population_identity_versioned(conn: sqlite3.Connection) -> str:
    """Versioned wrapper — `f"{version}:{sha256}"`, the same convention
    `pipeline.source_snapshot.SourceSnapshot.identity()` uses for the
    other six CORE components. `compute_genre_source_population_
    identity()` itself deliberately keeps returning a bare hexdigest
    (its original R4-2B contract — many existing call sites/tests
    depend on exactly that shape); this wrapper exists specifically for
    consumers (e.g. the R4-2C shadow manifest) that want genre's source
    identity versioned consistently with the other six."""
    return f"{GENRE_SOURCE_POPULATION_IDENTITY_VERSION}:{compute_genre_source_population_identity(conn)}"


# ── DISCOVER-FRESH: pure, read-only TF-IDF vocabulary fits ──────────

_GENRE_WD_TFIDF_FIT_KWARGS = {"max_features": 50, "stop_words": "english", "min_df": 3}
_KEYWORD_TFIDF_FIT_KWARGS = {
    "max_features": KEYWORD_TF_IDF_MAX_FEATURES,
    "stop_words": "english",
    "ngram_range": (1, 2),
    "min_df": 2,
    "max_df": 0.8,
}
_MOOD_TFIDF_FIT_KWARGS = {"max_features": 169, "min_df": 2}

# R4-2B.4 (controller closure #3): every TfidfVectorizer.get_params()
# name reviewed against the installed sklearn version (1.8.0), classified
# as either "captured" (below) or "deliberately excluded, with reason":
#
#   vocabulary   EXCLUDED — represented separately via ordered_terms
#                (the actual frozen coordinate list); duplicating it
#                inside `params` too would be redundant and could drift
#                out of sync with ordered_terms if ever edited by hand.
#
# All other 20 parameters (input, encoding, decode_error, strip_accents,
# lowercase, preprocessor, tokenizer, analyzer, stop_words,
# token_pattern, ngram_range, max_df, min_df, max_features, binary,
# dtype, norm, use_idf, smooth_idf, sublinear_tf) can affect
# tokenization, preprocessing, vocabulary selection, coordinate
# interpretation, or numeric output — captured unconditionally, not
# just the ones the caller happened to pass as fit_kwargs, so a silent
# sklearn-default change is itself visible in the contract identity.
_TFIDF_RELEVANT_PARAM_NAMES = (
    "input", "encoding", "decode_error", "strip_accents", "lowercase",
    "preprocessor", "tokenizer", "analyzer", "stop_words", "token_pattern",
    "ngram_range", "max_df", "min_df", "max_features", "binary", "dtype",
    "norm", "use_idf", "smooth_idf", "sublinear_tf",
)
# The subset relevant to RE-USING an already-fixed vocabulary (i.e. what
# a frozen-contract encoder must pass when reconstructing a
# TfidfVectorizer(vocabulary=...)) — everything EXCEPT max_features/
# min_df/max_df, which only affect vocabulary SELECTION during a fit,
# not transformation against an already-fixed vocabulary. They remain
# in the CONTRACT (they affected the original discovery) but are not
# passed to make_vectorizer()'s reconstructed instance.
_TFIDF_FIT_ONLY_PARAM_NAMES = ("max_features", "min_df", "max_df")
_TFIDF_REUSE_RELEVANT_PARAM_NAMES = tuple(
    n for n in _TFIDF_RELEVANT_PARAM_NAMES if n not in _TFIDF_FIT_ONLY_PARAM_NAMES
)

# dtype values like `numpy.float64` are Python type objects — not
# JSON-serializable, and a bare repr() would encode an unstable memory
# identity, not a reproducible value. Stored/parsed as a plain name
# ("float64") instead.
_DTYPE_PARAM_NAME = "dtype"


class UnrepresentableTfidfParameterError(RuntimeError):
    """Raised when a TfidfVectorizer parameter this project has never
    used (e.g. a custom callable `tokenizer`/`preprocessor`/`analyzer`)
    cannot be deterministically serialized into a reconstructable build
    contract. Fails closed rather than silently hashing a repr()/memory
    address that would look plausible but isn't actually reproducible."""


def _serialize_tfidf_param_value(name: str, value):
    if name == _DTYPE_PARAM_NAME:
        return getattr(value, "__name__", str(value))
    if isinstance(value, tuple):
        return list(value)
    if value is None or isinstance(value, (str, int, float, bool, list)):
        return value
    raise UnrepresentableTfidfParameterError(
        f"TfidfVectorizer parameter {name!r} = {value!r} ({type(value).__name__}) "
        "is not a deterministically JSON-serializable value (e.g. a custom "
        "callable) — cannot be recorded in a reconstructable build contract"
    )


def _deserialize_tfidf_param_value(name: str, value):
    if name == _DTYPE_PARAM_NAME and isinstance(value, str):
        return getattr(np, value, np.float64)
    if name == "ngram_range" and isinstance(value, list):
        return tuple(value)
    return value


def _tfidf_relevant_params(vectorizer: TfidfVectorizer) -> dict:
    raw = vectorizer.get_params()
    result = {
        name: _serialize_tfidf_param_value(name, raw.get(name))
        for name in _TFIDF_RELEVANT_PARAM_NAMES
    }
    result["sklearn_version"] = sklearn.__version__
    return result


def _fit_tfidf_vocab(corpus: list[str] | None, fit_kwargs: dict) -> TfidfDiscoveryResult:
    """Shared pure-fit core. `corpus is None` means a required source
    table was absent (SOURCE_ABSENT — no vectorizer is even
    constructed, since there is no fitting parameter contract to
    report against a nonexistent source); an empty/all-blank corpus is
    EMPTY (source present, genuinely nothing to fit from); a corpus
    that exists but yields no surviving vocabulary is UNFITTABLE.

    R4-2B.3 (controller closure #C): the vectorizer — and therefore its
    full parameter set — is now constructed BEFORE the empty-corpus
    check, so EMPTY and UNFITTABLE both carry the real fitting
    parameter contract in `params`, not just FITTED. Two fresh
    discoveries that both land on the same 0-width state under
    different vectorizer settings must not be indistinguishable."""
    if corpus is None:
        return TfidfDiscoveryResult(state=DiscoveryState.SOURCE_ABSENT)

    vectorizer = TfidfVectorizer(**fit_kwargs)
    params = _tfidf_relevant_params(vectorizer)

    non_empty = [c for c in corpus if c and c.strip()]
    if not non_empty:
        return TfidfDiscoveryResult(state=DiscoveryState.EMPTY, params=params)

    try:
        vectorizer.fit(corpus)
    except ValueError:
        return TfidfDiscoveryResult(state=DiscoveryState.UNFITTABLE, params=params)
    ordered_terms = tuple(
        term for term, _ in sorted(vectorizer.vocabulary_.items(), key=lambda kv: kv[1])
    )
    if not ordered_terms:
        return TfidfDiscoveryResult(state=DiscoveryState.UNFITTABLE, params=params)
    return TfidfDiscoveryResult(
        state=DiscoveryState.FITTED,
        ordered_terms=ordered_terms,
        params=params,
    )


def _describe_legacy_tfidf(conn: sqlite3.Connection, metadata_key: str) -> TfidfDiscoveryResult:
    """DESCRIBE-LEGACY: whatever is currently persisted under
    feature_metadata[metadata_key], or NEEDS_FIT if nothing is (the
    real non-force builder would fit and save one on its next run —
    NOT the same claim as "this segment is 0-width"). Original fit
    parameters were never recorded historically, so a FITTED legacy
    result's `params` only documents that gap rather than fabricating
    values."""
    read = _read_feature_metadata(conn, metadata_key)
    if read.state == MetadataKeyState.MALFORMED_VALUE:
        raise MalformedPersistedVocabularyError(
            f"feature_metadata[{metadata_key!r}]: persisted value is not valid JSON"
        )
    if read.state != MetadataKeyState.VALUE_PRESENT or not read.value:
        return TfidfDiscoveryResult(state=DiscoveryState.NEEDS_FIT)
    _validate_index_mapping(read.value, source=metadata_key, require_contiguous=True)
    ordered_terms = tuple(term for term, _ in sorted(read.value.items(), key=lambda kv: kv[1]))
    return TfidfDiscoveryResult(
        state=DiscoveryState.FITTED,
        ordered_terms=ordered_terms,
        params={
            "note": "legacy-persisted vocabulary; original TfidfVectorizer "
                    "fit parameters were not recorded at fit time",
        },
    )


def _genre_wd_tfidf_corpus(conn: sqlite3.Connection) -> list[str] | None:
    """Read-only reconstruction of build_features._build_genre_vectors's
    exact Wikidata-label TF-IDF corpus. Returns None (SOURCE_ABSENT) if
    a required table is missing; otherwise a (possibly empty) list."""
    if not (_table_exists(conn, "titles") and _table_exists(conn, "title_wikidata_genres")):
        return None
    pool_rows = conn.execute(
        f"""
        SELECT t.tconst
        FROM titles t
        WHERE t.genres IS NOT NULL AND t.genres != ''
          AND {QUALITY_POOL_WHERE}
        ORDER BY t.tconst
        """
    ).fetchall()
    tconst_list = [r[0] for r in pool_rows]

    wd_label_docs: dict[str, list[str]] = {}
    for tconst, label in conn.execute(
        "SELECT tconst, genre_label FROM title_wikidata_genres ORDER BY tconst, genre_qid"
    ).fetchall():
        wd_label_docs.setdefault(tconst, []).append(label or "")

    ordered_tconsts = [t for t in tconst_list if t in wd_label_docs]
    return [" ".join(wd_label_docs.get(t, [])) for t in ordered_tconsts]


def discover_genre_wd_tfidf_fit(conn: sqlite3.Connection) -> TfidfDiscoveryResult:
    """PURE (read-only, never writes feature_metadata) fit of the genre
    Wikidata-label TF-IDF vocabulary from the CURRENT live corpus, exact
    same settings build_features.py passes to _get_or_fit_tfidf.
    EXPENSIVE (same quality-pool scan as
    compute_genre_source_population_identity)."""
    return _fit_tfidf_vocab(_genre_wd_tfidf_corpus(conn), _GENRE_WD_TFIDF_FIT_KWARGS)


def _keyword_tfidf_corpus(conn: sqlite3.Connection) -> list[str] | None:
    if not _table_exists(conn, "title_keywords"):
        return None
    rows = conn.execute(
        """
        SELECT tk.tconst, GROUP_CONCAT(tk.keyword, '|')
        FROM title_keywords tk
        GROUP BY tk.tconst
        ORDER BY tk.tconst
        """
    ).fetchall()
    corpus = []
    for _, raw in rows:
        raw = raw or ""
        keywords = [kw.strip().replace(" ", "_") for kw in raw.split("|") if kw.strip()]
        corpus.append(" ".join(keywords))
    return corpus


def discover_keyword_tfidf_fit(conn: sqlite3.Connection) -> TfidfDiscoveryResult:
    """PURE fit of the keyword TF-IDF vocabulary from the live
    title_keywords corpus, exact same settings as
    build_features._build_keyword_vectors."""
    return _fit_tfidf_vocab(_keyword_tfidf_corpus(conn), _KEYWORD_TFIDF_FIT_KWARGS)


def _mood_tfidf_corpus(conn: sqlite3.Connection) -> list[str] | None:
    """Reuses the real _mood_keyword_matches() matcher via a LOCAL
    import (keeps this module's import graph independent of
    build_features at load time) rather than duplicating its
    word-boundary+suffix regex — "do not approximate.\""""
    if not _table_exists(conn, "title_keywords"):
        return None
    from pipeline.build_features import _mood_keyword_matches

    rows = conn.execute(
        "SELECT tconst, keyword FROM title_keywords ORDER BY tconst"
    ).fetchall()
    mood_kw_data: dict[str, list[str]] = {}
    for tconst, keyword in rows:
        kw = (keyword or "").lower()
        for mood, keywords in MOOD_KEYWORD_GROUPS.items():
            if any(_mood_keyword_matches(mk.lower(), kw) for mk in keywords):
                mood_kw_data.setdefault(tconst, []).append(kw)
                break
    if not mood_kw_data:
        return []
    tconst_list = sorted(mood_kw_data.keys())
    return [" ".join(mood_kw_data[t]) for t in tconst_list]


def discover_mood_tfidf_fit(conn: sqlite3.Connection) -> TfidfDiscoveryResult:
    """PURE fit of the mood-keyword TF-IDF vocabulary, exact same
    settings as build_features._build_mood_vectors. Mirrors that
    function's own `len(non_empty) > 5` fit gate — too little data is
    UNFITTABLE (the real builder wouldn't even attempt a fit), distinct
    from EMPTY (no data at all) or SOURCE_ABSENT (no table)."""
    corpus = _mood_tfidf_corpus(conn)
    if corpus is None:
        return TfidfDiscoveryResult(state=DiscoveryState.SOURCE_ABSENT)
    non_empty = [c for c in corpus if c.strip()]
    if not non_empty:
        return TfidfDiscoveryResult(state=DiscoveryState.EMPTY)
    if len(non_empty) <= 5:
        return TfidfDiscoveryResult(state=DiscoveryState.UNFITTABLE)
    return _fit_tfidf_vocab(corpus, _MOOD_TFIDF_FIT_KWARGS)


# ── Typed encoder contracts (R4-2B.2 controller closure #4/#12) ─────


@dataclass(frozen=True)
class GenreEncoderContract:
    """The ONE coordinate authority for the genre component. Carries
    everything needed to both DESCRIBE a manifest identity and DRIVE
    `pipeline.build_features._build_genre_vectors(contract=...)`'s
    actual encoding — no other function independently re-derives
    canonical/QID/TF-IDF vocabulary once this object exists."""

    canonical_vocab: tuple[str, ...]
    wd_qid_vocab: tuple[str, ...]
    wd_qid_vocab_source: str  # "legacy" | "fresh"
    wd_tfidf: TfidfDiscoveryResult
    genre_mapping_table_state: str
    wikidata_genres_table_state: str
    genre_mapping_crosswalk_hash: str
    source_population_identity: str
    source_population_resolved: bool

    @property
    def dimension(self) -> int | None:
        if not self.wd_tfidf.is_resolved:
            return None
        return len(self.canonical_vocab) + len(self.wd_qid_vocab) + self.wd_tfidf.dimension

    def to_component_spec(self) -> ComponentSpec:
        identity = {
            **_static_config_hashes(),
            "canonical_vocab_hash": _hash_json(list(self.canonical_vocab)),
            "canonical_vocab_size": str(len(self.canonical_vocab)),
            "canonical_vocab_ordered_json": json.dumps(list(self.canonical_vocab), separators=(",", ":")),
            "genre_mapping_table_state": self.genre_mapping_table_state,
            "wikidata_genres_table_state": self.wikidata_genres_table_state,
            "wikidata_qid_vocab_hash": _hash_json(list(self.wd_qid_vocab)),
            "wikidata_qid_vocab_size": str(len(self.wd_qid_vocab)),
            "wikidata_qid_vocab_ordered_json": json.dumps(list(self.wd_qid_vocab), separators=(",", ":")),
            "wikidata_qid_vocab_source": self.wd_qid_vocab_source,
            "wikidata_tfidf_vocab_identity": self.wd_tfidf.identity(),
            "wikidata_tfidf_vocab_ordered_json": self.wd_tfidf.ordered_terms_json(),
            "wikidata_tfidf_params_json": self.wd_tfidf.params_json(),
            "wikidata_tfidf_state": self.wd_tfidf.state.value,
            "genre_mapping_crosswalk_hash": self.genre_mapping_crosswalk_hash,
            "source_population_identity": self.source_population_identity,
        }
        unresolved: list[str] = []
        if not self.wd_tfidf.is_resolved:
            unresolved.append("wikidata_tfidf_vocab_identity")
        if not self.source_population_resolved:
            unresolved.append("source_population_identity")

        return ComponentSpec(
            name="genre",
            availability=ComponentAvailability.ENABLED,
            encoder_version="genre@1",
            expected_dim=self.dimension,
            dtype="float32",
            config_identity=identity,
            unresolved_required_identities=tuple(unresolved),
        )

    @classmethod
    def from_component_spec(cls, spec: ComponentSpec) -> "GenreEncoderContract":
        """R4-2C.1A (controller closure #11): the PERSISTED-manifest
        reconstruction path — the exact inverse of `to_component_spec()`.
        A shadow build phase must call this (parsing an already-
        persisted `ComponentSpec`, e.g. from `FeatureBuildManifest.
        from_json()`) rather than re-running `discover_genre_encoder_
        contract()` against the live database a second time. Every
        field read here was written by `to_component_spec()` above —
        this is a lossless roundtrip, not an approximation."""
        ci = spec.config_identity
        wd_tfidf = TfidfDiscoveryResult.from_serialized(
            state=ci["wikidata_tfidf_state"],
            ordered_terms_json=ci["wikidata_tfidf_vocab_ordered_json"],
            params_json=ci["wikidata_tfidf_params_json"],
        )
        return cls(
            canonical_vocab=tuple(json.loads(ci["canonical_vocab_ordered_json"])),
            wd_qid_vocab=tuple(json.loads(ci["wikidata_qid_vocab_ordered_json"])),
            wd_qid_vocab_source=ci["wikidata_qid_vocab_source"],
            wd_tfidf=wd_tfidf,
            genre_mapping_table_state=ci["genre_mapping_table_state"],
            wikidata_genres_table_state=ci["wikidata_genres_table_state"],
            genre_mapping_crosswalk_hash=ci["genre_mapping_crosswalk_hash"],
            source_population_identity=ci["source_population_identity"],
            source_population_resolved=(
                "source_population_identity" not in spec.unresolved_required_identities
            ),
        )


def discover_genre_encoder_contract(
    conn: sqlite3.Connection,
    *,
    source_population_identity: str | None = None,
    wd_tfidf_fit: TfidfDiscoveryResult | None = None,
    fresh_wd_qid_vocab: tuple[str, ...] | None = None,
) -> GenreEncoderContract:
    """Assembles the genre component's typed coordinate authority.

    `fresh_wd_qid_vocab`: a DISCOVER-FRESH result from
    discover_fresh_wd_qid_contract(conn) — when supplied, used INSTEAD
    of the LEGACY-describing discover_wd_qid_order(conn) (controller
    closure #5 — this is the actual fix, not an additional option
    alongside the legacy call).

    `wd_tfidf_fit`: a DISCOVER-FRESH result from
    discover_genre_wd_tfidf_fit(conn) — when supplied, used instead of
    describing legacy feature_metadata.

    `source_population_identity`: real value from
    compute_genre_source_population_identity(conn); omit to preserve
    the disclosed sentinel + fail-closed default.

    Every parameter omitted reproduces R4-2A/R4-2B/R4-2B.1's exact
    DESCRIBE-LEGACY behavior."""
    canonical = tuple(_canonical_genre_vocabulary(conn))

    if fresh_wd_qid_vocab is not None:
        qids = fresh_wd_qid_vocab
        qid_source = "fresh"
    else:
        qids = tuple(discover_wd_qid_order(conn))
        qid_source = "legacy"

    wd_tfidf = wd_tfidf_fit if wd_tfidf_fit is not None else _describe_legacy_tfidf(
        conn, "genre_wd_label_tfidf_vocab"
    )

    if source_population_identity is not None:
        pop_identity = source_population_identity
        pop_resolved = True
    else:
        pop_identity = SOURCE_POPULATION_IDENTITY_NOT_COMPUTED
        pop_resolved = False

    return GenreEncoderContract(
        canonical_vocab=canonical,
        wd_qid_vocab=qids,
        wd_qid_vocab_source=qid_source,
        wd_tfidf=wd_tfidf,
        genre_mapping_table_state=_genre_mapping_table_state(conn),
        wikidata_genres_table_state=_wikidata_genres_table_state(conn),
        genre_mapping_crosswalk_hash=_genre_mapping_crosswalk_hash(conn),
        source_population_identity=pop_identity,
        source_population_resolved=pop_resolved,
    )


def build_genre_component(
    conn: sqlite3.Connection,
    *,
    source_population_identity: str | None = None,
    wd_tfidf_fit: TfidfDiscoveryResult | None = None,
    fresh_wd_qid_vocab: tuple[str, ...] | None = None,
) -> ComponentSpec:
    """Thin wrapper: discover_genre_encoder_contract(...).to_component_spec().
    Kept as a separate entry point for API compatibility with earlier
    R4-2A/R4-2B/R4-2B.1 callers."""
    return discover_genre_encoder_contract(
        conn,
        source_population_identity=source_population_identity,
        wd_tfidf_fit=wd_tfidf_fit,
        fresh_wd_qid_vocab=fresh_wd_qid_vocab,
    ).to_component_spec()


def _resolve_source_population(source_population_identity: str | None) -> tuple[str, bool]:
    """Shared resolution for the optional `source_population_identity`
    override every `build_*_component()` function accepts (R4-2C.1):
    supplying a real value (from `pipeline.source_snapshot`) resolves
    the gate; omitting it preserves the R4-2A/R4-2B disclosed-sentinel
    fail-closed default exactly."""
    if source_population_identity is not None:
        return source_population_identity, True
    return SOURCE_POPULATION_IDENTITY_NOT_COMPUTED, False


def build_keyword_component(
    conn: sqlite3.Connection,
    *,
    tfidf_fit: TfidfDiscoveryResult | None = None,
    source_population_identity: str | None = None,
) -> ComponentSpec:
    """`tfidf_fit`: a DISCOVER-FRESH result from
    discover_keyword_tfidf_fit(conn); omit for DESCRIBE-LEGACY.
    `source_population_identity` (R4-2C.1): real value from
    `pipeline.source_snapshot.compute_keyword_source_snapshot(conn).sha256`;
    omit to preserve the disclosed sentinel + fail-closed default."""
    result = tfidf_fit if tfidf_fit is not None else _describe_legacy_tfidf(conn, "keyword_tfidf_vocab")
    expected_dim = result.dimension if result.is_resolved else KEYWORD_TF_IDF_MAX_FEATURES
    pop_identity, pop_resolved = _resolve_source_population(source_population_identity)
    unresolved = [] if result.is_resolved else ["keyword_tfidf_vocab_identity"]
    if not pop_resolved:
        unresolved.append("source_population_identity")
    return ComponentSpec(
        name="keyword",
        availability=ComponentAvailability.ENABLED,
        encoder_version="keyword_tfidf@1",
        expected_dim=expected_dim,
        dtype="float32",
        config_identity={
            "max_features": str(KEYWORD_TF_IDF_MAX_FEATURES),
            "keyword_tfidf_vocab_identity": result.identity(),
            "keyword_tfidf_vocab_ordered_json": result.ordered_terms_json(),
            "keyword_tfidf_params_json": result.params_json(),
            "keyword_tfidf_state": result.state.value,
            "source_population_identity": pop_identity,
        },
        unresolved_required_identities=tuple(unresolved),
    )


def build_mood_component(
    conn: sqlite3.Connection,
    *,
    tfidf_fit: TfidfDiscoveryResult | None = None,
    source_population_identity: str | None = None,
) -> ComponentSpec:
    """`source_population_identity` (R4-2C.1): real value from
    `pipeline.source_snapshot.compute_mood_source_snapshot(conn).sha256`."""
    n_moods = len(MOOD_KEYWORD_GROUPS)
    n_genres = len(IMDB_GENRES)
    result = tfidf_fit if tfidf_fit is not None else _describe_legacy_tfidf(conn, "mood_tfidf_vocab")
    tfidf_dim = result.dimension if result.is_resolved else None
    expected_dim = (
        n_moods + n_genres * n_moods + tfidf_dim if tfidf_dim is not None else None
    )
    static = _static_config_hashes()
    pop_identity, pop_resolved = _resolve_source_population(source_population_identity)
    unresolved = [] if result.is_resolved else ["mood_tfidf_vocab_identity"]
    if not pop_resolved:
        unresolved.append("source_population_identity")
    return ComponentSpec(
        name="mood",
        availability=ComponentAvailability.ENABLED,
        encoder_version="mood@1",
        expected_dim=expected_dim,
        dtype="float32",
        config_identity={
            "mood_keyword_groups_hash": static["mood_keyword_groups_hash"],
            "mood_group_order_hash": static["mood_group_order_hash"],
            "imdb_genres_hash": static["imdb_genres_hash"],
            "imdb_genres_order_hash": static["imdb_genres_order_hash"],
            "matcher_version": "_mood_keyword_matches@1",
            "mood_tfidf_vocab_identity": result.identity(),
            "mood_tfidf_vocab_ordered_json": result.ordered_terms_json(),
            "mood_tfidf_params_json": result.params_json(),
            "mood_tfidf_state": result.state.value,
            "source_population_identity": pop_identity,
        },
        unresolved_required_identities=tuple(unresolved),
    )


def build_text_component(
    *,
    model_revision: str | None = SENTENCE_MODEL_REVISION,
    source_population_identity: str | None = None,
) -> ComponentSpec:
    """DESCRIBE-LEGACY default is now `SENTENCE_MODEL_REVISION`
    (config.py) — the real builder unconditionally pins to this
    revision as of R4-2B.2, so accurately describing "what the current
    builder code would produce" means defaulting to the real pin, not
    an unresolved sentinel. Pass `model_revision=None` explicitly to
    describe an intentionally-unpinned state (e.g. the legacy
    2026-08-09 store, built before this pin existed) — that still fails
    closed. `source_population_identity` (R4-2C.1): real value from
    `pipeline.source_snapshot.compute_text_source_snapshot(conn).sha256`."""
    pop_identity, pop_resolved = _resolve_source_population(source_population_identity)
    identity = {
        "model_name": SENTENCE_MODEL_NAME,
        "normalize_embeddings": str(TEXT_NORMALIZE_EMBEDDINGS).lower(),
        "text_input_recipe_version": TEXT_INPUT_RECIPE_VERSION,
        "source_population_identity": pop_identity,
    }
    unresolved = [] if pop_resolved else ["source_population_identity"]
    if model_revision is not None:
        identity["model_revision_identity"] = model_revision
    else:
        identity["model_revision_identity"] = MODEL_REVISION_NOT_PINNED
        unresolved.append("model_revision_identity")

    return ComponentSpec(
        name="text",
        availability=ComponentAvailability.ENABLED,
        encoder_version=f"sentence_transformer:{SENTENCE_MODEL_NAME}",
        expected_dim=384,
        dtype="float32",
        config_identity=identity,
        unresolved_required_identities=tuple(unresolved),
    )


@dataclass(frozen=True)
class MetadataEncoderContract:
    """The ONE coordinate authority for the metadata component.

    `source_population_identity` (R4-2C.1, optional, defaults to None):
    real value from
    `pipeline.source_snapshot.compute_metadata_source_snapshot(conn).sha256`
    — omit to preserve the disclosed sentinel + fail-closed default."""

    languages: tuple[str, ...]
    countries: tuple[str, ...]
    decade_bins: tuple[int, ...]
    runtime_bins: tuple[int, ...]
    rating_bins: tuple[int, ...]
    source_population_identity: str | None = None

    @property
    def dimension(self) -> int:
        return (
            len(self.decade_bins)
            + (len(self.runtime_bins) - 1)
            + len(self.languages)
            + len(self.countries)
            + 1  # has_collection flag
            + (len(self.rating_bins) - 1)
        )

    def to_component_spec(self) -> ComponentSpec:
        pop_identity, pop_resolved = _resolve_source_population(self.source_population_identity)
        identity = {
            "lang_vocab_hash": _hash_json(list(self.languages)),
            "lang_vocab_ordered_json": json.dumps(list(self.languages), separators=(",", ":")),
            "lang_vocab_size": str(len(self.languages)),
            "country_vocab_hash": _hash_json(list(self.countries)),
            "country_vocab_ordered_json": json.dumps(list(self.countries), separators=(",", ":")),
            "country_vocab_size": str(len(self.countries)),
            "decade_bins_hash": _hash_json(list(self.decade_bins)),
            "decade_bins_ordered_json": json.dumps(list(self.decade_bins), separators=(",", ":")),
            "runtime_bins_hash": _hash_json(list(self.runtime_bins)),
            "runtime_bins_ordered_json": json.dumps(list(self.runtime_bins), separators=(",", ":")),
            "rating_bins_hash": _hash_json(list(self.rating_bins)),
            "rating_bins_ordered_json": json.dumps(list(self.rating_bins), separators=(",", ":")),
            "source_population_identity": pop_identity,
        }
        unresolved = () if pop_resolved else _SOURCE_POPULATION_REQUIRED
        return ComponentSpec(
            name="metadata",
            availability=ComponentAvailability.ENABLED,
            encoder_version="metadata@1",
            expected_dim=self.dimension,
            dtype="float32",
            config_identity=identity,
            unresolved_required_identities=unresolved,
        )

    @classmethod
    def from_component_spec(cls, spec: ComponentSpec) -> "MetadataEncoderContract":
        """R4-2C.1A (controller closure #12): the PERSISTED-manifest
        reconstruction path — exact inverse of `to_component_spec()`.
        Does not alter any R4-2B coordinate values; purely a
        serialization completion (the ordered bins were previously only
        hashed, never round-trippable)."""
        ci = spec.config_identity
        return cls(
            languages=tuple(json.loads(ci["lang_vocab_ordered_json"])),
            countries=tuple(json.loads(ci["country_vocab_ordered_json"])),
            decade_bins=tuple(json.loads(ci["decade_bins_ordered_json"])),
            runtime_bins=tuple(json.loads(ci["runtime_bins_ordered_json"])),
            rating_bins=tuple(json.loads(ci["rating_bins_ordered_json"])),
            source_population_identity=ci.get("source_population_identity"),
        )


class MetadataSourceAbsentError(RuntimeError):
    """Raised by discover_metadata_lang_country_contract when a required
    structural table (titles) does not exist at all — distinct from a
    genuinely empty SELECTED population, which returns a valid, frozen
    zero-vocabulary MetadataEncoderContract instead (R4-2B.3 controller
    closure #8).

    discover_metadata_lang_country_contract() NEVER returns bare None —
    that value is reserved exclusively for "the caller did not supply a
    contract" at build_metadata_component()/_build_metadata_vectors()'s
    own `contract=None` parameter default. Returning None from THIS
    function for either "structural absence" or "empty population"
    would let a caller that ran fresh discovery, got nothing back, and
    passed the result straight through accidentally fall back to legacy
    live-ranking — exactly the unsafe ambiguity this exception and the
    always-valid-empty-contract fix below close."""


def discover_metadata_lang_country_contract(conn: sqlite3.Connection) -> MetadataEncoderContract:
    """PURE read-only discovery of the metadata component's typed
    coordinate contract — mirrors build_features._build_metadata_vectors's
    exact selection query and top-20-by-frequency ranking, but adds an
    EXPLICIT secondary lexical tie-break the real builder's plain
    `sorted(counts, key=counts.get, reverse=True)` does not have.

    Raises MetadataSourceAbsentError if the `titles` table doesn't
    exist. Returns a valid MetadataEncoderContract with empty
    `languages=()`/`countries=()` (NOT None) if the table exists but the
    selected population is empty — this is itself a legitimate, frozen,
    explicit "no language/country coordinates" contract, distinguishable
    from "discovery wasn't run at all."

    EXPENSIVE (same-shaped quality-pool scan) — never called from the
    cheap default gate path.
    """
    if not _table_exists(conn, "titles"):
        raise MetadataSourceAbsentError("titles table does not exist")
    # Mirrors build_features._build_metadata_vectors's own pool WHERE:
    # its LEFT JOIN means "te.tconst IS NOT NULL" is that function's own
    # equivalent of QUALITY_POOL_WHERE's EXISTS-based enrichment check.
    rows = conn.execute(
        f"""
        SELECT t.tconst, te.original_language, te.origin_country
        FROM titles t
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        WHERE (t.startYear IS NOT NULL OR t.runtimeMinutes IS NOT NULL)
          AND {QUALITY_POOL_WHERE}
        ORDER BY t.tconst
        """
    ).fetchall()
    # NOTE: deliberately no `if not rows: return None` here (R4-2B.3
    # fix) — an empty population still produces a valid, frozen
    # zero-vocabulary contract below.

    lang_counts: dict[str, int] = {}
    country_counts: dict[str, int] = {}
    for _, lang, countries_raw in rows:
        if lang:
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
        if countries_raw:
            try:
                for c in json.loads(countries_raw):
                    country_counts[c] = country_counts.get(c, 0) + 1
            except (json.JSONDecodeError, TypeError):
                pass

    top_langs = tuple(sorted(lang_counts, key=lambda l: (-lang_counts[l], l))[:20])
    top_countries = tuple(sorted(country_counts, key=lambda c: (-country_counts[c], c))[:20])
    return MetadataEncoderContract(
        languages=top_langs,
        countries=top_countries,
        decade_bins=tuple(METADATA_DECADE_BINS),
        runtime_bins=tuple(METADATA_RUNTIME_BINS),
        rating_bins=tuple(METADATA_RATING_BINS),
    )


def build_metadata_component(
    conn: sqlite3.Connection,
    *,
    contract: MetadataEncoderContract | None = None,
) -> ComponentSpec:
    """`contract`: a DISCOVER-FRESH MetadataEncoderContract from
    discover_metadata_lang_country_contract(conn) — when supplied,
    freezes an explicit, deterministic (tie-broken) ordered vocabulary
    and the component resolves fully with an exact computed dimension.
    Omitted (default — preserves R4-2B behavior), the component fails
    closed via LANG_COUNTRY_VOCAB_IDENTITY_NOT_COMPUTED.

    NOTE this does not itself change `_build_metadata_vectors`'s legacy
    runtime behavior when contract=None — that function ALSO now
    accepts the identical typed `contract=` kwarg directly (R4-2B.2),
    so a caller wiring a DISCOVER-FRESH MetadataEncoderContract through
    to the real encoder gets its language/country columns from the
    SAME frozen object this function describes, not a second
    independent live-rank."""
    if contract is not None:
        return contract.to_component_spec()

    return ComponentSpec(
        name="metadata",
        availability=ComponentAvailability.ENABLED,
        encoder_version="metadata@1",
        expected_dim=None,
        dtype="float32",
        config_identity={
            "source_population_identity": SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
            "lang_country_vocab_identity": LANG_COUNTRY_VOCAB_IDENTITY_NOT_COMPUTED,
        },
        unresolved_required_identities=(
            "source_population_identity", "lang_country_vocab_identity",
        ),
    )


def build_quality_component(*, source_population_identity: str | None = None) -> ComponentSpec:
    """`source_population_identity` (R4-2C.1): real value from
    `pipeline.source_snapshot.compute_quality_source_snapshot(conn).sha256`."""
    pop_identity, pop_resolved = _resolve_source_population(source_population_identity)
    return ComponentSpec(
        name="quality",
        availability=ComponentAvailability.ENABLED,
        encoder_version="quality@1",
        expected_dim=18,
        dtype="float32",
        config_identity={
            "award_ceremony_names_order_hash": _static_config_hashes()[
                "award_ceremony_names_order_hash"
            ],
            "source_population_identity": pop_identity,
        },
        unresolved_required_identities=() if pop_resolved else _SOURCE_POPULATION_REQUIRED,
    )


def build_person_component(*, source_population_identity: str | None = None) -> ComponentSpec:
    """`source_population_identity` (R4-2C.1): real value from
    `pipeline.source_snapshot.compute_person_source_snapshot(conn).sha256`."""
    pop_identity, pop_resolved = _resolve_source_population(source_population_identity)
    return ComponentSpec(
        name="person",
        availability=ComponentAvailability.ENABLED,
        encoder_version="person_set@1",
        expected_dim=None,
        dtype="json",
        config_identity={
            "top_k": "5",
            "source_population_identity": pop_identity,
        },
        unresolved_required_identities=() if pop_resolved else _SOURCE_POPULATION_REQUIRED,
    )


def build_watch2vec_component(*, enabled: bool = True) -> ComponentSpec:
    return ComponentSpec(
        name="watch2vec",
        availability=ComponentAvailability.ENABLED if enabled else ComponentAvailability.DISABLED,
        encoder_version="watch2vec@1" if enabled else None,
        expected_dim=WATCH2VEC_DIM if enabled else None,
        dtype="float32",
        config_identity={"dim": str(WATCH2VEC_DIM)} if enabled else {},
    )


def build_nn_embedding_component(*, enabled: bool = True) -> ComponentSpec:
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
    genre_source_population_identity: str | None = None,
    genre_wd_tfidf_fit: TfidfDiscoveryResult | None = None,
    genre_fresh_wd_qid_vocab: tuple[str, ...] | None = None,
    keyword_tfidf_fit: TfidfDiscoveryResult | None = None,
    keyword_source_population_identity: str | None = None,
    mood_tfidf_fit: TfidfDiscoveryResult | None = None,
    mood_source_population_identity: str | None = None,
    text_model_revision: str | None = SENTENCE_MODEL_REVISION,
    text_source_population_identity: str | None = None,
    metadata_contract: MetadataEncoderContract | None = None,
    quality_source_population_identity: str | None = None,
    person_source_population_identity: str | None = None,
) -> FeatureBuildManifest:
    """The contract `pipeline.build_features`'s current code would
    produce if it ran right now (DESCRIBE-LEGACY), unless a caller
    supplies one or more DISCOVER-FRESH results explicitly. Every
    fresh-related keyword argument defaults to None (preserving
    R4-2A/R4-2B/R4-2B.1 behavior for build_features.py's own gate call,
    which passes none of them) EXCEPT `text_model_revision`, which
    defaults to the real `SENTENCE_MODEL_REVISION` pin — accurately
    describing today's builder, which unconditionally passes that
    revision now."""
    components = (
        build_genre_component(
            conn,
            source_population_identity=genre_source_population_identity,
            wd_tfidf_fit=genre_wd_tfidf_fit,
            fresh_wd_qid_vocab=genre_fresh_wd_qid_vocab,
        ),
        build_keyword_component(
            conn, tfidf_fit=keyword_tfidf_fit,
            source_population_identity=keyword_source_population_identity,
        ),
        build_mood_component(
            conn, tfidf_fit=mood_tfidf_fit,
            source_population_identity=mood_source_population_identity,
        ),
        build_text_component(
            model_revision=text_model_revision,
            source_population_identity=text_source_population_identity,
        ),
        build_metadata_component(conn, contract=metadata_contract),
        build_quality_component(source_population_identity=quality_source_population_identity),
        build_person_component(source_population_identity=person_source_population_identity),
        build_watch2vec_component(enabled=watch2vec_enabled),
        build_nn_embedding_component(enabled=nn_embedding_enabled),
    )
    return FeatureBuildManifest(
        manifest_format_version=MANIFEST_FORMAT_VERSION,
        feature_store_contract_version=FEATURE_STORE_CONTRACT_VERSION,
        builder_contract_id=BUILDER_CONTRACT_ID,
        components=components,
    )


def validate_vector_against_component(
    vec: np.ndarray, component: ComponentSpec, *, allow_nd: bool = False,
) -> None:
    """Reusable shape/dtype/value validation for one component's vector
    against its ComponentSpec. Raises ValueError; never coerces/reshapes.

    Dense (float32) components only — JSON/person-set components raise
    immediately pointing at a different validation path."""
    if component.dtype != "float32":
        raise ValueError(
            f"{component.name}: dense vector validation is not applicable to "
            f"dtype {component.dtype!r} (e.g. json/person-set components) — "
            "use a separate validation path for this component"
        )
    if not isinstance(vec, np.ndarray):
        raise ValueError(f"{component.name}: expected a numpy array, got {type(vec)!r}")
    if not allow_nd and vec.ndim != 1:
        raise ValueError(f"{component.name}: expected a 1-D vector, got shape {vec.shape}")
    if vec.dtype != np.float32:
        raise ValueError(
            f"{component.name}: vector dtype {vec.dtype} does not match "
            f"component contract dtype {component.dtype!r}"
        )
    if not np.all(np.isfinite(vec)):
        raise ValueError(f"{component.name}: vector contains NaN/inf values")
    if component.expected_dim is not None:
        if vec.shape[-1] != component.expected_dim:
            raise ValueError(
                f"{component.name}: vector dimension {vec.shape[-1]} does not "
                f"match component contract expected_dim {component.expected_dim}"
            )
        if not allow_nd:
            expected_bytes = component.expected_dim * vec.dtype.itemsize
            if vec.nbytes != expected_bytes:
                raise ValueError(
                    f"{component.name}: byte length {vec.nbytes} does not match "
                    f"expected {expected_bytes} for dim {component.expected_dim} "
                    f"dtype {vec.dtype}"
                )

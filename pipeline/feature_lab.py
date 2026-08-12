"""
pipeline/feature_lab.py — read-only support code for the Lab / Feature
Preview UI (R4-2C.2A).

Every function in this module is READ ONLY: no `INSERT`/`UPDATE`/
`DELETE`/`CREATE`/`DROP`/`ALTER`, no `conn.commit()`. It never installs
the feature-store schema, never creates a shadow table, never runs a
shadow build, and never marks anything ACTIVE. It exists purely to let
`/api/lab/...` describe the CURRENT legacy `title_features` store and,
once one exists, a validated COMPLETE shadow build — side by side,
without ever touching which table normal production code reads.

Two explicit READ targets, never a swap:
  - `resolve_legacy_target()`      -> FeatureStoreTarget.active()
  - `resolve_shadow_target(...)`   -> a validated COMPLETE build's target

Ranking reuses `recommender.py`'s existing candidate-preselection +
feature-loading functions (parameterized by table name, R4-2C.2A) and
`scorers.registry` (including the new `compute_breakdown()` — see
scorers.py) — no second similarity formula.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

import numpy as np

from pipeline.feature_manifest import ComponentAvailability, FeatureBuildManifest
from pipeline.feature_store_target import FeatureStoreTarget

# ── Errors ───────────────────────────────────────────────────────────


class LabBuildNotAvailableError(Exception):
    """A requested shadow build_id does not resolve to a usable,
    validated COMPLETE build with an existing target table."""


# ── Shared helpers ───────────────────────────────────────────────────


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


# component name (as used in FeatureBuildManifest/legacy summary) ->
# (scorer registry name, title_features BLOB column). "person" has no
# BLOB column (JSON list in person_set) and is handled separately.
_COMPONENT_TABLE = {
    "genre": ("genre", "genre_vector"),
    "keyword": ("keyword", "keyword_vector"),
    "text": ("text", "text_embedding"),
    "metadata": ("metadata", "metadata_vector"),
    "mood": ("mood", "mood_vector"),
    "quality": ("quality", "quality_vector"),
    "watch2vec": ("watch2vec", "watch2vec"),
    "nn_embedding": ("nn", "nn_embedding"),
}
# CORE order Louise should see components in (matches R4-2C's own
# component ordering; watch2vec/nn_embedding last since they're the two
# structurally-excluded-from-shadow components).
COMPONENT_DISPLAY_ORDER = (
    "genre", "keyword", "text", "metadata", "mood", "quality", "person",
    "watch2vec", "nn_embedding",
)


# ── Store targets ────────────────────────────────────────────────────


def resolve_legacy_target() -> FeatureStoreTarget:
    return FeatureStoreTarget.active()


def resolve_shadow_target(
    conn: sqlite3.Connection, build_id: str,
) -> tuple[FeatureStoreTarget, FeatureBuildManifest]:
    """Validates `build_id`, requires a COMPLETE `feature_builds` row,
    requires its target table to actually exist. Never accepts a raw
    table name — the browser only ever supplies `build_id`."""
    target = FeatureStoreTarget.shadow(build_id)  # raises ValueError on unsafe build_id

    if not _table_exists(conn, "feature_builds"):
        raise LabBuildNotAvailableError("no shadow generation exists yet")

    row = conn.execute(
        "SELECT status, manifest_json, target_table FROM feature_builds WHERE build_id = ?",
        (build_id,),
    ).fetchone()
    if row is None:
        raise LabBuildNotAvailableError(f"no build with build_id {build_id!r}")
    if row["status"] != "COMPLETE":
        raise LabBuildNotAvailableError(
            f"build {build_id!r} is {row['status']}, not COMPLETE — only COMPLETE "
            f"builds are selectable for preview"
        )
    if row["target_table"] != target.table_name:
        raise LabBuildNotAvailableError(
            f"build {build_id!r} target_table {row['target_table']!r} does not match "
            f"the expected {target.table_name!r} — refusing to guess"
        )
    if not _table_exists(conn, target.table_name):
        raise LabBuildNotAvailableError(
            f"build {build_id!r} is COMPLETE but its table {target.table_name!r} is missing"
        )
    manifest = FeatureBuildManifest.from_json(row["manifest_json"])
    return target, manifest


# ── Status / build listing ───────────────────────────────────────────


def list_shadow_builds(conn: sqlite3.Connection) -> list[dict]:
    """READ ONLY. `[]` if `feature_builds` doesn't exist (today's normal
    production state) — never auto-installs the schema to check."""
    if not _table_exists(conn, "feature_builds"):
        return []
    rows = conn.execute(
        "SELECT build_id, status, target_table, created_at, completed_at, "
        "row_count, fingerprint, failure_reason FROM feature_builds "
        "ORDER BY created_at DESC"
    ).fetchall()
    builds = []
    for r in rows:
        fingerprint = r["fingerprint"] or ""
        builds.append({
            "buildId": r["build_id"],
            "status": r["status"],
            "targetTable": r["target_table"],
            "createdAt": r["created_at"],
            "completedAt": r["completed_at"],
            "rowCount": r["row_count"],
            "fingerprintShort": fingerprint[:12],
            "fingerprint": fingerprint,
            "failureReason": r["failure_reason"],
            "selectable": r["status"] == "COMPLETE",
        })
    return builds


def get_legacy_store_summary(conn: sqlite3.Connection) -> dict:
    """READ ONLY. Describes the CURRENT active `title_features` store as
    it actually is: unmanifested, dimensions OBSERVED from stored BLOBs
    (never a fabricated coordinate contract), one cheap `LIMIT 1`
    existence probe per component rather than a full-table `COUNT`."""
    row_count = conn.execute("SELECT COUNT(*) FROM title_features").fetchone()[0]
    # A real MIN/MAX(built_at) requires a full-table scan (no index on
    # built_at) — measured 17s against the live 1.6M-row production
    # table. One sampled value is sufficient here: docs/
    # CONTROLLER_HANDOFF.md §4 already established this is a single
    # one-shot build timestamp shared by every row, never incrementally
    # updated, so a genuine min != max range is not expected to exist.
    built_at_sample = conn.execute(
        "SELECT built_at FROM title_features LIMIT 1"
    ).fetchone()
    built_at_value = built_at_sample[0] if built_at_sample else None

    components = {}
    for name, (_, col) in _COMPONENT_TABLE.items():
        sample = conn.execute(
            f"SELECT {col} FROM title_features WHERE {col} IS NOT NULL LIMIT 1"
        ).fetchone()
        if sample is None or sample[0] is None:
            components[name] = {"available": False, "dimension": None}
        else:
            components[name] = {
                "available": True,
                "dimension": len(sample[0]) // 4,  # stored float32
            }
    person_sample = conn.execute(
        "SELECT 1 FROM title_features WHERE person_set IS NOT NULL AND person_set != '[]' LIMIT 1"
    ).fetchone()
    components["person"] = {"available": person_sample is not None, "dimension": None}

    return {
        "label": "Legacy / Active",
        "tableName": "title_features",
        "manifested": False,
        "rowCount": row_count,
        "builtAtSample": built_at_value,
        "components": components,
    }


def get_shadow_store_summary(manifest: FeatureBuildManifest, build_row: dict) -> dict:
    """Describes a validated COMPLETE shadow build using its own
    manifest as the coordinate authority — never observed-from-BLOB
    guessing like the legacy summary above."""
    components = {}
    for name in _COMPONENT_TABLE:
        spec = manifest.component(name)
        if spec is None:
            components[name] = {"available": False, "dimension": None}
            continue
        components[name] = {
            "available": spec.availability == ComponentAvailability.ENABLED,
            "dimension": spec.expected_dim,
            "disabled": spec.availability == ComponentAvailability.DISABLED,
        }
    person_spec = manifest.component("person")
    components["person"] = {
        "available": person_spec is not None and person_spec.availability == ComponentAvailability.ENABLED,
        "dimension": None,
    }
    return {
        "label": f"Shadow build {build_row['buildId']}",
        "tableName": build_row["targetTable"],
        "manifested": True,
        "rowCount": build_row["rowCount"],
        "builtAtRange": {"min": build_row["createdAt"], "max": build_row["completedAt"]},
        "components": components,
        "builderContractId": manifest.builder_contract_id,
        "fingerprintShort": build_row["fingerprintShort"],
    }


# ── Title inspector ──────────────────────────────────────────────────


def describe_title_components(
    conn: sqlite3.Connection,
    tconst: str,
    *,
    target: FeatureStoreTarget,
    manifest: FeatureBuildManifest | None,
) -> dict | None:
    """READ ONLY. Per-component diagnostics for one title in one store.
    `manifest=None` means the legacy/unmanifested store: dimensions are
    OBSERVED from the stored BLOB, dtype assumed float32 (the only dtype
    the legacy builder ever wrote), never a fabricated coordinate
    vocabulary. `manifest` present (a shadow build) uses it as the
    authority for availability/dimension/dtype, independent of what
    happens to be stored for this one row."""
    row = conn.execute(
        f"""SELECT genre_vector, keyword_vector, text_embedding, metadata_vector,
                   person_set, mood_vector, quality_vector, watch2vec, nn_embedding
            FROM {target.table_name} WHERE tconst = ?""",
        (tconst,),
    ).fetchone()
    if row is None:
        return None

    components = {}
    for name, (_, col) in _COMPONENT_TABLE.items():
        spec = manifest.component(name) if manifest is not None else None
        if spec is not None and spec.availability != ComponentAvailability.ENABLED:
            components[name] = {
                "manifested": True,
                "available": False,
                "reason": "excluded_from_this_shadow_generation",
                "expectedDimension": spec.expected_dim,
            }
            continue

        blob = row[col]
        dtype = np.dtype(spec.dtype) if spec is not None else np.dtype("float32")
        entry: dict = {
            "manifested": manifest is not None,
            "expectedDimension": spec.expected_dim if spec is not None else None,
            "dtype": str(dtype),
        }
        if blob is None:
            entry.update({"available": False, "stored": False})
        else:
            arr = np.frombuffer(blob, dtype=dtype)
            entry.update({
                "available": True,
                "stored": True,
                "dimension": len(arr),
                "isZero": bool(np.all(arr == 0)),
                "isFinite": bool(np.all(np.isfinite(arr))),
                "l2Norm": round(float(np.linalg.norm(arr)), 4),
            })
        components[name] = entry

    ps_raw = row["person_set"]
    if ps_raw:
        import json
        try:
            persons = json.loads(ps_raw)
        except (TypeError, ValueError):
            persons = []
    else:
        persons = []
    components["person"] = {
        "manifested": manifest is not None,
        "available": bool(persons),
        "stored": ps_raw is not None,
        "count": len(persons),
    }

    return {"tconst": tconst, "components": components}


# ── Feature ranking preview ──────────────────────────────────────────

# R4-2C.2A.1 (controller closure): "Top Reasons" copy must not overclaim
# what these representations actually are. Per docs/CONTROLLER_HANDOFF.md
# §8 P0.D/P0.E: watch2vec is deterministic genre co-occurrence +
# TruncatedSVD — NOT a learned watch-behavior/viewing-pattern embedding;
# nn_embedding is an autoencoder over genre+keyword+metadata — also not
# a behavioral model. Neither is trained on chronological watch history.
# This dict is explicit-by-key (never inferred from array position, rank,
# or the frontend's separate technical display label — see
# tests/test_lab_explanations.py) and is the ONLY place these phrases
# live; the Advanced-details technical names ("Watch2Vec", "NN /
# Autoencoder") are a completely separate, intentionally neutral label
# set in frontend/src/components/LabFeatures.jsx and are unaffected.
_COMPONENT_LABELS = {
    "genre": "Similar genres", "keyword": "Similar keywords",
    "text": "Strong text similarity", "metadata": "Similar metadata",
    "mood": "Similar mood and tone", "quality": "Comparable quality signals",
    "person": "Shared people signal",
    "nn": "Similar autoencoder representation",
    "watch2vec": "Similar genre-co-occurrence representation",
}


def unavailable_scorer_components_for(manifest: FeatureBuildManifest | None) -> set[str]:
    """Scorer-name set of components a manifest marks non-ENABLED for
    the whole build (DISABLED/UNAVAILABLE) — empty for the legacy
    (unmanifested) store, which has no such build-wide gate."""
    if manifest is None:
        return set()
    unavailable = set()
    for component_name, (scorer_name, _) in _COMPONENT_TABLE.items():
        spec = manifest.component(component_name)
        if spec is not None and spec.availability != ComponentAvailability.ENABLED:
            unavailable.add(scorer_name)
    return unavailable


def _top_reasons(breakdown: list[dict], limit: int = 3) -> list[str]:
    positive = [
        e for e in breakdown
        if e.get("available") and e.get("countedInScore") and (e.get("similarity") or 0) > 0.15
    ]
    positive.sort(key=lambda e: e["contribution"], reverse=True)
    return [_COMPONENT_LABELS.get(e["name"], e["name"]) for e in positive[:limit]]


# ── R4-2C.2B.2C.2: real per-component evidence ──────────────────────
#
# Louise's human review found "Similar genres"/"Strong text similarity"
# labels alone are not enough to judge a recommendation — she cannot
# tell WHY two titles matched without seeing the actual shared data.
# Every function below reads real stored fields for the seed/candidate
# pair (never reverse-engineers claims from vector coordinates) and is
# explicit about what it truthfully cannot decompose (mood, quality,
# and the two legacy components are disclosed as vector-level/opaque
# rather than given a fabricated term-level explanation).

_MAX_EVIDENCE_TERMS = 15


def _genre_evidence(conn: sqlite3.Connection, seed_tconst: str, candidate_tconst: str, *, is_legacy: bool) -> dict:
    """Genre evidence, provenance-aware and STORE-SPECIFIC.

    R4-2C.2B.2C.2A's first correction modeled Shadow's genre evidence
    as "IMDb canonical genres" plus a detached "enriched facets minus
    canonical" set — but that isn't how `_build_genre_vectors` actually
    works. TMDB and Wikidata genre_mapping crosswalk entries turn ON
    the SAME canonical coordinates IMDb genres do (e.g. Wikidata's
    "musical film" QID can map to the canonical "Musical" coordinate
    exactly like IMDb's own "Musical" tag would) — so two titles can
    share a canonical coordinate even when they reached it through
    different sources. Subtracting canonical from effective genres
    before comparing (R4-2C.2B.2C.2A's approach) could therefore hide
    a real, scorer-relevant coordinate overlap — R4-2C.2B.2C.2B fixes
    this: `sharedCanonicalGenres` is computed from actual coordinate
    membership (which source doesn't matter for whether the scorer
    sees an overlap), and per-title coordinate lists additionally
    disclose (never require-match-on) provenance for transparency.

    Legacy (Current) `genre_vector` is IMDb canonical ONLY — confirmed
    via the stored build's own log (docs/CONTROLLER_HANDOFF.md §8
    P0.B: `canonical=28, wikidata_qid=0, tfidf=0`) — so Current's
    evidence never computes or shows TMDB/Wikidata provenance at all;
    doing so would misrepresent what that vector actually encodes.

    Shadow additionally exposes the Wikidata-QID layer (exact rows
    from `title_wikidata_genres`) and, for the Wikidata-label TF-IDF
    layer, the raw label text that layer was fit on — disclosed as
    INPUT text, not as reconstructed per-term contribution, since this
    function does not decode the frozen TF-IDF vocabulary/weights.

    `GENRE_ALIAS` (config.py) normalizes raw IMDb spellings (e.g.
    "Sci-Fi" -> "Science Fiction") before comparing — without this,
    every canonical genre with a different display spelling would be
    wrongly treated as a distinct coordinate.
    """
    from config import GENRE_ALIAS

    def imdb_canonical_for(tconst):
        r = conn.execute("SELECT genres FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not r or not r[0]:
            return set()
        return {GENRE_ALIAS.get(g.strip(), g.strip()) for g in r[0].split(",") if g.strip()}

    if is_legacy:
        seed_canonical = sorted(imdb_canonical_for(seed_tconst))
        candidate_canonical = sorted(imdb_canonical_for(candidate_tconst))
        return {
            "representation": "legacy",
            "seedCanonicalGenres": seed_canonical,
            "candidateCanonicalGenres": candidate_canonical,
            "sharedCanonicalGenres": sorted(set(seed_canonical) & set(candidate_canonical)),
        }

    def canonical_coordinates_for(tconst):
        """genre -> set of sources ("IMDb"/"TMDB"/"Wikidata") that turn
        that canonical coordinate on for this title, reconstructed from
        the same tables/crosswalk `_build_genre_vectors` reads."""
        sources: dict[str, set[str]] = {}
        for g in imdb_canonical_for(tconst):
            sources.setdefault(g, set()).add("IMDb")

        e = conn.execute(
            "SELECT tmdb_genres FROM title_enrichment WHERE tconst = ?", (tconst,)
        ).fetchone()
        if e and e[0] and _table_exists(conn, "genre_mapping"):
            try:
                names = json.loads(e[0])
            except (TypeError, ValueError):
                names = []
            if names:
                placeholders = ",".join("?" * len(names))
                for row in conn.execute(
                    f"SELECT canonical_name FROM genre_mapping "
                    f"WHERE source = 'tmdb' AND source_label IN ({placeholders})",
                    names,
                ).fetchall():
                    sources.setdefault(row[0], set()).add("TMDB")

        wd_rows = (
            conn.execute(
                "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?", (tconst,)
            ).fetchall()
            if _table_exists(conn, "title_wikidata_genres")
            else []
        )
        if wd_rows and _table_exists(conn, "genre_mapping"):
            qids = [r[0] for r in wd_rows]
            placeholders = ",".join("?" * len(qids))
            canon_by_qid = {
                r[0]: r[1] for r in conn.execute(
                    f"SELECT source_id, canonical_name FROM genre_mapping "
                    f"WHERE source = 'wikidata' AND source_id IN ({placeholders})",
                    qids,
                ).fetchall()
            }
            for qid in qids:
                canon = canon_by_qid.get(qid)
                if canon:
                    sources.setdefault(canon, set()).add("Wikidata")
        return sources, wd_rows

    def coord_list(sources: dict[str, set[str]]) -> list[dict]:
        return [
            {"genre": genre, "sources": sorted(srcs)}
            for genre, srcs in sorted(sources.items())
        ]

    seed_sources, seed_wd_rows = canonical_coordinates_for(seed_tconst)
    candidate_sources, candidate_wd_rows = canonical_coordinates_for(candidate_tconst)
    shared_canonical = sorted(set(seed_sources) & set(candidate_sources))

    seed_wd = sorted({(r[0], r[1]) for r in seed_wd_rows})
    candidate_wd = sorted({(r[0], r[1]) for r in candidate_wd_rows})
    shared_wd = sorted(set(seed_wd) & set(candidate_wd))

    def wd_list(pairs):
        return [{"qid": qid, "label": label} for qid, label in pairs]

    return {
        "representation": "shadow",
        "seedCanonicalCoordinates": coord_list(seed_sources),
        "candidateCanonicalCoordinates": coord_list(candidate_sources),
        "sharedCanonicalGenres": shared_canonical,
        "seedWikidataGenres": wd_list(seed_wd),
        "candidateWikidataGenres": wd_list(candidate_wd),
        "sharedWikidataGenres": wd_list(shared_wd),
        # Disclosure-only, per §6: the raw label text the Wikidata-label
        # TF-IDF layer was fit on for each title — not a reconstructed
        # per-term contribution (this function doesn't decode the
        # frozen TF-IDF vocabulary/weights).
        "seedWikidataLabelText": " ".join(label for _, label in seed_wd if label) or None,
        "candidateWikidataLabelText": " ".join(label for _, label in candidate_wd if label) or None,
    }


def _keyword_evidence(conn: sqlite3.Connection, seed_tconst: str, candidate_tconst: str) -> dict:
    """TMDB keywords — the exact source `_build_keyword_vectors` fits
    its TF-IDF vocabulary from. Coverage is sparse across the catalog
    (see R4-2C.2B.2C.2 diagnostic: only ~2,382 of 12.3M titles have any
    TMDB enrichment at all) — a `hasEvidence: false` result here is a
    truthful data-availability fact, not a scoring bug."""
    def keywords_for(tconst):
        return sorted({r[0] for r in conn.execute(
            "SELECT keyword FROM title_keywords WHERE tconst = ?", (tconst,)
        ).fetchall()})

    seed_kw = keywords_for(seed_tconst)
    candidate_kw = keywords_for(candidate_tconst)
    shared = sorted(set(seed_kw) & set(candidate_kw))
    return {
        "seedKeywords": seed_kw[:_MAX_EVIDENCE_TERMS],
        "candidateKeywords": candidate_kw[:_MAX_EVIDENCE_TERMS],
        "sharedKeywords": shared,
        "hasEvidence": bool(seed_kw or candidate_kw),
    }


def _text_evidence(conn: sqlite3.Connection, tconst: str) -> dict:
    """The exact input recipe `TEXT_INPUT_RECIPE_VERSION =
    'title+tagline+overview+genres@1'` embeds — shown so a human can
    see what the embedding actually saw, without claiming any
    individual word caused the cosine similarity (embeddings are not
    honestly decomposable to word-level attribution)."""
    row = conn.execute(
        "SELECT overview, tagline FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    genres = sorted(r[0] for r in conn.execute(
        "SELECT genre FROM title_genres WHERE tconst = ?", (tconst,)
    ).fetchall())
    overview = row["overview"] if row else None
    tagline = row["tagline"] if row else None
    return {
        "tagline": tagline or None,
        "overview": overview or None,
        "genres": genres,
        "hasSourceText": bool(overview or tagline),
    }


def _metadata_evidence(conn: sqlite3.Connection, seed_tconst: str, candidate_tconst: str) -> dict:
    """Only the fields the metadata_vector contract actually encodes
    (pipeline/build_features.py's `_build_metadata_vectors`: decade,
    runtime bucket, original_language, origin_country, has_collection,
    composite_rating bucket) — never an opaque cosine number standing
    alone."""
    def fields_for(tconst):
        t = conn.execute(
            "SELECT startYear, runtimeMinutes FROM titles WHERE tconst = ?", (tconst,)
        ).fetchone()
        e = conn.execute(
            "SELECT origin_country, original_language, collection_id, composite_rating "
            "FROM title_enrichment WHERE tconst = ?", (tconst,)
        ).fetchone()
        country = None
        if e and e["origin_country"]:
            try:
                country = json.loads(e["origin_country"])
            except (TypeError, ValueError):
                country = None
        return {
            "year": t["startYear"] if t else None,
            "runtimeMinutes": t["runtimeMinutes"] if t else None,
            "country": country,
            "language": e["original_language"] if e else None,
            "inCollection": bool(e and e["collection_id"]),
            "compositeRating": e["composite_rating"] if e else None,
        }

    return {"seed": fields_for(seed_tconst), "candidate": fields_for(candidate_tconst)}


def _people_evidence(conn: sqlite3.Connection, seed_tconst: str, candidate_tconst: str) -> dict:
    """Effective (canonical-wins) credits — same precedence as the
    title-detail page's cast list."""
    def people_for(tconst):
        rows = conn.execute(
            """SELECT p.nconst, p.category, n.primaryName
               FROM effective_principals p JOIN persons n ON p.nconst = n.nconst
               WHERE p.tconst = ?""",
            (tconst,),
        ).fetchall()
        return {(r["nconst"], r["category"]): r["primaryName"] for r in rows}

    seed_people = people_for(seed_tconst)
    candidate_people = people_for(candidate_tconst)
    shared_keys = set(seed_people) & set(candidate_people)
    shared = sorted(
        ({"name": seed_people[k], "category": k[1]} for k in shared_keys),
        key=lambda d: (d["category"], d["name"]),
    )
    return {"sharedPeople": shared}


def _quality_evidence(conn: sqlite3.Connection, seed_tconst: str, candidate_tconst: str) -> dict:
    """quality_vector (18d) IS decomposable — but R4-2C.2B.2C.2B found
    the FIRST decomposition (R4-2C.2B.2C.2A) conflated two different
    things: values that actually occupy one of the 18 coordinates
    (`_build_quality_vectors`'s exact, source-verified layout:
    0 composite/10, 1 imdb/10, 2 log(imdb_votes), 3 rt/100,
    4 metacritic/100, 5 log(tmdb_votes) — NOT tmdb_vote_average,
    6-10 win flags / 11-15 nomination flags for AWARD_CEREMONY_NAMES's
    5 named ceremonies specifically, 16 has_awards across ALL
    ceremonies, 17 critical_consensus = RT-or-MC PRESENCE, not a
    real score) versus merely useful context that never became a
    coordinate (TMDB's own average rating; total award row counts
    beyond the 5 named ceremonies). Presenting the latter as if it
    were encoded evidence implies a causality the vector doesn't
    have — so this returns two clearly separated blocks per title."""
    from config import AWARD_CEREMONY_NAMES

    def parsed_percent(raw: str) -> float | None:
        # Same scale-normalization as _build_quality_vectors: prefer a
        # literal "%" reading, else rescale an "N/D" reading onto 0-100
        # — never trust a bare number's scale.
        raw = str(raw or "")
        try:
            if "%" in raw:
                return float(raw.replace("%", ""))
            if "/" in raw:
                num, denom = raw.split("/")
                return float(num) / float(denom) * 100.0
            return float(raw)
        except (ValueError, TypeError, ZeroDivisionError):
            return None

    def review_score_for(tconst, source_like: str) -> float | None:
        if not _table_exists(conn, "title_review_scores"):
            return None
        rows = conn.execute(
            "SELECT score FROM title_review_scores WHERE tconst = ? AND LOWER(source_name) LIKE ?",
            (tconst, f"%{source_like}%"),
        ).fetchall()
        for row in rows:
            val = parsed_percent(row["score"])
            if val is not None:
                return val
        return None

    def award_detail_for(tconst) -> dict | None:
        # None = the whole source table is absent (distinct from "table
        # exists, this title just has no rows" -> real False/0 values).
        if not _table_exists(conn, "title_awards"):
            return None
        rows = conn.execute(
            "SELECT result, ceremony_label FROM title_awards WHERE tconst = ?", (tconst,)
        ).fetchall()
        wins = {(r["ceremony_label"] or "") for r in rows if r["result"] in ("won", "win")}
        noms = {(r["ceremony_label"] or "") for r in rows if r["result"] in ("nominated", "nomination")}
        ceremony_flags = {
            ceremony: {
                "win": any(ceremony.lower() in w.lower() for w in wins),
                "nomination": any(ceremony.lower() in n.lower() for n in noms),
            }
            for ceremony in AWARD_CEREMONY_NAMES[:5]
        }
        return {
            "ceremonyFlags": ceremony_flags,
            "hasAwards": bool(wins or noms),
            "totalWinRows": len(wins),
            "totalNominationRows": len(noms),
        }

    def fields_for(tconst):
        r = conn.execute(
            "SELECT averageRating, numVotes FROM ratings WHERE tconst = ?", (tconst,)
        ).fetchone()
        e = conn.execute(
            "SELECT tmdb_vote_average, tmdb_vote_count, composite_rating FROM title_enrichment WHERE tconst = ?",
            (tconst,),
        ).fetchone()
        rt = review_score_for(tconst, "tomato")
        mc = review_score_for(tconst, "metacritic")
        awards = award_detail_for(tconst)
        return {
            "encoded": {
                "imdbRating": r["averageRating"] if r else None,
                "imdbVotes": r["numVotes"] if r else None,
                "compositeRating": e["composite_rating"] if e else None,
                "rottenTomatoes": rt,
                "metacritic": mc,
                "tmdbVoteCount": e["tmdb_vote_count"] if e else None,
                "ceremonyFlags": awards["ceremonyFlags"] if awards else None,
                "hasAwards": awards["hasAwards"] if awards else None,
                "criticalConsensus": rt is not None or mc is not None,
            },
            "context": {
                "tmdbRating": e["tmdb_vote_average"] if e else None,
                "totalAwardWinRows": awards["totalWinRows"] if awards else None,
                "totalAwardNominationRows": awards["totalNominationRows"] if awards else None,
            },
        }

    return {"seed": fields_for(seed_tconst), "candidate": fields_for(candidate_tconst)}


_LEGACY_COMPONENT_NOTES = {
    "watch2vec": "historical genre-co-occurrence representation (TruncatedSVD) — not a viewing-behavior signal",
    "nn": "historical autoencoder representation over genre+keyword+metadata — not a viewing-behavior signal",
}

_MOOD_NOTE = (
    "vector-level only (TF-IDF over mood-keyword-group cross-terms + genre); "
    "not truthfully decomposable to individual shared terms here"
)


def _component_evidence(
    conn: sqlite3.Connection, name: str, seed_tconst: str, candidate_tconst: str, *, is_legacy: bool
) -> dict | None:
    """Dispatch to the right evidence builder for one breakdown entry.
    Returns None for components with no honest evidence decomposition
    beyond a disclosure note (mood, legacy components) — the note
    itself lives in `_LEGACY_COMPONENT_NOTES`/`_MOOD_NOTE` and is
    attached directly by the caller.

    `is_legacy` is required for genre because Current's 28-dim
    genre_vector encodes ONLY IMDb canonical genres, while Shadow's
    genre representation also includes Wikidata/TMDB-derived enriched
    facets — the evidence must never present an enriched facet as
    having explained a Current score."""
    if name == "genre":
        return _genre_evidence(conn, seed_tconst, candidate_tconst, is_legacy=is_legacy)
    if name == "keyword":
        return _keyword_evidence(conn, seed_tconst, candidate_tconst)
    if name == "metadata":
        return _metadata_evidence(conn, seed_tconst, candidate_tconst)
    if name == "person":
        return _people_evidence(conn, seed_tconst, candidate_tconst)
    if name == "quality":
        return _quality_evidence(conn, seed_tconst, candidate_tconst)
    return None


# ── R4-2C.2B.2B: deterministic, paired candidate universe ──────────────
#
# recommender._find_unwatched_candidates() deliberately uses
# random.sample() for day-to-day recommendation variety in the normal
# app — that is correct there and must stay unchanged. But the Lab's
# Current-vs-Shadow diagnostic calls the ranking function twice (once
# per store), and each call independently drawing its own random
# candidate subset meant a "dropped"/"new" label could reflect candidate
# churn rather than an actual representation difference — confirmed via
# three repeated identical Lab API calls returning three different
# candidate sets. The Lab needs ONE fixed candidate universe scored by
# both sides, not independent draws. This helper is Lab-only, isolated
# from recommender.py's stochastic function entirely (no shared code
# path, so normal Home/Discover recommendation variety is provably
# unaffected — see tests/test_feature_lab.py).

LAB_CANDIDATE_STRATEGY_VERSION = "lab-ranking-candidates@1"


def find_deterministic_candidates(
    conn: sqlite3.Connection,
    query_tconst: str,
    limit: int = 2000,
) -> list[str]:
    """READ ONLY. Lab-only candidate universe: same genre-overlap +
    rating-filter criteria as recommender._find_unwatched_candidates,
    but with two deliberate differences that make it suitable for a
    paired A/B diagnostic instead of normal-app variety:

    1. No feature_table JOIN — candidate identification depends only on
       `titles`/`title_genres`/`ratings`, never on which store (legacy
       vs. a specific shadow build) happens to have a feature row for a
       given tconst. This is what lets CURRENT and SHADOW start from
       the identical requested universe even though the two stores can
       have a handful of structurally different rows (see R4-1's
       4-title legacy/shadow discrepancy). Per-store feature
       availability is still applied afterward, in
       rank_title_similarity's existing `valid = [...]` filter — a
       candidate simply won't appear on a side that has no feature row
       for it, exactly as before.
    2. Fully deterministic `ORDER BY numVotes DESC, tconst ASC LIMIT`
       — no oversampling, no random.sample. The Lab wants repeatability,
       not variety, so there is no need for a random seed at all.
    """
    query_genres = [
        r[0] for r in conn.execute(
            "SELECT genre FROM title_genres WHERE tconst = ?", (query_tconst,)
        ).fetchall()
    ]
    if not query_genres:
        return []

    genre_clauses = " OR ".join(
        ["EXISTS (SELECT 1 FROM title_genres tg WHERE tg.tconst = t.tconst AND tg.genre = ?)"
         for _ in query_genres]
    )
    rows = conn.execute(f"""
        SELECT t.tconst
        FROM titles t
        JOIN ratings r ON r.tconst = t.tconst
        WHERE t.isWatched = 0
          AND t.tconst != ?
          AND t.titleType IN ('movie', 'tvMovie', 'tvMiniSeries', 'tvSeries')
          AND ({genre_clauses})
          AND r.averageRating >= 5.0
          AND r.numVotes >= 500
        ORDER BY r.numVotes DESC, t.tconst ASC
        LIMIT ?
    """, [query_tconst] + query_genres + [limit]).fetchall()
    return [r[0] for r in rows]


def candidate_universe_identity(candidate_tconsts: list[str]) -> str:
    """SHA-256 over the ordered candidate list — proves two independently
    computed calls (or CURRENT vs. SHADOW, when given the same requested
    list) used the identical requested universe."""
    return hashlib.sha256("\n".join(candidate_tconsts).encode("utf-8")).hexdigest()


def compute_paired_candidates(
    conn: sqlite3.Connection,
    base_candidates: list[str],
    *,
    current_target: FeatureStoreTarget,
    shadow_target: FeatureStoreTarget,
) -> list[str]:
    """READ ONLY. R4-2C.2B.2B.1 controller correction: intersects
    `base_candidates` down to exactly the tconsts that have an existing
    feature row in BOTH stores, preserving the deterministic base
    ordering.

    Passing the same REQUESTED candidate list to both sides (R4-2C.2B.2B)
    was not, by itself, sufficient — `rank_title_similarity()` then
    independently filters that list down to whichever candidates its own
    store happens to have a row for, so CURRENT and SHADOW could still
    end up scoring two different ACTUAL candidate sets whenever the two
    stores have different row coverage (exactly the four-title legacy/
    shadow discrepancy this project has already found once, at R4-1).
    Pre-intersecting here guarantees `scoredCount == pairedCount` on
    both sides by construction — the actually-scored universe, not just
    the requested one, is now identical."""
    from recommender import _load_features_for

    if not base_candidates:
        return []
    current_available = set(_load_features_for(conn, base_candidates, feature_table=current_target.table_name).keys())
    shadow_available = set(_load_features_for(conn, base_candidates, feature_table=shadow_target.table_name).keys())
    return [t for t in base_candidates if t in current_available and t in shadow_available]


def rank_title_similarity(
    conn: sqlite3.Connection,
    tconst: str,
    *,
    target: FeatureStoreTarget,
    manifest: FeatureBuildManifest | None,
    n: int = 10,
    preset: str = "default",
    candidate_limit: int = 2000,
    candidate_tconsts: list[str] | None = None,
    base_candidate_tconsts: list[str] | None = None,
) -> dict:
    """READ ONLY. Title Similarity preview: reuses recommender.py's
    existing feature-loading (parameterized by table name) and
    scorers.registry — the SAME machinery `/api/title/{tconst}/similar`
    uses, just pointed at an explicit store and with build-wide
    unavailable components (watch2vec/nn_embedding for a CORE shadow
    build) excluded from the weight renormalization rather than scored
    as zero. This is a similarity A/B diagnostic, not the full Home
    recommendation feed (no MMR diversity re-rank, no popularity
    de-bias, no themed sections).

    `candidate_tconsts`: the exact candidate list to score. The Lab
    endpoint's normal path passes either the deterministic base universe
    (no shadow selected) or, for a real Current-vs-Shadow comparison,
    the output of `compute_paired_candidates()` — pre-intersected so
    every one of these tconsts is guaranteed to have a feature row in
    THIS store, meaning `scoredCount == len(candidate_tconsts)` always
    holds for a paired call (R4-2C.2B.2B.1 controller correction — the
    previous version passed the same REQUESTED list to both sides but
    let each side independently filter it, so scoredCount could still
    diverge). When `candidate_tconsts` is omitted entirely (only
    reachable if some future caller invokes this directly without going
    through the Lab endpoint), falls back to
    `recommender._find_unwatched_candidates()`'s existing randomized
    selection for backward compatibility.

    `base_candidate_tconsts`: the pre-intersection universe, for
    diagnostic metadata only (`candidateUniverse.baseCount`/
    `baseIdentity`) — lets the response prove how much candidate
    coverage differed between stores without that difference ever
    leaking into the ranked results themselves. Defaults to
    `candidate_tconsts` when not supplied (single-store / no-pairing
    calls, where there is no separate "base" concept)."""
    from presets import get_preset
    from recommender import _find_unwatched_candidates, _load_features_for, _load_title_info
    from scorers import registry

    weights = get_preset(preset)
    unavailable = unavailable_scorer_components_for(manifest)

    query_features = _load_features_for(conn, [tconst], feature_table=target.table_name)
    if tconst not in query_features:
        return {"available": False, "reason": "no_features_for_this_title_in_this_store", "results": []}
    query_feat = query_features[tconst]

    strategy_version = LAB_CANDIDATE_STRATEGY_VERSION
    if candidate_tconsts is None:
        strategy_version = "legacy-stochastic@1"
        candidate_tconsts = _find_unwatched_candidates(
            conn, tconst, limit=candidate_limit, feature_table=target.table_name,
        )
        base_candidate_tconsts = candidate_tconsts
    if base_candidate_tconsts is None:
        base_candidate_tconsts = candidate_tconsts

    base_identity = candidate_universe_identity(base_candidate_tconsts)
    paired_identity = candidate_universe_identity(candidate_tconsts)
    if not candidate_tconsts:
        return {
            "available": True,
            "results": [],
            "candidateUniverse": {
                "strategyVersion": strategy_version,
                "baseCount": len(base_candidate_tconsts),
                "baseIdentity": base_identity,
                "pairedCount": 0,
                "pairedIdentity": paired_identity,
                "scoredCount": 0,
            },
        }

    candidate_features = _load_features_for(conn, candidate_tconsts, feature_table=target.table_name)
    valid = [t for t in candidate_tconsts if t in candidate_features]
    candidate_universe_meta = {
        "strategyVersion": strategy_version,
        "baseCount": len(base_candidate_tconsts),
        "baseIdentity": base_identity,
        "pairedCount": len(candidate_tconsts),
        "pairedIdentity": paired_identity,
        "scoredCount": len(valid),
    }
    if not valid:
        return {"available": True, "results": [], "candidateUniverse": candidate_universe_meta}
    cand_list = [candidate_features[t] for t in valid]
    for i, t in enumerate(valid):
        cand_list[i]["tconst"] = t

    scored = registry.batch_compute(query_feat, cand_list, weights, unavailable_components=unavailable)
    scored = [(t, s) for t, s in scored if s > 0.01]
    scored.sort(key=lambda x: x[1], reverse=True)
    top = scored[:n]

    title_info = _load_title_info(conn, [t for t, _ in top])
    # R4-2C.2B.2C.2: Lab-only supplement — origin_country isn't part of
    # the shared recommender._load_title_info() payload every normal-app
    # call site relies on; fetched separately here rather than widening
    # that shared function's contract for a Lab-only need.
    country_rows = conn.execute(
        f"SELECT tconst, origin_country FROM title_enrichment WHERE tconst IN "
        f"({','.join('?' * len(top))})",
        [t for t, _ in top],
    ).fetchall() if top else []
    country_by_tconst = {}
    for r in country_rows:
        try:
            country_by_tconst[r["tconst"]] = json.loads(r["origin_country"]) if r["origin_country"] else None
        except (TypeError, ValueError):
            country_by_tconst[r["tconst"]] = None

    results = []
    for rank, (t, score) in enumerate(top, start=1):
        breakdown = registry.compute_breakdown(
            query_feat, candidate_features[t], weights, unavailable_components=unavailable,
        )
        for entry in breakdown:
            evidence = _component_evidence(conn, entry["name"], tconst, t, is_legacy=target.is_active)
            if evidence is not None:
                entry["evidence"] = evidence
            elif entry["name"] == "mood":
                entry["evidenceNote"] = _MOOD_NOTE
            elif entry["name"] in _LEGACY_COMPONENT_NOTES:
                entry["evidenceNote"] = _LEGACY_COMPONENT_NOTES[entry["name"]]
        candidate_title = dict(title_info.get(t) or {})
        candidate_title["originCountry"] = country_by_tconst.get(t)
        results.append({
            "rank": rank,
            "tconst": t,
            "score": round(score, 4),
            "title": candidate_title,
            "breakdown": breakdown,
            "topReasons": _top_reasons(breakdown),
            "textEvidence": _text_evidence(conn, t),
        })
    return {"available": True, "results": results, "candidateUniverse": candidate_universe_meta}


def compare_rankings(current_results: list[dict], shadow_results: list[dict]) -> dict:
    """Computes rank deltas / new / dropped classification between two
    ranked result lists (by tconst). Rank/order is the primary
    comparison — deliberately never emits a pseudo-calibrated percentage."""
    current_rank = {r["tconst"]: r["rank"] for r in current_results}
    shadow_rank = {r["tconst"]: r["rank"] for r in shadow_results}
    all_tconsts = set(current_rank) | set(shadow_rank)

    comparisons = []
    for t in all_tconsts:
        c_rank = current_rank.get(t)
        s_rank = shadow_rank.get(t)
        if c_rank is not None and s_rank is not None:
            status, delta = "unchanged" if c_rank == s_rank else "moved", c_rank - s_rank
        elif s_rank is not None:
            status, delta = "new_in_shadow_top_n", None
        else:
            status, delta = "dropped_from_shadow_top_n", None
        comparisons.append({
            "tconst": t, "currentRank": c_rank, "shadowRank": s_rank,
            "status": status, "delta": delta,
        })
    comparisons.sort(key=lambda c: (c["shadowRank"] is None, c["shadowRank"], c["currentRank"] or 999999))
    return {"comparisons": comparisons}

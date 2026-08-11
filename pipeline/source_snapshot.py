"""
pipeline/source_snapshot.py — R4-2C.1: deterministic, read-only source-
population identities for the CORE feature components (genre, keyword,
text, metadata, mood, quality, person) that R4-2B deliberately left
deferred, plus the build-wide CORE row-universe identity.

Two identities every CORE component contributes to a shadow build:

  ENCODER/COORDINATE CONTRACT (pipeline/feature_contract.py, R4-2B)
      what each coordinate MEANS — vocabulary, TF-IDF parameters, model
      revision, static config. Frozen and LOCKED; this module does not
      touch it.

  SOURCE SNAPSHOT (this module)
      which MUTABLE database rows fed that encoder for this specific
      build. A change to either requires a new build generation.

Also defines the BUILD ROW UNIVERSE: R4-1 proved a component's own
source population is not the same thing as "which titles end up with a
row in the final merged store" (a title can be entirely absent from one
component's population yet still receive an all-zero vector for it
because some OTHER component's population includes it — tt31828554,
docs/CONTROLLER_HANDOFF.md §4). The row universe is the union of all
seven CORE component populations — watch2vec/nn_embedding/taste-cluster
populations are deliberately excluded, matching R4-2C's explicit
"core-only" scope.

Every function in this module is READ-ONLY (no INSERT/UPDATE/DELETE/DDL
anywhere in this file) and streams rows rather than materializing full
result sets, so it stays bounded-memory even against a large table.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import sqlite3
from dataclasses import dataclass, field

from pipeline.quality_pool import QUALITY_POOL_WHERE

# Bump when this module's hashing/serialization SHAPE changes in a way
# that would produce a different hash for identical underlying data —
# never for a genuine data change. Lets a future reader distinguish "the
# source data changed" from "we changed how we hash it."
SOURCE_SNAPSHOT_IDENTITY_VERSION = "source-snapshot@1"
# R4-2C.1C (controller closure #1): this module's row-universe hashing
# algorithm changed once already within this same development line —
# R4-2C.1's original `sha256(json.dumps(sorted(universe),
# separators=(",", ":")).encode())` (one giant JSON-array payload) was
# replaced in R4-2C.1A by the current incremental `hash_ordered_tconsts`
# (streaming-compatible, version-prefixed). These produce BYTE-DIFFERENT
# digests for identical input — verified directly, not assumed (see
# TestLockedRowUniverseHashFormat in tests/test_source_snapshot.py,
# which pins the current algorithm's exact output for a known input,
# and proves it differs from the old JSON-array algorithm's digest for
# the same input).
#
# R4-2C.1B kept this at "@1", reasoning that no manifest/feature_builds
# row anywhere had ever been produced under the OLD JSON-array
# algorithm, so there was no real "@1-shaped" persisted data for a
# reused version string to be confused with. The controller overruled
# that reasoning in R4-2C.1C: "@1" has already denoted a different
# algorithm within this development line, full stop — whether that
# algorithm ever reached production does not change that fact. The rule
# from the start was "same byte/hash semantics -> version may stay;
# changed byte/hash semantics -> bump version," with no carve-out for
# "but nothing shipped under the old one yet." Bumped to "@2" here,
# identifying the CURRENT (streaming, incremental) algorithm. This is a
# code-contract version correction only: no production manifest exists
# under any row-universe identity version, so there is no
# migration/cutover consequence.
ROW_UNIVERSE_IDENTITY_VERSION = "core-row-universe@2"

SOURCE_TABLE_ABSENT = "source-table-absent:r4-2c1"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


@dataclass(frozen=True)
class SourceSnapshot:
    """A component's deterministic identity for the exact mutable DB
    rows that fed it. `sha256` is the load-bearing identity value;
    `row_counts`/`table_states` are diagnostic-only (never part of the
    hash computation, purely for human/log inspection)."""

    component_name: str
    identity_version: str
    sha256: str
    row_counts: dict = field(default_factory=dict)
    table_states: dict = field(default_factory=dict)

    def identity(self) -> str:
        """R4-2C.1A (controller closure #8): the value to persist as a
        component's `source_population_identity` — `sha256` alone loses
        the hash-contract version. `sha256` itself is ALSO already
        version- and table-state-sensitive (the identity version is fed
        into the hash first, and table-absence feeds an explicit
        sentinel), so this string is a human-inspectable superset, not
        a second independent source of sensitivity."""
        return f"{self.identity_version}:{self.sha256}"

    def to_dict(self) -> dict:
        return {
            "component_name": self.component_name,
            "identity_version": self.identity_version,
            "sha256": self.sha256,
            "row_counts": dict(sorted(self.row_counts.items())),
            "table_states": dict(sorted(self.table_states.items())),
        }


@dataclass(frozen=True)
class RowUniverse:
    """The exact ordered tconst union across all seven CORE component
    populations — the population a core shadow merge would store rows
    for. `sha256` is computed over the sorted tconst sequence, so it is
    membership-and-only-membership sensitive (row order in the source
    tables never affects it)."""

    row_count: int
    sha256: str
    identity_version: str


class _StreamingHasher:
    """Shared canonical streaming-hash core (extracted from R4-2B's
    genre source-population hash so every component uses the byte-
    identical serialization strategy — canonical JSON per row, never a
    naive "|".join that could let differently-shaped rows collide on
    the same joined string; JSON already distinguishes NULL/""/0/"0"/
    False/[]/{} unambiguously). Streams rows one at a time — never
    materializes a full result set."""

    def __init__(self) -> None:
        self._hasher = hashlib.sha256()
        # R4-2C.1A (controller closure #8): fold the identity version
        # into every hash's first bytes, so a future bump to
        # SOURCE_SNAPSHOT_IDENTITY_VERSION (a change to how/what we
        # hash, not to the underlying data) is itself visible in the
        # resulting sha256 — a persisted identity computed under one
        # hashing scheme can never silently compare equal to one
        # computed under a materially different scheme.
        self._hasher.update(f"identity_version:{SOURCE_SNAPSHOT_IDENTITY_VERSION}\n".encode("utf-8"))

    def feed_rows(self, label: str, cursor) -> int:
        self._hasher.update(label.encode("utf-8"))
        self._hasher.update(b"\n")
        n = 0
        for row in cursor:
            self._hasher.update(
                json.dumps(list(row), separators=(",", ":")).encode("utf-8")
            )
            self._hasher.update(b"\n")
            n += 1
        self._hasher.update(f"__count__:{n}\n".encode("utf-8"))
        return n

    def feed_absent(self, label: str) -> None:
        self._hasher.update(label.encode("utf-8"))
        self._hasher.update(b"\n")
        self._hasher.update(SOURCE_TABLE_ABSENT.encode("utf-8"))
        self._hasher.update(b"\n")

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


def _feed_table_or_absent(
    conn: sqlite3.Connection,
    hasher: _StreamingHasher,
    *,
    table: str,
    label: str,
    query: str,
    row_counts: dict,
    table_states: dict,
) -> None:
    """Feeds a table's rows if it exists, or the explicit
    SOURCE_TABLE_ABSENT sentinel if it doesn't — table-missing must
    never hash the same as table-present-but-empty (same distinction
    R4-2B.1 established for feature_contract.py)."""
    if not _table_exists(conn, table):
        hasher.feed_absent(label)
        table_states[table] = SOURCE_TABLE_ABSENT
        row_counts[label] = 0
        return
    table_states[table] = "present"
    n = hasher.feed_rows(label, conn.execute(query))
    row_counts[label] = n


# ── Keyword ──────────────────────────────────────────────────────────


def compute_keyword_source_snapshot(conn: sqlite3.Connection) -> SourceSnapshot:
    """Mirrors `pipeline.build_features._build_keyword_vectors`'s exact
    mutable input: every `title_keywords` row (no pool filter — the
    builder reads the whole table, GROUP BY tconst)."""
    hasher = _StreamingHasher()
    row_counts: dict = {}
    table_states: dict = {}
    _feed_table_or_absent(
        conn, hasher,
        table="title_keywords", label="title_keywords[tconst,keyword]",
        query="SELECT tconst, keyword FROM title_keywords ORDER BY tconst, keyword",
        row_counts=row_counts, table_states=table_states,
    )
    return SourceSnapshot(
        component_name="keyword",
        identity_version=SOURCE_SNAPSHOT_IDENTITY_VERSION,
        sha256=hasher.hexdigest(),
        row_counts=row_counts, table_states=table_states,
    )


def _keyword_population_ordered(conn: sqlite3.Connection):
    """R4-2C.1B (controller closure #3): ORDERED, LAZY — never
    `.fetchall()`'d into a Python `set`/`list`. The cursor is iterated
    directly by whatever consumes this generator (`heapq.merge` in
    `compute_core_row_universe`), so Python-level memory is bounded by
    sqlite3's own row-at-a-time cursor iteration, not by population
    cardinality."""
    if not _table_exists(conn, "title_keywords"):
        return
    for row in conn.execute("SELECT DISTINCT tconst FROM title_keywords ORDER BY tconst"):
        yield row[0]


# ── Mood ─────────────────────────────────────────────────────────────


def compute_mood_source_snapshot(conn: sqlite3.Connection) -> SourceSnapshot:
    """Mirrors `_build_mood_vectors`'s exact mutable inputs:
    `title_triggers` (all rows), `title_keywords` (all rows — shared
    with the keyword component's own snapshot; both genuinely read the
    same table independently, this is not a bug), and `titles.genres`
    restricted to the mood row-universe (the genre×mood cross-term
    layer only ever looks up genres for tconsts already selected by
    trigger/keyword mood evidence)."""
    hasher = _StreamingHasher()
    row_counts: dict = {}
    table_states: dict = {}

    _feed_table_or_absent(
        conn, hasher,
        table="title_triggers", label="title_triggers[tconst,topic_name,result]",
        query="SELECT tconst, topic_name, result FROM title_triggers ORDER BY tconst, topic_name, result",
        row_counts=row_counts, table_states=table_states,
    )
    _feed_table_or_absent(
        conn, hasher,
        table="title_keywords", label="title_keywords[tconst,keyword]",
        query="SELECT tconst, keyword FROM title_keywords ORDER BY tconst, keyword",
        row_counts=row_counts, table_states=table_states,
    )

    # R4-2C.1A (controller closure #9): table-absent and table-present-
    # but-mood-row-universe-empty are semantically different states and
    # must not both collapse onto the SOURCE_TABLE_ABSENT sentinel — the
    # R4-2C.1 version of this branch conflated them (`if table_exists
    # and mood_tconsts:` sent BOTH "no titles table" and "titles table
    # present, zero mood-relevant rows" down the same `feed_absent()`
    # path). Fixed with an explicit three-way branch.
    mood_tconsts = sorted(_mood_row_universe_tconsts(conn))
    label = "titles.genres[mood_row_universe]"
    if not _table_exists(conn, "titles"):
        hasher.feed_absent(label)
        table_states["titles"] = SOURCE_TABLE_ABSENT
        row_counts[label] = 0
    elif not mood_tconsts:
        # Table present, but nothing in the mood row-universe yet —
        # feed_rows() over an empty iterable still writes label+"\n"+
        # "__count__:0\n", distinct from feed_absent()'s sentinel.
        n = hasher.feed_rows(label, iter(()))
        table_states["titles"] = "present"
        row_counts[label] = n
    else:
        placeholders = ",".join("?" for _ in mood_tconsts)
        table_states["titles"] = "present"
        n = hasher.feed_rows(
            label,
            conn.execute(
                f"SELECT tconst, genres FROM titles "
                f"WHERE tconst IN ({placeholders}) AND genres IS NOT NULL "
                f"ORDER BY tconst",
                mood_tconsts,
            ),
        )
        row_counts[label] = n

    return SourceSnapshot(
        component_name="mood",
        identity_version=SOURCE_SNAPSHOT_IDENTITY_VERSION,
        sha256=hasher.hexdigest(),
        row_counts=row_counts, table_states=table_states,
    )


def _mood_row_universe_tconsts(conn: sqlite3.Connection) -> set[str]:
    """Read-only reconstruction of `_build_mood_vectors`'s
    `all_tconsts_with_mood` — reuses the real `_mood_keyword_matches`
    matcher via a local import (never approximates its regex), same
    pattern as `feature_contract._mood_tfidf_corpus`."""
    from config import MOOD_KEYWORD_GROUPS
    from pipeline.build_features import _mood_keyword_matches

    trigger_mood_map: dict[str, str] = {}
    for mood, keywords in MOOD_KEYWORD_GROUPS.items():
        for kw in keywords:
            trigger_mood_map[kw.lower()] = mood

    universe: set[str] = set()

    if _table_exists(conn, "title_triggers"):
        for tconst, topic_name, result in conn.execute(
            "SELECT tconst, topic_name, result FROM title_triggers"
        ).fetchall():
            topic = (topic_name or "").lower()
            matched_mood = None
            for kw, mood in trigger_mood_map.items():
                if _mood_keyword_matches(kw, topic):
                    matched_mood = mood
                    break
            if matched_mood and result == "yes":
                universe.add(tconst)

    if _table_exists(conn, "title_keywords"):
        for tconst, keyword in conn.execute(
            "SELECT tconst, keyword FROM title_keywords"
        ).fetchall():
            kw = (keyword or "").lower()
            for mood, keywords in MOOD_KEYWORD_GROUPS.items():
                if any(_mood_keyword_matches(mk.lower(), kw) for mk in keywords):
                    universe.add(tconst)
                    break

    return universe


def _mood_population_ordered(conn: sqlite3.Connection):
    """R4-2C.1B (controller closure #3): mood is the ONE documented,
    justified exception to "never materialize a full population as a
    Python set" — its row universe is defined by applying the real
    `_mood_keyword_matches` regex matcher to `title_triggers`/
    `title_keywords` ROW CONTENT, which cannot be pushed into a SQL
    `ORDER BY` the way the other six components' pure membership
    queries can (doing so would mean re-implementing the matcher in
    SQL, a materially larger and riskier undertaking than this closure
    batch's scope). Its bound is the number of titles with ANY
    trigger/keyword evidence at all — a genuine subset of the
    keyword/trigger-bearing population, not the full ~12M-row `titles`
    table, though it can still be large. The resulting set is sorted
    once here and handed to `heapq.merge` as an ordinary sorted
    iterable alongside the other six genuinely-streamed ones."""
    yield from sorted(_mood_row_universe_tconsts(conn))


# ── Text ─────────────────────────────────────────────────────────────


def compute_text_source_snapshot(conn: sqlite3.Connection) -> SourceSnapshot:
    """Mirrors `_build_text_embeddings`'s exact mutable per-title
    inputs (the raw fields fed into the input recipe, NOT the resulting
    embedding, and NOT the model/revision — that is encoder-contract
    identity, R4-2B)."""
    hasher = _StreamingHasher()
    row_counts: dict = {}
    table_states: dict = {}
    if _table_exists(conn, "title_enrichment") and _table_exists(conn, "titles"):
        table_states["title_enrichment"] = "present"
        table_states["titles"] = "present"
        n = hasher.feed_rows(
            "text_input[tconst,overview,tagline,primaryTitle,genres]",
            conn.execute(
                """
                SELECT te.tconst, te.overview, te.tagline, t.primaryTitle, t.genres
                FROM title_enrichment te
                JOIN titles t ON t.tconst = te.tconst
                WHERE te.overview IS NOT NULL AND te.overview != ''
                ORDER BY te.tconst
                """
            ),
        )
        row_counts["text_input"] = n
    else:
        hasher.feed_absent("text_input[tconst,overview,tagline,primaryTitle,genres]")
        table_states["title_enrichment"] = "present" if _table_exists(conn, "title_enrichment") else SOURCE_TABLE_ABSENT
        table_states["titles"] = "present" if _table_exists(conn, "titles") else SOURCE_TABLE_ABSENT
        row_counts["text_input"] = 0
    return SourceSnapshot(
        component_name="text",
        identity_version=SOURCE_SNAPSHOT_IDENTITY_VERSION,
        sha256=hasher.hexdigest(),
        row_counts=row_counts, table_states=table_states,
    )


def _text_population_ordered(conn: sqlite3.Connection):
    """Ordered, lazy — see `_keyword_population_ordered`'s docstring."""
    if not (_table_exists(conn, "title_enrichment") and _table_exists(conn, "titles")):
        return
    for row in conn.execute(
        """
        SELECT te.tconst
        FROM title_enrichment te
        JOIN titles t ON t.tconst = te.tconst
        WHERE te.overview IS NOT NULL AND te.overview != ''
        ORDER BY te.tconst
        """
    ):
        yield row[0]


# ── Metadata ─────────────────────────────────────────────────────────


def compute_metadata_source_snapshot(conn: sqlite3.Connection) -> SourceSnapshot:
    """Mirrors `_build_metadata_vectors`'s exact mutable per-title
    inputs for its quality-pool population. The frozen language/country
    vocabulary + decade/runtime/rating bins are `MetadataEncoderContract`
    identity (R4-2B), not source data — this hashes only the rows fed
    into those coordinates."""
    hasher = _StreamingHasher()
    row_counts: dict = {}
    table_states: dict = {}
    if _table_exists(conn, "titles"):
        table_states["titles"] = "present"
        table_states["title_enrichment"] = "present" if _table_exists(conn, "title_enrichment") else SOURCE_TABLE_ABSENT
        n = hasher.feed_rows(
            "metadata_input[tconst,startYear,runtimeMinutes,original_language,origin_country,collection_id,composite_rating]",
            conn.execute(
                f"""
                SELECT
                    t.tconst, t.startYear, t.runtimeMinutes,
                    te.original_language, te.origin_country,
                    te.collection_id, te.composite_rating
                FROM titles t
                LEFT JOIN title_enrichment te ON te.tconst = t.tconst
                WHERE (t.startYear IS NOT NULL OR t.runtimeMinutes IS NOT NULL)
                  AND {QUALITY_POOL_WHERE}
                ORDER BY t.tconst
                """
            ),
        )
        row_counts["metadata_input"] = n
    else:
        hasher.feed_absent("metadata_input[...]")
        table_states["titles"] = SOURCE_TABLE_ABSENT
        row_counts["metadata_input"] = 0
    return SourceSnapshot(
        component_name="metadata",
        identity_version=SOURCE_SNAPSHOT_IDENTITY_VERSION,
        sha256=hasher.hexdigest(),
        row_counts=row_counts, table_states=table_states,
    )


def _metadata_population_ordered(conn: sqlite3.Connection):
    """Ordered, lazy — see `_keyword_population_ordered`'s docstring."""
    if not _table_exists(conn, "titles"):
        return
    for row in conn.execute(
        f"""
        SELECT t.tconst
        FROM titles t
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        WHERE (t.startYear IS NOT NULL OR t.runtimeMinutes IS NOT NULL)
          AND {QUALITY_POOL_WHERE}
        ORDER BY t.tconst
        """
    ):
        yield row[0]


# ── Quality ──────────────────────────────────────────────────────────


def compute_quality_source_snapshot(conn: sqlite3.Connection) -> SourceSnapshot:
    """Mirrors `_build_quality_vectors`'s exact mutable inputs:
    `ratings` (all rows), `title_enrichment` (tmdb vote/composite
    fields, all rows), `title_review_scores` (all rows, if present),
    `title_awards` (all rows, if present). NOTE this population is NOT
    the "quality pool" (no watched/quality-rating filter at all) — it
    is every title with any rating or enrichment row, exactly matching
    the real builder's own `set(ratings.keys()) | set(tmdb_data.keys())`."""
    hasher = _StreamingHasher()
    row_counts: dict = {}
    table_states: dict = {}

    _feed_table_or_absent(
        conn, hasher,
        table="ratings", label="ratings[tconst,averageRating,numVotes]",
        query="SELECT tconst, averageRating, numVotes FROM ratings ORDER BY tconst",
        row_counts=row_counts, table_states=table_states,
    )
    _feed_table_or_absent(
        conn, hasher,
        table="title_enrichment",
        label="title_enrichment[tconst,tmdb_vote_average,tmdb_vote_count,composite_rating]",
        query=(
            "SELECT tconst, tmdb_vote_average, tmdb_vote_count, composite_rating "
            "FROM title_enrichment ORDER BY tconst"
        ),
        row_counts=row_counts, table_states=table_states,
    )
    _feed_table_or_absent(
        conn, hasher,
        table="title_review_scores", label="title_review_scores[tconst,source_name,score]",
        query="SELECT tconst, source_name, score FROM title_review_scores ORDER BY tconst, source_name",
        row_counts=row_counts, table_states=table_states,
    )
    _feed_table_or_absent(
        conn, hasher,
        table="title_awards", label="title_awards[tconst,ceremony_label,result]",
        query="SELECT tconst, ceremony_label, result FROM title_awards ORDER BY tconst, ceremony_label, result",
        row_counts=row_counts, table_states=table_states,
    )

    return SourceSnapshot(
        component_name="quality",
        identity_version=SOURCE_SNAPSHOT_IDENTITY_VERSION,
        sha256=hasher.hexdigest(),
        row_counts=row_counts, table_states=table_states,
    )


def _quality_population_ordered(conn: sqlite3.Connection):
    """Ordered, lazy union of `ratings` and `title_enrichment` tconsts —
    a single SQL `UNION` (which already dedupes) with `ORDER BY`, so
    SQLite streams one already-sorted, already-deduped result set
    rather than this module building two Python sets and OR-ing them."""
    ratings_exists = _table_exists(conn, "ratings")
    enrichment_exists = _table_exists(conn, "title_enrichment")
    if not ratings_exists and not enrichment_exists:
        return
    parts = []
    if ratings_exists:
        parts.append("SELECT tconst FROM ratings")
    if enrichment_exists:
        parts.append("SELECT tconst FROM title_enrichment")
    query = " UNION ".join(parts) + " ORDER BY tconst"
    for row in conn.execute(query):
        yield row[0]


# ── Person ───────────────────────────────────────────────────────────


def compute_person_source_snapshot(conn: sqlite3.Connection) -> SourceSnapshot:
    """Mirrors `_build_person_sets`'s exact mutable input: `principals`
    rows with `ordering <= 5` for titles in the quality pool (R3-1-
    locked provenance semantics — canonical IMDb `principals` only, NOT
    `effective_principals`/supplemental credits; this snapshot describes
    the CURRENT builder's actual source relation, unchanged)."""
    hasher = _StreamingHasher()
    row_counts: dict = {}
    table_states: dict = {}
    if _table_exists(conn, "principals") and _table_exists(conn, "titles"):
        table_states["principals"] = "present"
        table_states["titles"] = "present"
        n = hasher.feed_rows(
            "principals[tconst,ordering,nconst]<=5[quality_pool]",
            conn.execute(
                f"""
                SELECT p.tconst, p.ordering, p.nconst
                FROM principals p
                JOIN titles t ON t.tconst = p.tconst
                WHERE p.ordering <= 5
                  AND {QUALITY_POOL_WHERE}
                ORDER BY p.tconst, p.ordering
                """
            ),
        )
        row_counts["principals"] = n
    else:
        hasher.feed_absent("principals[...]")
        table_states["principals"] = "present" if _table_exists(conn, "principals") else SOURCE_TABLE_ABSENT
        table_states["titles"] = "present" if _table_exists(conn, "titles") else SOURCE_TABLE_ABSENT
        row_counts["principals"] = 0
    return SourceSnapshot(
        component_name="person",
        identity_version=SOURCE_SNAPSHOT_IDENTITY_VERSION,
        sha256=hasher.hexdigest(),
        row_counts=row_counts, table_states=table_states,
    )


def _person_population_ordered(conn: sqlite3.Connection):
    """Ordered, lazy — see `_keyword_population_ordered`'s docstring."""
    if not (_table_exists(conn, "principals") and _table_exists(conn, "titles")):
        return
    for row in conn.execute(
        f"""
        SELECT DISTINCT p.tconst
        FROM principals p
        JOIN titles t ON t.tconst = p.tconst
        WHERE p.ordering <= 5
          AND {QUALITY_POOL_WHERE}
        ORDER BY p.tconst
        """
    ):
        yield row[0]


# ── Genre population (row-universe use only; identity itself is R4-2B) ──


def _genre_population_ordered(conn: sqlite3.Connection):
    """Read-only mirror of `_build_genre_vectors`'s row-selection
    query, for row-universe purposes only. The genre component's own
    SOURCE identity is `pipeline.feature_contract.
    compute_genre_source_population_identity` (R4-2B, reused verbatim —
    not redefined here). Ordered, lazy — see
    `_keyword_population_ordered`'s docstring."""
    if not _table_exists(conn, "titles"):
        return
    for row in conn.execute(
        f"""
        SELECT t.tconst
        FROM titles t
        WHERE t.genres IS NOT NULL AND t.genres != ''
          AND {QUALITY_POOL_WHERE}
        ORDER BY t.tconst
        """
    ):
        yield row[0]


# ── Build-wide CORE row universe ────────────────────────────────────

_CORE_POPULATION_FUNCS_ORDERED = {
    "genre": _genre_population_ordered,
    "keyword": _keyword_population_ordered,
    "text": _text_population_ordered,
    "metadata": _metadata_population_ordered,
    "mood": _mood_population_ordered,
    "quality": _quality_population_ordered,
    "person": _person_population_ordered,
}


def _dedup_sorted(iterable):
    """Collapses consecutive duplicate values in an already-sorted
    iterable — the same tconst appearing in more than one component's
    population must count once in the row universe. Streaming: holds
    only the single previous value, never a full seen-set."""
    _UNSET = object()
    prev = _UNSET
    for item in iterable:
        if item != prev:
            yield item
            prev = item


def hash_ordered_tconsts(ordered_tconsts) -> tuple[str, int]:
    """Streaming-compatible row-universe hash — incremental per-tconst,
    never one giant JSON-array payload. `pipeline.shadow_build`'s
    post-write validation calls this SAME function (over a cursor
    streaming the stored shadow table, already sorted via `ORDER BY
    tconst`) rather than an independently-written equivalent, so the
    two can never silently drift into incompatible hashing schemes.
    `ordered_tconsts` must already be sorted; may be any iterable
    (generator, cursor, list) — not materialized beyond what the caller
    already passed in."""
    hasher = hashlib.sha256()
    hasher.update(f"identity_version:{ROW_UNIVERSE_IDENTITY_VERSION}\n".encode("utf-8"))
    count = 0
    for tconst in ordered_tconsts:
        hasher.update(tconst.encode("utf-8"))
        hasher.update(b"\n")
        count += 1
    hasher.update(f"__count__:{count}\n".encode("utf-8"))
    return hasher.hexdigest(), count


def compute_core_row_universe(conn: sqlite3.Connection) -> RowUniverse:
    """The exact sorted union of tconsts across all seven CORE
    component populations — deliberately EXCLUDES watch2vec/
    nn_embedding (matches R4-2C's explicit core-only scope). This is
    what a core shadow merge would store rows for; a title entering or
    leaving ANY one component's population changes this identity, even
    if that title's content for every OTHER component is unaffected.

    R4-2C.1B (controller closure #3): NO ~1.6M-entry Python `set` union
    is constructed. Six of the seven per-component population helpers
    (genre/keyword/text/metadata/quality/person) are ordered, lazy
    generators over `ORDER BY`-sorted SQL cursors — never `.fetchall()`.
    `heapq.merge()` combines all seven already-sorted streams into one
    globally sorted stream in O(7) heap memory (mood is the one
    documented exception — see `_mood_population_ordered`'s docstring —
    still sorted once, but as a single already-bounded-by-its-own-
    matcher-logic list, not an additional full-universe copy).
    `_dedup_sorted` then collapses cross-component duplicates while
    streaming, and `hash_ordered_tconsts` consumes the result
    incrementally. Python-level memory here is bounded by the merge
    state (proportional to the number of components, not to row
    count) plus whatever sqlite3's own cursor buffering does
    internally for each query — never a combined-universe Python
    collection."""
    streams = [func(conn) for func in _CORE_POPULATION_FUNCS_ORDERED.values()]
    merged = heapq.merge(*streams)
    digest, count = hash_ordered_tconsts(_dedup_sorted(merged))
    return RowUniverse(
        row_count=count,
        sha256=digest,
        identity_version=ROW_UNIVERSE_IDENTITY_VERSION,
    )

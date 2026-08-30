"""
pipeline/data_hygiene.py — Batch 2 finalization: a reusable three-layer
data-cleanliness contract for every future production enrichment batch
(TMDB identity, TMDB full detail, Wikidata full pass, DDD, Cinemorgue).

Replaces "run N titles, then hope the checks find anything strange" with
"the connection is technically incapable of writing outside its source
boundary, then the batch's result is independently proven coherent":

  1. PRE-BATCH  — capture cheap global sentinels (`capture_global_sentinels`)
     plus a strong batch-scoped canonical content fingerprint
     (`compute_batch_canonical_fingerprint`/`compute_batch_title_genres_fingerprint`)
     for exactly the tconsts about to be attempted, before a single title
     is processed.
  2. DURING-BATCH — `write_guard`: a `sqlite3.Connection.set_authorizer()`
     guard, installed per-title, that makes the connection unable to
     INSERT/UPDATE/DELETE any table outside the active source's
     allowlist (and unable to run any schema/attach/pragma statement at
     all) — enforced by SQLite itself, not by code review.
  3. POST-BATCH — `run_post_batch_checks`: reconciliation (attempted ==
     sum of every outcome bucket), per-source contradiction detectors,
     batch-scoped orphan/duplicate/JSON-value checks, a
     `PRAGMA quick_check` cadence, and a before/after comparison of the
     sentinels and canonical fingerprints captured in step 1 — rolled up
     into one `DATA_VERDICT`.

SCALE (Batch 2 final correction): at 892,060-title catalog scale, `titles`
(~12.3M rows), `principals` (~97M rows historically), `title_genres`
(~19M rows), and `title_features` (large payloads) are FAR too large to
content-hash on every 5,000-title chunk — doing so would make the
hygiene check itself more expensive than the enrichment batch. Those
tables get a cheap `COUNT(*)` sentinel every batch and a full content
hash only under an explicit `deep=True` milestone call
(`capture_deep_protected_snapshot`). Genuinely small protected tables
(`feature_metadata`, `feature_builds`, `user_taste_clusters`,
`user_taste_assignments`, `user_tags`, `user_notes`) get a full content
hash every batch regardless — they're cheap enough that there's no
tradeoff to make. Strong protection for the titles a batch actually
touched comes from `compute_batch_canonical_fingerprint` — a
deterministic hash of each touched tconst's real `titles`/`ratings`/
`principals`/`crew`/`title_akas` row content (not merely the tconst
list), scoped by `WHERE tconst IN (...)` so it never scans an unrelated
row.

DELIBERATELY NOT part of `db_migrations._MIGRATIONS` and installs no
schema of its own — this module is pure logic over tables that already
exist (or don't; every check tolerates an unattempted/not-yet-installed
attempt table exactly the way `pipeline.wikidata_attempts` etc. do).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field

# ── Source table ownership (single source of truth for the write guard) ──
#
# Mirrors the write-ownership boundaries established across Batch 1/1B/2:
# TMDB owns title_enrichment + its children; Wikidata owns title_wikidata_*/
# title_awards/title_review_scores; DDD owns only title_triggers; Cinemorgue
# owns only cinemorgue_*. Each source's own durable attempt-state table is
# part of its own allowlist (it is that source's bookkeeping, not shared
# state) — nothing here ever grants a source write access to another
# source's tables, its attempt table, or any IMDb-canonical table.

TMDB_IDENTITY_TABLES = frozenset({"title_enrichment"})

TMDB_FULL_DETAIL_TABLES = frozenset({
    "title_enrichment", "title_keywords", "title_images", "title_videos",
    "title_certifications", "title_recommendations",
})

WIKIDATA_FULL_TABLES = frozenset({
    "title_wikidata_genres", "title_wikidata_themes", "title_wikidata_assessments",
    "title_awards", "title_review_scores", "title_wikidata_full_attempts",
})

DDD_TABLES = frozenset({"title_triggers", "title_ddd_attempts"})

CINEMORGUE_TABLES = frozenset({
    "cinemorgue_deaths", "cinemorgue_death_categories", "cinemorgue_scraped",
    "title_cinemorgue_attempts",
})

SOURCE_TABLE_ALLOWLISTS: dict[str, frozenset[str]] = {
    "tmdb_identity": TMDB_IDENTITY_TABLES,
    "tmdb_full_detail": TMDB_FULL_DETAIL_TABLES,
    "wikidata_full": WIKIDATA_FULL_TABLES,
    "ddd": DDD_TABLES,
    "cinemorgue": CINEMORGUE_TABLES,
}

# Explicit, defense-in-depth list of tables no Batch-2 enrichment source
# has any legitimate reason to touch during an acquisition batch. The
# write guard's real enforcement mechanism is default-deny (a source may
# only write SOURCE_TABLE_ALLOWLISTS[source], full stop) — this list is
# NOT what makes writing to `titles` impossible. It exists so the
# protected-table checks below have one fixed, reviewable set of tables
# to watch, independent of the guard.
#
# Split in two by size, because a full content hash of every row is only
# affordable for one of the two groups:
#
# LARGE_SENTINEL_TABLES: can grow without bound (titles ~12.3M rows,
# principals ~97M historically, title_genres ~19M, title_features holds
# large per-title payloads). Every batch gets only a cheap `COUNT(*)` on
# these — a full content hash is reserved for explicit `deep=True`
# milestone calls (see `capture_deep_protected_snapshot`). A table
# belongs here because it CAN grow unbounded, never merely because it
# happens to be small today.
LARGE_SENTINEL_TABLES = frozenset({
    "titles", "persons", "principals", "crew", "ratings", "title_akas",
    "title_genres", "title_features",
})

# SMALL_PROTECTED_TABLES: bounded by the number of distinct
# users/clusters/feature-build-runs this app will ever have, not by
# catalog size — a full content hash every batch is genuinely cheap
# here, so there's no tradeoff to make.
SMALL_PROTECTED_TABLES = frozenset({
    "user_tags", "user_notes", "feature_metadata", "feature_builds",
    "user_taste_clusters", "user_taste_assignments",
})

# Union — used only by the explicit deep/milestone full-content snapshot.
PROTECTED_TABLES = LARGE_SENTINEL_TABLES | SMALL_PROTECTED_TABLES


# ── DURING-BATCH: connection-scoped SQLite write guard ──────────────────

_WRITE_ACTIONS = {
    sqlite3.SQLITE_INSERT: "INSERT",
    sqlite3.SQLITE_UPDATE: "UPDATE",
    sqlite3.SQLITE_DELETE: "DELETE",
}

# Schema/attach/pragma statements have no legitimate place in a per-title
# enrichment write — schema setup happens before the guard is installed,
# and nothing in this batch needs to attach another database or issue a
# pragma mid-batch. Denied unconditionally, regardless of source.
_ALWAYS_DENIED_ACTIONS = frozenset({
    sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_DROP_TRIGGER,
    sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_DROP_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_TRIGGER,
    sqlite3.SQLITE_CREATE_TEMP_VIEW, sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
    sqlite3.SQLITE_REINDEX, sqlite3.SQLITE_ANALYZE,
    sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE,
    sqlite3.SQLITE_PRAGMA,
})


class WriteGuardViolation(Exception):
    """What a denied write means, recorded by `WriteGuard` for the
    post-batch report. SQLite itself is what actually stops the write —
    it raises `sqlite3.DatabaseError` ("not authorized") at the
    offending statement, which propagates through the source function's
    existing try/except+rollback (every Batch 1/2 writer already wraps
    its per-title writes this way) exactly like any other DB exception.
    This class exists so `WriteGuard.violations` can report *why* in
    human terms even when the caller's own except-block swallowed the
    DatabaseError before the guard's caller ever saw it directly."""

    def __init__(self, source: str, action: str, table: str):
        self.source = source
        self.action = action
        self.table = table
        super().__init__(
            f"write guard denied {action} on {table!r} for source {source!r} "
            f"(not in its allowlist: {sorted(SOURCE_TABLE_ALLOWLISTS[source])})"
        )


class WriteGuard:
    """Connection-scoped write guard. While installed, `conn` cannot
    INSERT/UPDATE/DELETE any table outside `SOURCE_TABLE_ALLOWLISTS[source]`
    and cannot run any schema/attach/pragma statement at all. Reads are
    never restricted — every source legitimately reads tables it doesn't
    own (Wikidata reads `title_enrichment.wikidata_id`, written by TMDB;
    every source reads `titles`).

    Use as a context manager so the authorizer is always removed on exit,
    including on exception — a guard that silently stayed installed past
    its batch, or installed for the wrong source on a shared connection,
    would be worse than no guard at all."""

    def __init__(self, conn: sqlite3.Connection, source: str):
        if source not in SOURCE_TABLE_ALLOWLISTS:
            raise ValueError(f"unknown write-guard source: {source!r}")
        self.conn = conn
        self.source = source
        self.allowed_tables = SOURCE_TABLE_ALLOWLISTS[source]
        self.violations: list[WriteGuardViolation] = []

    def _authorize(self, action, arg1, arg2, db_name, trigger_name):
        if action in _WRITE_ACTIONS:
            if arg1 in self.allowed_tables:
                return sqlite3.SQLITE_OK
            self.violations.append(
                WriteGuardViolation(self.source, _WRITE_ACTIONS[action], arg1)
            )
            return sqlite3.SQLITE_DENY
        if action in _ALWAYS_DENIED_ACTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def __enter__(self) -> "WriteGuard":
        self.conn.set_authorizer(self._authorize)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.conn.set_authorizer(None)
        return False


def write_guard(conn: sqlite3.Connection, source: str) -> WriteGuard:
    """`with write_guard(conn, "wikidata_full"): enrich_title_wikidata(conn, tconst)`"""
    return WriteGuard(conn, source)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _checksum_table(conn: sqlite3.Connection, table: str) -> str:
    """Order-independent FULL-TABLE content checksum: hash each row's
    repr, sort the hashes, hash the sorted list. Only ever called for
    `SMALL_PROTECTED_TABLES` every batch, or for any `PROTECTED_TABLES`
    table under an explicit `deep=True` milestone call — never for
    `LARGE_SENTINEL_TABLES` on a normal batch (see module docstring)."""
    rows = conn.execute(f"SELECT * FROM {table}").fetchall()
    row_hashes = sorted(
        hashlib.sha256(repr(tuple(row)).encode()).hexdigest() for row in rows
    )
    return hashlib.sha256("\n".join(row_hashes).encode()).hexdigest()


# ── PRE-BATCH (cheap, every batch): global sentinels ─────────────────────

@dataclass(frozen=True)
class GlobalSentinels:
    """Cheap, catalog-size-independent invariants captured before and
    after every batch, regardless of scale. Every field here is either a
    `COUNT(*)` (fast even at 12.3M/97M rows — a single index/B-tree
    walk, no row content read) or a full content hash of a table that is
    genuinely small. Detects: unexpected row insertion/deletion,
    schema_version drift, watched-state churn, feature-build lifecycle
    changes, and genre_mapping drift while the projection is frozen —
    NOT a substitute for `compute_batch_canonical_fingerprint`, which is
    what actually proves the batch's own titles weren't altered.

    `catalog_snapshot_version`/`target_snapshot_version` are echoed
    straight through from whatever the caller's batch runner is already
    operating against (it always knows this without recomputing) —
    deliberately NOT re-derived by calling
    `pipeline.catalog.discover_full_movie_catalog` here, which would
    itself scan all 892,060 `titles` rows on every batch and reintroduce
    exactly the cost this correction removes."""

    schema_version: int | None
    large_table_counts: dict[str, int | None]
    small_table_fingerprints: dict[str, str]
    watched_count: int
    genre_mapping_count: int | None
    active_feature_build: tuple[str, str] | None
    catalog_snapshot_version: str | None
    target_snapshot_version: str | None

    def diff(self, other: "GlobalSentinels") -> list[str]:
        """Names of every sentinel that changed. Empty means: not one
        cheap global invariant moved, at all, in any way."""
        changed = []
        if self.schema_version != other.schema_version:
            changed.append("schema_version")
        for table in LARGE_SENTINEL_TABLES:
            if self.large_table_counts.get(table) != other.large_table_counts.get(table):
                changed.append(f"count:{table}")
        for table in SMALL_PROTECTED_TABLES:
            if self.small_table_fingerprints.get(table) != other.small_table_fingerprints.get(table):
                changed.append(f"content:{table}")
        if self.watched_count != other.watched_count:
            changed.append("watched_count")
        if self.genre_mapping_count != other.genre_mapping_count:
            changed.append("genre_mapping_count")
        if self.active_feature_build != other.active_feature_build:
            changed.append("active_feature_build")
        if self.catalog_snapshot_version != other.catalog_snapshot_version:
            changed.append("catalog_snapshot_version")
        if self.target_snapshot_version != other.target_snapshot_version:
            changed.append("target_snapshot_version")
        return changed


def capture_global_sentinels(
    conn: sqlite3.Connection,
    *,
    catalog_snapshot_version: str | None = None,
    target_snapshot_version: str | None = None,
) -> GlobalSentinels:
    """Call once immediately before a batch starts, and again
    immediately after it ends — cheap enough to do every single batch,
    from a 25-title canary to a 5,000-title production chunk."""
    schema_version = None
    if _table_exists(conn, "schema_version"):
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        schema_version = row[0] if row else None

    large_table_counts: dict[str, int | None] = {}
    for table in LARGE_SENTINEL_TABLES:
        large_table_counts[table] = (
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if _table_exists(conn, table) else None
        )

    small_table_fingerprints: dict[str, str] = {}
    for table in SMALL_PROTECTED_TABLES:
        small_table_fingerprints[table] = (
            _checksum_table(conn, table) if _table_exists(conn, table)
            else hashlib.sha256(b"").hexdigest()
        )

    watched_count = (
        conn.execute("SELECT COUNT(*) FROM titles WHERE isWatched = 1").fetchone()[0]
        if _table_exists(conn, "titles") else 0
    )

    genre_mapping_count = (
        conn.execute("SELECT COUNT(*) FROM genre_mapping").fetchone()[0]
        if _table_exists(conn, "genre_mapping") else None
    )

    active_feature_build = None
    if _table_exists(conn, "feature_builds"):
        row = conn.execute(
            "SELECT build_id, status FROM feature_builds WHERE status = 'ACTIVE'"
        ).fetchone()
        active_feature_build = (row[0], row[1]) if row else None

    return GlobalSentinels(
        schema_version=schema_version,
        large_table_counts=large_table_counts,
        small_table_fingerprints=small_table_fingerprints,
        watched_count=watched_count,
        genre_mapping_count=genre_mapping_count,
        active_feature_build=active_feature_build,
        catalog_snapshot_version=catalog_snapshot_version,
        target_snapshot_version=target_snapshot_version,
    )


# ── PRE-BATCH (deep, milestone-only): full protected-table snapshot ──────

@dataclass(frozen=True)
class DeepProtectedSnapshot:
    """A full content hash of EVERY `PROTECTED_TABLES` table, including
    the large ones (`titles`, `principals`, `title_genres`, ...). Only
    ever call this explicitly at a milestone (first 25-50 canary, the
    1,000-title gate, every ~25,000 successfully processed titles,
    source completion, before a Shadow V2/feature rebuild, or
    immediately after any normal-mode hygiene failure) — never
    implicitly on every ordinary batch. See module docstring for why."""

    counts: dict[str, int]
    checksums: dict[str, str]

    def diff(self, other: "DeepProtectedSnapshot") -> list[str]:
        changed = []
        for table in PROTECTED_TABLES:
            if self.counts.get(table) != other.counts.get(table):
                changed.append(table)
            elif self.checksums.get(table) != other.checksums.get(table):
                changed.append(table)
        return changed


def capture_deep_protected_snapshot(conn: sqlite3.Connection) -> DeepProtectedSnapshot:
    """EXPENSIVE at full-catalog scale — full content hash of every
    `PROTECTED_TABLES` table, large ones included. Call only under an
    explicit `deep=True` milestone, never implicitly per-batch."""
    counts: dict[str, int] = {}
    checksums: dict[str, str] = {}
    for table in PROTECTED_TABLES:
        if not _table_exists(conn, table):
            counts[table] = 0
            checksums[table] = hashlib.sha256(b"").hexdigest()
            continue
        counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        checksums[table] = _checksum_table(conn, table)
    return DeepProtectedSnapshot(counts=counts, checksums=checksums)


# ── Batch-scoped canonical content fingerprint ────────────────────────────
#
# Strong, scoped-by-WHERE-tconst-IN protection for exactly the titles a
# batch touches: hashes real row CONTENT from titles/ratings/principals/
# crew/title_akas, not merely the tconst list — a fingerprint over IDs
# alone would prove batch *membership* didn't change without proving the
# IMDb-canonical VALUES for those titles weren't altered.

# (table, tconst-column, surrogate columns to exclude from hashed content,
#  deterministic ORDER BY columns). Surrogate autoincrement ids
# (principals.id, crew.id, title_akas.id) are excluded from the hashed
# content — including them would make two logically-identical rows
# inserted in a different physical order hash differently, which the
# ORDER BY below already makes unnecessary and would actively break
# order-independence.
_CANONICAL_FINGERPRINT_TABLES: tuple[tuple[str, str, frozenset[str], tuple[str, ...]], ...] = (
    ("titles", "tconst", frozenset(), ("tconst",)),
    ("ratings", "tconst", frozenset(), ("tconst",)),
    ("principals", "tconst", frozenset({"id"}), ("tconst", "ordering", "nconst")),
    ("crew", "tconst", frozenset({"id"}), ("tconst", "nconst", "role")),
    ("title_akas", "titleId", frozenset({"id"}), ("titleId", "ordering")),
)


def _ordered_columns(conn: sqlite3.Connection, table: str, *, exclude: frozenset[str] = frozenset()) -> list[str]:
    """Schema introspection via `PRAGMA table_info`, which returns
    columns in stable declaration order (`cid`) — never a hand-typed
    guess, and automatically picks up a future column addition."""
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [row[1] for row in info if row[1] not in exclude]


def _serialize_value(value: object) -> str:
    """NULL must never collide with an empty string or the int 0 — tag
    every value with its Python type before repr()-ing it."""
    if value is None:
        return "\x00NULL\x00"
    return f"{type(value).__name__}:{value!r}"


def _table_content_fingerprint(
    conn: sqlite3.Connection,
    table: str,
    key_col: str,
    order_cols: tuple[str, ...],
    tconsts: list[str],
    *,
    exclude: frozenset[str] = frozenset(),
) -> str:
    """Deterministic content hash of `table`'s rows restricted to
    `key_col IN tconsts`. The explicit `ORDER BY` (a real natural/PK
    order, never physical rowid) is what makes the result independent of
    SQLite's physical row layout — two databases holding the same
    logical rows inserted in a different order hash identically."""
    if not _table_exists(conn, table):
        return hashlib.sha256(f"TABLE:{table}|ABSENT".encode()).hexdigest()

    columns = _ordered_columns(conn, table, exclude=exclude)
    if not tconsts:
        header = f"TABLE:{table}|COLS:{','.join(columns)}|N:0"
        return hashlib.sha256(header.encode()).hexdigest()

    placeholders = ",".join("?" * len(tconsts))
    col_list = ", ".join(columns)
    order_by = ", ".join(order_cols)
    rows = conn.execute(
        f"SELECT {col_list} FROM {table} WHERE {key_col} IN ({placeholders}) ORDER BY {order_by}",
        tconsts,
    ).fetchall()
    header = f"TABLE:{table}|COLS:{','.join(columns)}|N:{len(rows)}"
    body = "\n".join("|".join(_serialize_value(row[i]) for i in range(len(columns))) for row in rows)
    return hashlib.sha256((header + "\n" + body).encode()).hexdigest()


def compute_batch_canonical_fingerprint(conn: sqlite3.Connection, tconsts: list[str] | tuple[str, ...]) -> str:
    """The strong batch-scoped identity: real `titles` (isWatched and
    every other IMDb-canonical column included, via schema
    introspection), `ratings`, `principals`, `crew`, and `title_akas`
    CONTENT for exactly this batch's tconsts — sorted/deduplicated so
    the result is independent of processing order, and scoped by
    `WHERE ... IN (...)` so it never touches a row outside the batch.
    Call once before the source writer starts and once after it exits;
    a mismatch means something changed an IMDb-canonical value for a
    title this batch was supposedly only reading, not writing."""
    unique_sorted = sorted(set(tconsts))
    per_table_hashes = [
        _table_content_fingerprint(conn, table, key_col, order_cols, unique_sorted, exclude=exclude)
        for table, key_col, exclude, order_cols in _CANONICAL_FINGERPRINT_TABLES
    ]
    combined = "TCONSTS:" + ",".join(unique_sorted) + "\n" + "\n".join(
        f"{spec[0]}:{h}" for spec, h in zip(_CANONICAL_FINGERPRINT_TABLES, per_table_hashes)
    )
    return hashlib.sha256(combined.encode()).hexdigest()


def compute_batch_title_genres_fingerprint(conn: sqlite3.Connection, tconsts: list[str] | tuple[str, ...]) -> str:
    """Separate from `compute_batch_canonical_fingerprint` because
    `title_genres` (~19M rows) is one of `LARGE_SENTINEL_TABLES` and the
    write guard already denies it outright during acquisition (frozen
    projection) — this proves the *batch-scoped content* didn't move
    either, without ever hashing the other ~19M rows outside the batch."""
    unique_sorted = sorted(set(tconsts))
    return _table_content_fingerprint(conn, "title_genres", "tconst", ("tconst", "genre"), unique_sorted)


def compute_batch_fingerprint(tconsts: list[str] | tuple[str, ...]) -> str:
    """A plain identity for "exactly this set of tconsts" — sorted/
    deduplicated so it's independent of processing order. NOTE: this
    hashes only the ID LIST, not row content — it proves batch
    *membership* didn't change, nothing about whether the underlying
    IMDb values for those titles were altered. Use
    `compute_batch_canonical_fingerprint` for that; this one remains
    useful as a lightweight batch-identity tag (e.g. for logging/
    idempotency keys) where content verification isn't the point."""
    unique_sorted = sorted(set(tconsts))
    return hashlib.sha256("\n".join(unique_sorted).encode()).hexdigest()


# ── POST-BATCH: reconciliation ───────────────────────────────────────────

class ReconciliationError(Exception):
    """Raised when a batch's own reported outcome counts don't sum to its
    attempted count — the batch runner's bookkeeping is internally
    inconsistent, independent of anything found in the database itself."""


def reconcile_outcome_counts(attempted: int, outcome_counts: dict[str, int]) -> None:
    """attempted must equal the sum of every outcome bucket the caller
    reports (e.g. success_with_data + success_empty/no_match +
    not_applicable + source_failure + database_failure) — every attempted
    title must land in exactly one bucket, never zero, never more than
    one. Raises ReconciliationError on mismatch; returns None on match."""
    total = sum(outcome_counts.values())
    if total != attempted:
        raise ReconciliationError(
            f"attempted={attempted} but outcome buckets sum to {total} "
            f"({outcome_counts!r})"
        )


# ── POST-BATCH: per-source contradiction detectors ───────────────────────

@dataclass(frozen=True)
class Contradiction:
    source: str
    tconst: str
    description: str


def find_tmdb_contradictions(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    """A title cannot be 'full_enriched' (enriched_at set) without a real
    tmdb_id — enrich_title_full_detail requires an existing tmdb_id and
    never sets enriched_at on failure, so this combination can only arise
    from a bug or a hand-edited row."""
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"""SELECT tconst FROM title_enrichment
            WHERE tconst IN ({placeholders})
              AND enriched_at IS NOT NULL AND tmdb_id IS NULL""",
        tconsts,
    ).fetchall()
    return [
        Contradiction("tmdb_full_detail", r["tconst"], "enriched_at set but tmdb_id is NULL")
        for r in rows
    ]


def find_wikidata_contradictions(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    """Two invariants specific to the full-pass attempt table:

    1. A FULL_SUCCESS_* status requires a real wikidata_id — the full
       pass can only run (and only ever calls record_attempt with a
       success status) after confirming `title_enrichment.wikidata_id`
       is set; a success status with no wikidata_id is a contradiction.
    2. A NOT_APPLICABLE status must not coexist with a present
       wikidata_id for a title that was actually re-examined THIS batch
       — the stale-NOT_APPLICABLE fix means enrich_title_wikidata now
       re-attempts (and overwrites the row) once a wikidata_id appears,
       so seeing both together, restricted to titles this batch actually
       touched, indicates that fix regressed."""
    if not tconsts:
        return []
    from pipeline.wikidata_full_attempts import (
        WD_FULL_NOT_APPLICABLE,
        WD_FULL_SUCCESS_EMPTY,
        WD_FULL_SUCCESS_WITH_DATA,
        table_exists as wd_full_table_exists,
    )

    if not wd_full_table_exists(conn):
        return []

    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"""SELECT a.tconst AS tconst, a.status AS status, e.wikidata_id AS wikidata_id
            FROM title_wikidata_full_attempts a
            LEFT JOIN title_enrichment e ON e.tconst = a.tconst
            WHERE a.tconst IN ({placeholders})""",
        tconsts,
    ).fetchall()

    out: list[Contradiction] = []
    for r in rows:
        if r["status"] in (WD_FULL_SUCCESS_WITH_DATA, WD_FULL_SUCCESS_EMPTY) and not r["wikidata_id"]:
            out.append(Contradiction(
                "wikidata_full", r["tconst"],
                f"status={r['status']!r} but title_enrichment.wikidata_id is NULL",
            ))
        elif r["status"] == WD_FULL_NOT_APPLICABLE and r["wikidata_id"]:
            out.append(Contradiction(
                "wikidata_full", r["tconst"],
                "status=NOT_APPLICABLE but title_enrichment.wikidata_id is set "
                "(stale — should have been re-attempted this batch)",
            ))
    return out


def find_ddd_contradictions(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    """`title_ddd_attempts.status` must be one of DDD's own valid
    statuses — re-validated directly against the row rather than trusting
    `record_attempt`'s ValueError alone, in case a status was ever
    written through anything other than that function (hand-edited row,
    a future direct-SQL bug)."""
    if not tconsts:
        return []
    from pipeline.ddd_attempts import _VALID_STATUSES, table_exists as ddd_table_exists

    if not ddd_table_exists(conn):
        return []
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"SELECT tconst, status FROM title_ddd_attempts WHERE tconst IN ({placeholders})",
        tconsts,
    ).fetchall()
    out = [
        Contradiction("ddd", r["tconst"], f"unrecognized status {r['status']!r}")
        for r in rows if r["status"] not in _VALID_STATUSES
    ]

    # Batch 10B: a NO_MATCH attempt asserts "DDD found nothing for this
    # title" -- title_triggers (DDD's own, only, source-owned table)
    # having rows for that same tconst directly contradicts that claim.
    # This can only arise from a bug or a hand-edited row (the normal
    # writer, persist_title_ddd_result, always deletes title_triggers
    # before recording NO_MATCH) or the pre-migration legacy state this
    # batch discovered -- never a legitimate steady-state outcome.
    from pipeline.ddd_attempts import DDD_NO_MATCH as _DDD_NO_MATCH

    no_match_tconsts = [r["tconst"] for r in rows if r["status"] == _DDD_NO_MATCH]
    if no_match_tconsts and _table_exists(conn, "title_triggers"):
        nm_placeholders = ",".join("?" * len(no_match_tconsts))
        contradicting = conn.execute(
            f"SELECT DISTINCT tconst FROM title_triggers WHERE tconst IN ({nm_placeholders})",
            no_match_tconsts,
        ).fetchall()
        out.extend(
            Contradiction("ddd", r["tconst"], "NO_MATCH status with existing title_triggers rows")
            for r in contradicting
        )
    return out


def find_cinemorgue_contradictions(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    """Same defensive re-validation as DDD, plus: a MATCHED status
    requires the wrapper to have actually run enrich_title_deaths, but
    zero deaths is a legitimate outcome (a matched page can genuinely
    have no recorded deaths) — so MATCHED-with-zero-deaths is NOT
    flagged here; only an unrecognized status is."""
    if not tconsts:
        return []
    from pipeline.cinemorgue_attempts import _VALID_STATUSES, table_exists as cm_table_exists

    if not cm_table_exists(conn):
        return []
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"SELECT tconst, status FROM title_cinemorgue_attempts WHERE tconst IN ({placeholders})",
        tconsts,
    ).fetchall()
    return [
        Contradiction("cinemorgue", r["tconst"], f"unrecognized status {r['status']!r}")
        for r in rows if r["status"] not in _VALID_STATUSES
    ]


def find_all_contradictions(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    return (
        find_tmdb_contradictions(conn, tconsts)
        + find_wikidata_contradictions(conn, tconsts)
        + find_ddd_contradictions(conn, tconsts)
        + find_cinemorgue_contradictions(conn, tconsts)
    )


# ── POST-BATCH: orphan checks (batch-scoped) ─────────────────────────────

# table -> (tconst column, requires a `titles` row to be non-orphaned)
_CHILD_TABLES_BY_TCONST = (
    "title_enrichment", "title_keywords", "title_images", "title_videos",
    "title_certifications", "title_recommendations", "title_triggers",
    "title_wikidata_genres", "title_wikidata_themes", "title_wikidata_assessments",
    "title_awards", "title_review_scores", "cinemorgue_deaths",
)


def find_orphans(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    """Batch-scoped, not a full-table rescan: for exactly the tconsts
    this batch attempted, confirm every child-table row referencing one
    of them still has a corresponding `titles` row. IMDb canonical data
    is never deleted by any enrichment source, so this can only fire if
    something (a bug, a manual edit) removed a title out from under
    already-written enrichment data."""
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    out: list[Contradiction] = []
    for table in _CHILD_TABLES_BY_TCONST:
        if not _table_exists(conn, table):
            continue
        rows = conn.execute(
            f"""SELECT DISTINCT t.tconst FROM {table} t
                WHERE t.tconst IN ({placeholders})
                  AND NOT EXISTS (SELECT 1 FROM titles WHERE titles.tconst = t.tconst)""",
            tconsts,
        ).fetchall()
        out.extend(
            Contradiction(table, r["tconst"], f"{table} row has no corresponding titles row")
            for r in rows
        )
    return out


# ── POST-BATCH: duplicate/grain checks (batch-scoped) ────────────────────

# table -> natural-key columns that must be unique per row, restricted to
# tables whose actual PRIMARY KEY is a surrogate id (title_images.id,
# title_videos.id) and which therefore have no DB-level constraint
# preventing a logically duplicate row (the same TMDB image inserted
# twice under two different ids). Every other child table already has a
# real composite PRIMARY KEY or UNIQUE constraint on its natural grain
# (e.g. cinemorgue_deaths's UNIQUE(actor_name, film_title, film_year,
# character_name)) — SQLite itself already makes a duplicate there
# impossible, so re-checking it here would be redundant. Every
# enrichment writer deletes-then-inserts per title (verified across
# enrich.py), so a hit here would indicate that discipline broke, not an
# expected outcome.
_NATURAL_KEYS = {
    "title_images": ("tconst", "type", "file_path"),
    "title_videos": ("tconst", "video_key"),
}


def find_duplicates(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    out: list[Contradiction] = []
    for table, key_cols in _NATURAL_KEYS.items():
        if not _table_exists(conn, table):
            continue
        col_list = ", ".join(key_cols)
        rows = conn.execute(
            f"""SELECT {col_list}, COUNT(*) AS n FROM {table}
                WHERE tconst IN ({placeholders})
                GROUP BY {col_list}
                HAVING COUNT(*) > 1""",
            tconsts,
        ).fetchall()
        for r in rows:
            key_values = tuple(r[c] for c in key_cols)
            out.append(Contradiction(
                table, r["tconst"], f"{r['n']} duplicate rows for key {key_values}"
            ))
    return out


# ── POST-BATCH: JSON-value validation (batch-scoped) ─────────────────────

_JSON_COLUMNS = {
    "title_enrichment": ("spoken_languages", "tmdb_genres", "origin_country"),
}


def find_invalid_json(conn: sqlite3.Connection, tconsts: list[str]) -> list[Contradiction]:
    """Every JSON-typed column this batch could have written, for
    exactly the tconsts it touched, must either be NULL or parse as
    valid JSON — a malformed value here would silently break every
    downstream reader (the UI, feature building) far from where it was
    actually written."""
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    out: list[Contradiction] = []
    for table, columns in _JSON_COLUMNS.items():
        if not _table_exists(conn, table):
            continue
        for col in columns:
            rows = conn.execute(
                f"""SELECT tconst, {col} AS val FROM {table}
                    WHERE tconst IN ({placeholders}) AND {col} IS NOT NULL""",
                tconsts,
            ).fetchall()
            for r in rows:
                try:
                    json.loads(r["val"])
                except (ValueError, TypeError):
                    out.append(Contradiction(table, r["tconst"], f"{col} is not valid JSON: {r['val']!r}"))
    return out


# ── POST-BATCH: physical integrity ────────────────────────────────────────

def run_integrity_check(conn: sqlite3.Connection, *, quick: bool = True) -> list[str]:
    """`PRAGMA quick_check` (default; fast, catches the vast majority of
    physical corruption) or `PRAGMA integrity_check` (`quick=False`;
    slower, exhaustive — meant for a periodic cadence, not every batch).
    Returns [] when the database reports itself clean; otherwise the raw
    list of problem descriptions SQLite reports."""
    pragma = "quick_check" if quick else "integrity_check"
    rows = conn.execute(f"PRAGMA {pragma}").fetchall()
    results = [r[0] for r in rows]
    if results == ["ok"]:
        return []
    return results


# ── DATA_VERDICT rollup ───────────────────────────────────────────────────

VERDICT_CLEAN = "CLEAN"
VERDICT_DIRTY = "DIRTY"
VERDICT_INCOMPLETE_DUE_TO_DATABASE_FAILURE = "INCOMPLETE_DUE_TO_DATABASE_FAILURE"


@dataclass
class HygieneResult:
    """The full post-batch report. `verdict` is the single field a batch
    runner gates its next step on:

    - CLEAN: source failures (network errors, genuine no-matches) are
      allowed and expected — nothing STRUCTURALLY wrong was found.
    - DIRTY: a contradiction, orphan, duplicate, invalid-JSON value,
      sentinel/canonical-fingerprint change, or write-guard violation
      was found — the batch produced data that cannot be trusted as-is.
    - INCOMPLETE_DUE_TO_DATABASE_FAILURE: a DB exception, an authorizer
      violation, or a failed rollback occurred during the batch itself —
      stop, don't auto-continue; the batch's own state may be unknown.
    """

    verdict: str
    reconciliation_error: str | None = None
    global_sentinel_changes: list[str] = field(default_factory=list)
    write_guard_violations: list[str] = field(default_factory=list)
    contradictions: list[Contradiction] = field(default_factory=list)
    orphans: list[Contradiction] = field(default_factory=list)
    duplicates: list[Contradiction] = field(default_factory=list)
    invalid_json: list[Contradiction] = field(default_factory=list)
    integrity_check_problems: list[str] = field(default_factory=list)
    batch_canonical_fingerprint_before: str | None = None
    batch_canonical_fingerprint_after: str | None = None
    batch_title_genres_fingerprint_before: str | None = None
    batch_title_genres_fingerprint_after: str | None = None
    canonical_fingerprint_mismatch: bool = False
    title_genres_fingerprint_mismatch: bool = False
    deep_global_check_performed: bool = False
    deep_protected_table_changes: list[str] = field(default_factory=list)

    def to_report(self) -> dict:
        def _c(items: list[Contradiction]) -> list[dict]:
            return [{"source": c.source, "tconst": c.tconst, "description": c.description} for c in items]

        return {
            "verdict": self.verdict,
            "reconciliation_error": self.reconciliation_error,
            "global_sentinels": self.global_sentinel_changes,
            "write_guard_violations": self.write_guard_violations,
            "contradictions": _c(self.contradictions),
            "orphans": _c(self.orphans),
            "duplicates": _c(self.duplicates),
            "invalid_json": _c(self.invalid_json),
            "integrity_check_problems": self.integrity_check_problems,
            "batch_canonical_fingerprint_before": self.batch_canonical_fingerprint_before,
            "batch_canonical_fingerprint_after": self.batch_canonical_fingerprint_after,
            "batch_title_genres_fingerprint_before": self.batch_title_genres_fingerprint_before,
            "batch_title_genres_fingerprint_after": self.batch_title_genres_fingerprint_after,
            "deep_global_check_performed": self.deep_global_check_performed,
            "deep_protected_table_changes": self.deep_protected_table_changes,
        }


def run_post_batch_checks(
    conn: sqlite3.Connection,
    *,
    tconsts: list[str],
    global_sentinels_before: GlobalSentinels,
    canonical_fingerprint_before: str,
    title_genres_fingerprint_before: str,
    write_guard_violations: list[WriteGuardViolation] | None = None,
    attempted: int | None = None,
    outcome_counts: dict[str, int] | None = None,
    database_failure: bool = False,
    run_full_integrity_check: bool = False,
    deep: bool = False,
    deep_snapshot_before: DeepProtectedSnapshot | None = None,
) -> HygieneResult:
    """Run every post-batch check and roll the results up into one
    `HygieneResult`.

    `database_failure=True` short-circuits straight to
    INCOMPLETE_DUE_TO_DATABASE_FAILURE — a caller sets this when the
    batch itself raised a DB exception or a rollback failed, regardless
    of what the checks below would otherwise find; a batch whose own
    execution went wrong cannot be trusted to have produced trustworthy
    state to check in the first place.

    Normal mode (`deep=False`, the default for every ordinary batch)
    never content-hashes `LARGE_SENTINEL_TABLES` — only cheap `COUNT(*)`
    sentinels plus the batch-scoped canonical/title_genres fingerprints,
    both restricted by `WHERE tconst IN (...)` to exactly this batch.

    `deep=True` (milestone calls only — see module docstring for the
    recommended cadence) additionally requires `deep_snapshot_before`
    (captured via `capture_deep_protected_snapshot` before the batch)
    and diffs it against a freshly captured snapshot now."""
    if database_failure:
        return HygieneResult(verdict=VERDICT_INCOMPLETE_DUE_TO_DATABASE_FAILURE)

    reconciliation_error: str | None = None
    if attempted is not None and outcome_counts is not None:
        try:
            reconcile_outcome_counts(attempted, outcome_counts)
        except ReconciliationError as e:
            reconciliation_error = str(e)

    global_sentinels_after = capture_global_sentinels(
        conn,
        catalog_snapshot_version=global_sentinels_before.catalog_snapshot_version,
        target_snapshot_version=global_sentinels_before.target_snapshot_version,
    )
    sentinel_changes = global_sentinels_before.diff(global_sentinels_after)

    canonical_fingerprint_after = compute_batch_canonical_fingerprint(conn, tconsts)
    canonical_mismatch = canonical_fingerprint_before != canonical_fingerprint_after

    title_genres_fingerprint_after = compute_batch_title_genres_fingerprint(conn, tconsts)
    title_genres_mismatch = title_genres_fingerprint_before != title_genres_fingerprint_after

    deep_protected_changes: list[str] = []
    if deep:
        if deep_snapshot_before is None:
            raise ValueError("deep=True requires deep_snapshot_before (capture_deep_protected_snapshot before the batch)")
        deep_snapshot_after = capture_deep_protected_snapshot(conn)
        deep_protected_changes = deep_snapshot_before.diff(deep_snapshot_after)

    guard_violation_strs = [str(v) for v in (write_guard_violations or [])]

    contradictions = find_all_contradictions(conn, tconsts)
    orphans = find_orphans(conn, tconsts)
    duplicates = find_duplicates(conn, tconsts)
    invalid_json = find_invalid_json(conn, tconsts)
    integrity_problems = run_integrity_check(conn, quick=not run_full_integrity_check)

    is_dirty = bool(
        reconciliation_error
        or sentinel_changes
        or guard_violation_strs
        or contradictions
        or orphans
        or duplicates
        or invalid_json
        or integrity_problems
        or canonical_mismatch
        or title_genres_mismatch
        or deep_protected_changes
    )

    return HygieneResult(
        verdict=VERDICT_DIRTY if is_dirty else VERDICT_CLEAN,
        reconciliation_error=reconciliation_error,
        global_sentinel_changes=sentinel_changes,
        write_guard_violations=guard_violation_strs,
        contradictions=contradictions,
        orphans=orphans,
        duplicates=duplicates,
        invalid_json=invalid_json,
        integrity_check_problems=integrity_problems,
        batch_canonical_fingerprint_before=canonical_fingerprint_before,
        batch_canonical_fingerprint_after=canonical_fingerprint_after,
        batch_title_genres_fingerprint_before=title_genres_fingerprint_before,
        batch_title_genres_fingerprint_after=title_genres_fingerprint_after,
        canonical_fingerprint_mismatch=canonical_mismatch,
        title_genres_fingerprint_mismatch=title_genres_mismatch,
        deep_global_check_performed=deep,
        deep_protected_table_changes=deep_protected_changes,
    )

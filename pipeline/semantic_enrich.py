"""
pipeline/semantic_enrich.py — R4-2C.3A.3B: deterministic target
discovery, semantic-only coverage planning, and a dry-run-safe CLI for
the future bulk semantic-enrichment job.

This module is planning/read-only machinery. No function here calls
`pipeline.enrich`'s HTTP-touching functions, and the only CLI mode
implemented is `--dry-run` (the default, and currently the only
supported mode — there is no flag that disables it). A future,
separately-authorized batch adds the actual write-mode execution path.

Frozen target identity (R4-2C.3A.2C, `docs/CONTROLLER_HANDOFF.md`):
the deterministic Home film-scoped semantic universe at `limit=5000` —
47,625 titles (43,754 movie + 3,871 tvMovie). `discover_semantic_target`
recomputes this from the live DB every time; the frozen numbers below
are an expected-identity snapshot to fail closed against, never a
substitute for recomputation and never a hard-coded tconst list.
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from pipeline.wikidata_attempts import (
    WD_FAILED,
    WD_NOT_ATTEMPTED,
    effective_attempt_state as _wikidata_attempt_state,
)

TARGET_STRATEGY_VERSION = "home-film-semantic-target@1"
SEMANTIC_PROFILE_VERSION = "semantic-only@1"

FROZEN_TARGET_COUNT = 47625
FROZEN_TARGET_MOVIE_COUNT = 43754
FROZEN_TARGET_TVMOVIE_COUNT = 3871
FROZEN_TARGET_SHA256 = "c6a21d5bf7d2ebde5be56599c7c5970979e5ef43151c91ac4e273d7e040abf55"

TMDB_UNATTEMPTED = "unattempted"
TMDB_ATTEMPTED_NO_MATCH = "attempted_no_match"
TMDB_MATCHED = "matched"


class TargetIdentityMismatchError(Exception):
    """Raised by `verify_target_identity` when a live-discovered target
    doesn't match the expected target snapshot — fail closed before any
    planned network access or mutation."""


class UnknownTargetSnapshotError(Exception):
    """Raised by `get_target_snapshot` for a version id not present in
    `TARGET_SNAPSHOT_HISTORY` — fail closed rather than silently treating
    an unrecognized snapshot reference as "current"."""


# ── Target snapshot lifecycle (R4-2C.3A.3C.3D design, this batch's impl) ──
#
# A TargetSnapshot is an execution-job authorization boundary, not a claim
# about permanent product truth (R4-2C.3A.3C.3D §L audit finding). Cutting
# a new one is always a deliberate append to TARGET_SNAPSHOT_HISTORY, never
# a mutation of an existing entry — so old pilot manifests keep resolving
# against the exact snapshot they were authorized under, even after a
# later generation moves CURRENT_TARGET_SNAPSHOT forward.


@dataclass(frozen=True)
class TargetSnapshot:
    version: str
    count: int
    movie_count: int
    tvmovie_count: int
    sha256: str
    profile_version: str


# The R4-2C.3A.2C snapshot that authorized the R4-2C.3A.3C.3A production
# pilot. Wraps the original FROZEN_TARGET_* constants verbatim — this
# refactor changes no behavior for the existing pilot generation.
_HISTORICAL_TARGET_SNAPSHOT = TargetSnapshot(
    version="R4-2C.3A.2C",
    count=FROZEN_TARGET_COUNT,
    movie_count=FROZEN_TARGET_MOVIE_COUNT,
    tvmovie_count=FROZEN_TARGET_TVMOVIE_COUNT,
    sha256=FROZEN_TARGET_SHA256,
    profile_version=SEMANTIC_PROFILE_VERSION,
)

# The next generation, cut after the production semantic-facet policy
# transition (removing Wikidata Q18450913's Family mapping and excluding
# TV Movie from effective projection — commit e6d817b). Values taken
# EXACTLY from the real post-transition production `discover_semantic_target()`
# result, never forced from clone-simulation evidence — the clone
# predictions (R4-2C.3A.3C.3B/3C/3D) happened to match exactly (same
# SHA), which is corroborating evidence, not the source of these numbers.
# Net -2 vs the historical snapshot: tt0384576 (Süperseks) and
# tt1145852 (Daniel's Daughter) — both explained by the pre-existing
# Romance-window churn mechanism (R4-2C.3A.3C.3C §L), unrelated to this
# transition's own two policy changes.
_SEMANTIC_PROJECTION_V2_TARGET_SNAPSHOT = TargetSnapshot(
    version="semantic-projection@2",
    count=47623,
    movie_count=43753,
    tvmovie_count=3870,
    sha256="9d0a9fa157f8e89887c8333362a10406d0dede2351e578a2ee24b1ab9a9e5fa6",
    profile_version=SEMANTIC_PROFILE_VERSION,
)

# Append-only — the historical snapshot is preserved verbatim so the
# already-executed R4-2C.3A.3C.3A pilot's manifest keeps resolving
# against exactly the snapshot it was authorized under (see
# `_manifest_from_dict`'s target_sha256 backfill). CURRENT_TARGET_SNAPSHOT
# is the newest entry; future generations append, never mutate history.
TARGET_SNAPSHOT_HISTORY: tuple[TargetSnapshot, ...] = (
    _HISTORICAL_TARGET_SNAPSHOT,
    _SEMANTIC_PROJECTION_V2_TARGET_SNAPSHOT,
)
CURRENT_TARGET_SNAPSHOT: TargetSnapshot = TARGET_SNAPSHOT_HISTORY[-1]


def get_target_snapshot(version: str) -> TargetSnapshot:
    """Look up a snapshot by its version id. Fails closed (never returns
    "current" as a silent fallback) for an unrecognized version."""
    for snapshot in TARGET_SNAPSHOT_HISTORY:
        if snapshot.version == version:
            return snapshot
    raise UnknownTargetSnapshotError(f"unknown target snapshot version: {version!r}")


def _target_snapshot_for_sha256(sha256: str) -> TargetSnapshot | None:
    """Best-effort reverse lookup used only to backfill
    `target_snapshot_version` when loading a legacy manifest that
    predates the field — never used for authorization decisions."""
    for snapshot in TARGET_SNAPSHOT_HISTORY:
        if snapshot.sha256 == sha256:
            return snapshot
    return None


# ── Target discovery ─────────────────────────────────────────


@dataclass(frozen=True)
class SemanticTarget:
    tconsts: tuple[str, ...]
    count: int
    movie_count: int
    tvmovie_count: int
    sha256: str

    def matches(self, snapshot: TargetSnapshot) -> bool:
        return (
            self.count == snapshot.count
            and self.movie_count == snapshot.movie_count
            and self.tvmovie_count == snapshot.tvmovie_count
            and self.sha256 == snapshot.sha256
        )

    def matches_frozen(self) -> bool:
        """Back-compat shim — equivalent to `matches(CURRENT_TARGET_SNAPSHOT)`."""
        return self.matches(CURRENT_TARGET_SNAPSHOT)


def discover_semantic_target(conn: sqlite3.Connection) -> SemanticTarget:
    """Deterministic, read-only, bounded-memory recomputation of the
    frozen Home film-scoped semantic universe: the union, across every
    valid movie/tvMovie watched anchor, of the deterministic
    (`numVotes DESC, tconst ASC`) top-10,000 pre-`random.sample` slice
    at `limit=5000` — exactly what Home's Same Vibe section (the
    committed `limit=5000` call site) can structurally surface. Never a
    hard-coded tconst list.

    Mirrors `recommender._find_unwatched_candidates`'s main-path SQL
    and `recommender._filter_to_film_types`'s anchor restriction
    exactly, by construction — but is a genuinely separate
    implementation (this module must stay reusable as a read-only
    planning tool independent of the live recommender's internals).
    `tests/test_semantic_enrich.py::TestNoDriftFromRecommender` proves
    equivalence against the real committed function for a real sample,
    so the two cannot silently drift apart undetected."""
    from recommender import _FILM_TYPES

    type_placeholders = ",".join("?" * len(_FILM_TYPES))
    anchor_rows = conn.execute(
        f"SELECT tconst FROM titles WHERE isWatched = 1 AND titleType IN ({type_placeholders})",
        _FILM_TYPES,
    ).fetchall()

    anchors: list[str] = []
    for row in anchor_rows:
        tconst = row[0]
        has_genre = conn.execute(
            "SELECT 1 FROM title_genres WHERE tconst = ? LIMIT 1", (tconst,)
        ).fetchone()
        if has_genre:
            anchors.append(tconst)

    union: set[str] = set()
    fetch_n = 10000  # limit=5000 * 2, matching Same Vibe's real call site
    for anchor in anchors:
        query_genres = [
            g[0] for g in conn.execute(
                "SELECT genre FROM title_genres WHERE tconst = ?", (anchor,)
            ).fetchall()
        ]
        if not query_genres:
            continue
        genre_clauses = " OR ".join(
            "EXISTS (SELECT 1 FROM title_genres tg WHERE tg.tconst = t.tconst AND tg.genre = ?)"
            for _ in query_genres
        )
        rows = conn.execute(
            f"""
            SELECT t.tconst
            FROM titles t
            JOIN ratings r ON r.tconst = t.tconst
            JOIN title_features tf ON tf.tconst = t.tconst
            WHERE t.isWatched = 0
              AND t.tconst != ?
              AND t.titleType IN ({type_placeholders})
              AND ({genre_clauses})
              AND r.averageRating >= 5.0
              AND r.numVotes >= 500
            ORDER BY r.numVotes DESC, t.tconst ASC
            LIMIT ?
            """,
            [anchor, *_FILM_TYPES, *query_genres, fetch_n],
        ).fetchall()
        union.update(r[0] for r in rows)

    ttype: dict[str, str] = {}
    if union:
        union_placeholders = ",".join("?" * len(union))
        for row in conn.execute(
            f"SELECT tconst, titleType FROM titles WHERE tconst IN ({union_placeholders})",
            list(union),
        ).fetchall():
            ttype[row[0]] = row[1]

    movie_count = sum(1 for t in union if ttype.get(t) == "movie")
    tvmovie_count = sum(1 for t in union if ttype.get(t) == "tvMovie")
    sorted_tconsts = tuple(sorted(union))
    sha256 = hashlib.sha256("\n".join(sorted_tconsts).encode()).hexdigest()

    return SemanticTarget(
        tconsts=sorted_tconsts,
        count=len(union),
        movie_count=movie_count,
        tvmovie_count=tvmovie_count,
        sha256=sha256,
    )


def verify_target_identity(
    target: SemanticTarget, snapshot: TargetSnapshot | None = None,
) -> None:
    """Fail closed: raises `TargetIdentityMismatchError` if `target`
    doesn't match `snapshot` (defaults to the current snapshot, resolved
    dynamically — not bound at function-definition time — so tests can
    monkeypatch `CURRENT_TARGET_SNAPSHOT` the same way earlier tests
    monkeypatched the bare `FROZEN_TARGET_*` constants). Call before any
    planned network access — never silently proceed against a drifted
    target."""
    if snapshot is None:
        snapshot = CURRENT_TARGET_SNAPSHOT
    if not target.matches(snapshot):
        raise TargetIdentityMismatchError(
            f"live target (count={target.count}, movie={target.movie_count}, "
            f"tvMovie={target.tvmovie_count}, sha256={target.sha256}) does not "
            f"match target snapshot {snapshot.version!r} (count={snapshot.count}, "
            f"movie={snapshot.movie_count}, tvMovie={snapshot.tvmovie_count}, "
            f"sha256={snapshot.sha256})"
        )


# ── TMDB attempt state ───────────────────────────────────────


def tmdb_attempt_state(conn: sqlite3.Connection, tconst: str) -> str:
    """Read-only. Reuses `title_enrichment`'s existing durable
    semantics (R4-2C.3A.2C §P) — no new table needed for TMDB."""
    row = conn.execute(
        "SELECT tmdb_id FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if row is None:
        return TMDB_UNATTEMPTED
    return TMDB_MATCHED if row[0] is not None else TMDB_ATTEMPTED_NO_MATCH


# ── Independent semantic coverage dimensions ─────────────────


@dataclass(frozen=True)
class SemanticCoverage:
    tmdb_state: str
    overview: bool
    tagline: bool
    keywords: bool
    country: bool
    original_language: bool
    wikidata_id: bool
    wikidata_genres_state: str


def semantic_coverage(conn: sqlite3.Connection, tconst: str) -> SemanticCoverage:
    """Independent absent/present dimensions — never collapsed into one
    misleading PARTIAL/COMPLETE flag. A title with an overview but no
    tagline, or keywords but no Wikidata genres, is a legitimate,
    complete outcome, not a failed job."""
    row = conn.execute(
        "SELECT tmdb_id, overview, tagline, origin_country, original_language, wikidata_id "
        "FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if row is None:
        overview = tagline = country = original_language = wikidata_id_present = False
    else:
        overview = bool(row["overview"])
        tagline = bool(row["tagline"])
        country = row["origin_country"] is not None
        original_language = bool(row["original_language"])
        wikidata_id_present = row["wikidata_id"] is not None

    has_keywords = conn.execute(
        "SELECT 1 FROM title_keywords WHERE tconst = ? LIMIT 1", (tconst,)
    ).fetchone() is not None

    return SemanticCoverage(
        tmdb_state=tmdb_attempt_state(conn, tconst),
        overview=overview,
        tagline=tagline,
        keywords=has_keywords,
        country=country,
        original_language=original_language,
        wikidata_id=wikidata_id_present,
        wikidata_genres_state=_wikidata_attempt_state(conn, tconst),
    )


# ── One-title planner ────────────────────────────────────────


@dataclass(frozen=True)
class TitlePlan:
    tconst: str
    tmdb_state: str
    needs_tmdb_attempt: bool
    wikidata_state: str
    needs_wikidata_attempt: bool
    planned_operations: tuple[str, ...]


def plan_title(
    conn: sqlite3.Connection,
    tconst: str,
    *,
    retry_tmdb_no_match: bool = False,
    retry_wikidata_failed: bool = False,
) -> TitlePlan:
    """Pure, read-only: no network, no writes. Default retry policy —
    TMDB `attempted_no_match` and Wikidata `FAILED` are both SKIPPED
    unless the caller explicitly opts in, so a resumed job never
    re-hammers the same durable failure forever."""
    tmdb_state = tmdb_attempt_state(conn, tconst)
    needs_tmdb = tmdb_state == TMDB_UNATTEMPTED or (
        tmdb_state == TMDB_ATTEMPTED_NO_MATCH and retry_tmdb_no_match
    )

    wikidata_state = _wikidata_attempt_state(conn, tconst)
    wikidata_id_present = False
    if tmdb_state == TMDB_MATCHED:
        row = conn.execute(
            "SELECT wikidata_id FROM title_enrichment WHERE tconst = ?", (tconst,)
        ).fetchone()
        wikidata_id_present = bool(row and row[0])

    if not wikidata_id_present:
        needs_wikidata = False  # blocked: no wikidata_id available yet
    elif wikidata_state == WD_NOT_ATTEMPTED:
        needs_wikidata = True
    elif wikidata_state == WD_FAILED and retry_wikidata_failed:
        needs_wikidata = True
    else:
        needs_wikidata = False  # success (with or without genres): skip

    operations = []
    if needs_tmdb:
        operations.append("tmdb_semantic_detail")
    if needs_wikidata:
        operations.append("wikidata_genres")

    return TitlePlan(
        tconst=tconst,
        tmdb_state=tmdb_state,
        needs_tmdb_attempt=needs_tmdb,
        wikidata_state=wikidata_state,
        needs_wikidata_attempt=needs_wikidata,
        planned_operations=tuple(operations),
    )


# ── Batch planner ────────────────────────────────────────────


@dataclass(frozen=True)
class BatchPlan:
    target: SemanticTarget
    total: int
    tmdb_unattempted: int
    tmdb_attempted_no_match: int
    tmdb_matched: int
    needs_tmdb: int
    needs_wikidata: int
    skipped_tmdb_no_match: int
    skipped_wikidata_failed: int
    already_covered: int
    titles: tuple[TitlePlan, ...]


def plan_batch(
    conn: sqlite3.Connection,
    target: SemanticTarget,
    *,
    max_titles: int | None = None,
    retry_tmdb_no_match: bool = False,
    retry_wikidata_failed: bool = False,
) -> BatchPlan:
    """Read-only, no network. Plans over `target.tconsts` (already
    sorted/deterministic), optionally truncated to `max_titles`."""
    tconsts = target.tconsts[:max_titles] if max_titles is not None else target.tconsts
    titles = tuple(
        plan_title(
            conn, t,
            retry_tmdb_no_match=retry_tmdb_no_match,
            retry_wikidata_failed=retry_wikidata_failed,
        )
        for t in tconsts
    )

    return BatchPlan(
        target=target,
        total=len(titles),
        tmdb_unattempted=sum(1 for p in titles if p.tmdb_state == TMDB_UNATTEMPTED),
        tmdb_attempted_no_match=sum(1 for p in titles if p.tmdb_state == TMDB_ATTEMPTED_NO_MATCH),
        tmdb_matched=sum(1 for p in titles if p.tmdb_state == TMDB_MATCHED),
        needs_tmdb=sum(1 for p in titles if p.needs_tmdb_attempt),
        needs_wikidata=sum(1 for p in titles if p.needs_wikidata_attempt),
        skipped_tmdb_no_match=sum(
            1 for p in titles if p.tmdb_state == TMDB_ATTEMPTED_NO_MATCH and not p.needs_tmdb_attempt
        ),
        skipped_wikidata_failed=sum(
            1 for p in titles if p.wikidata_state == WD_FAILED and not p.needs_wikidata_attempt
        ),
        already_covered=sum(
            1 for p in titles if not p.needs_tmdb_attempt and not p.needs_wikidata_attempt
        ),
        titles=titles,
    )


# ── Pilot selection ──────────────────────────────────────────

# 5 vote bands the pilot allocates across (R4-2C.3A.3B FINAL CORRECTION
# §9-11) — inclusive (lo, hi); hi=None means open-ended. Every title in
# the frozen target has numVotes >= 500 (the target's own vote floor),
# so these fully partition it — no title falls outside all five.
_VOTE_BANDS: tuple[tuple[str, int, int | None], ...] = (
    ("500-999", 500, 999),
    ("1k-1999", 1000, 1999),
    ("2k-9999", 2000, 9999),
    ("10k-49999", 10000, 49999),
    ("50k+", 50000, None),
)

_MIN_TVMOVIE_QUOTA = 5
_MAX_MATCHED_CONTROLS = 2

# Broad diagnostic eras (R4-2C.3A.3B FINAL CLOSURE §8-11) — pilot-only
# buckets used to guarantee old/middle/new catalog coverage. Not a
# recommendation/model feature and not claimed as a canonical era
# taxonomy; inclusive (lo, hi), None = open-ended.
_ERAS: tuple[tuple[str, int | None, int | None], ...] = (
    ("PRE-1950", None, 1949),
    ("1950-1979", 1950, 1979),
    ("1980-1999", 1980, 1999),
    ("2000-2009", 2000, 2009),
    ("2010-2019", 2010, 2019),
    ("2020+", 2020, None),
)


def _vote_band(votes: int) -> str:
    for label, lo, hi in _VOTE_BANDS:
        if votes >= lo and (hi is None or votes <= hi):
            return label
    return _VOTE_BANDS[0][0]


def _era(start_year: int | None) -> str | None:
    if start_year is None:
        return None
    for label, lo, hi in _ERAS:
        if (lo is None or start_year >= lo) and (hi is None or start_year <= hi):
            return label
    return None


@dataclass(frozen=True)
class PilotSelection:
    """R4-2C.3A.3B FINAL CORRECTION §9-14: pilot composition report.

    `tconsts` is the full deterministic pilot (matched controls first,
    then network-attempt titles) — kept for simple "just the ids" use
    (e.g. printing, or a future write-mode CLI iterating over it).
    The other fields exist so a caller can report matched controls,
    tvMovie coverage, and vote-band/decade diversity SEPARATELY rather
    than folding them into one undifferentiated list, per the
    correction's explicit requirement.
    """

    tconsts: tuple[str, ...]
    network_attempt_tconsts: tuple[str, ...]
    matched_control_tconsts: tuple[str, ...]
    movie_count: int
    tvmovie_count: int
    unattempted_tvmovie_count: int
    vote_band_counts: dict[str, int]
    decade_counts: dict[int | None, int]
    era_counts: dict[str, int]


def _decade(start_year: int | None) -> int | None:
    return (start_year // 10 * 10) if start_year else None


def _decade_diverse_pick(rows: list, n: int, rng) -> list:
    """Deterministically pick up to `n` rows from `rows`, round-robin
    across decades (via a seeded per-decade cursor, same rotation
    scheme as the previous stratified selector) so a band's picks
    aren't dominated by whichever decade happens to sort first — a
    natural, population-weighted spread rather than one row per decade
    regardless of how many titles that decade actually has."""
    if n <= 0 or not rows:
        return []
    by_decade: dict[int | None, list] = {}
    for r in rows:
        by_decade.setdefault(_decade(r["startYear"]), []).append(r)
    for bucket in by_decade.values():
        bucket.sort(key=lambda r: r["tconst"])
    decades = sorted(by_decade.keys(), key=lambda d: (d is None, d))
    cursors = {d: rng.randrange(len(by_decade[d])) for d in decades}
    picked: list = []
    picked_ids: set[str] = set()
    exhausted: set[int | None] = set()
    while len(picked) < n and len(exhausted) < len(decades):
        progressed = False
        for d in decades:
            if len(picked) >= n:
                break
            if d in exhausted:
                continue
            bucket = by_decade[d]
            candidate = bucket[cursors[d] % len(bucket)]
            cursors[d] += 1
            if candidate["tconst"] not in picked_ids:
                picked.append(candidate)
                picked_ids.add(candidate["tconst"])
                progressed = True
            if cursors[d] >= len(bucket) * 2:
                exhausted.add(d)
        if not progressed and len(exhausted) >= len(decades):
            break
    return picked


def _allocate_band_slots(n: int, population_counts: dict[str, int]) -> dict[str, int]:
    """Largest-remainder allocation of `n` pilot slots across the 5
    vote bands, proportional to `population_counts` — the bands'
    actual sizes within the live target (`matching the frozen target's
    real distribution` per the correction, computed from the target
    passed in rather than a hardcoded snapshot so it can never drift
    out of sync with it). Once `n` is large enough to give every
    nonempty band at least one slot, a strict-proportional rounding
    that would zero out the thinnest band (50k+) is corrected by
    borrowing one slot from the currently-largest band — the "small
    deliberate edge-band oversampling" the correction calls for."""
    labels = [label for label, _, _ in _VOTE_BANDS]
    if n <= 0:
        return {label: 0 for label in labels}
    total_population = sum(population_counts.get(label, 0) for label in labels)
    if total_population == 0:
        return {label: 0 for label in labels}

    raw = {
        label: n * population_counts.get(label, 0) / total_population
        for label in labels
    }
    base = {label: int(raw[label]) for label in labels}
    remainder = n - sum(base.values())
    fracs_desc = sorted(labels, key=lambda l: (-(raw[l] - base[l]), labels.index(l)))
    i = 0
    while remainder > 0:
        base[fracs_desc[i % len(labels)]] += 1
        remainder -= 1
        i += 1

    nonempty_labels = [label for label in labels if population_counts.get(label, 0) > 0]
    if n >= len(nonempty_labels):
        for label in nonempty_labels:
            if base[label] == 0:
                donor = max(nonempty_labels, key=lambda l: base[l])
                if base[donor] > 1:
                    base[donor] -= 1
                    base[label] += 1
    return base


def _repair_era_coverage(
    selected_rows: list, unattempted_pool: list, *, tvmovie_quota: int,
) -> list:
    """R4-2C.3A.3B FINAL CLOSURE §8-11: guarantee every ERA that's
    actually present in `unattempted_pool` is represented at least once
    in `selected_rows` — the type/vote/decade-balanced selection built
    so far can (and in production did) end up entirely pre-1990 simply
    because `_decade_diverse_pick`'s round-robin, given a small
    per-band slot budget against a much wider decade span, always
    finishes its budget while still on the earliest decades it visits
    first (ascending order) — never a real "no modern titles exist"
    condition.

    Deliberately simple, not an optimizer: for each missing era, in
    era order, pick the single highest-vote unselected candidate from
    that era and swap it in for the most "safely overrepresented"
    current selection — the pick from whichever vote band currently
    holds the most selections (ties broken toward the lowest-vote,
    then highest-tconst pick within it), skipping any candidate whose
    removal would either zero out its vote band's representation or
    drop the tvMovie count below `tvmovie_quota`. If no safe eviction
    exists, that era is left unfilled rather than breaking an
    already-guaranteed invariant — total size, matched-control count
    (untouched — controls aren't part of `selected_rows`), the tvMovie
    floor, and every nonempty vote band's representation all survive
    this pass unconditionally by construction.
    """
    selected_rows = list(selected_rows)
    selected_ids = {r["tconst"] for r in selected_rows}

    available_eras = {
        era for era in (_era(r["startYear"]) for r in unattempted_pool) if era is not None
    }

    for era_label, _, _ in _ERAS:
        if era_label not in available_eras:
            continue
        if any(_era(r["startYear"]) == era_label for r in selected_rows):
            continue

        newcomer_candidates = sorted(
            (
                r for r in unattempted_pool
                if _era(r["startYear"]) == era_label and r["tconst"] not in selected_ids
            ),
            key=lambda r: (-r["numVotes"], r["tconst"]),
        )
        if not newcomer_candidates:
            continue
        newcomer = newcomer_candidates[0]

        band_counts: dict[str, int] = {}
        tvmovie_count = 0
        for r in selected_rows:
            band_counts[_vote_band(r["numVotes"])] = (
                band_counts.get(_vote_band(r["numVotes"]), 0) + 1
            )
            if r["titleType"] == "tvMovie":
                tvmovie_count += 1

        def _safe_to_evict(r) -> bool:
            if band_counts[_vote_band(r["numVotes"])] <= 1:
                return False
            if r["titleType"] == "tvMovie" and tvmovie_count <= tvmovie_quota:
                return False
            return True

        evict_candidates = sorted(
            (r for r in selected_rows if _safe_to_evict(r)),
            key=lambda r: (-band_counts[_vote_band(r["numVotes"])], r["numVotes"], r["tconst"]),
        )
        if not evict_candidates:
            continue

        evicted = evict_candidates[0]
        selected_rows.remove(evicted)
        selected_ids.discard(evicted["tconst"])
        selected_rows.append(newcomer)
        selected_ids.add(newcomer["tconst"])

    return selected_rows


def select_pilot(
    conn: sqlite3.Connection,
    target: SemanticTarget,
    *,
    size: int = 30,
    seed: int = 42,
    tvmovie_quota: int = _MIN_TVMOVIE_QUOTA,
    max_matched_controls: int = _MAX_MATCHED_CONTROLS,
) -> PilotSelection:
    """Deterministic pilot selection over `target.tconsts`, structured
    per R4-2C.3A.3B's FINAL CORRECTION:

    1. Up to `max_matched_controls` already-TMDB-matched titles are
       included as controls (exercising the "already covered, skip"
       path), reported SEPARATELY via `matched_control_tconsts`.
    2. `tvmovie_quota` unattempted tvMovie titles are reserved next —
       oversampled deliberately (not proportional to tvMovie's ~8% of
       the target) because 3,871 tvMovie titles is a small enough
       population that proportional sampling alone would round to 0-1
       in a default 30-title pilot, too thin to meaningfully validate
       that population's TMDB match behavior.
    3. Remaining slots are allocated across the 5 vote bands
       proportional to each band's real share of `target.tconsts`
       (not the unattempted-only subset, so allocation reflects the
       target's actual composition even as titles get worked through)
       via `_allocate_band_slots`, then filled within each band with a
       decade-diverse pick so no single decade dominates.
    4. Any shortfall from an under-populated band (small pilots, or a
       target with an unusually thin band) is redistributed to bands
       with unused candidates, largest population first — deterministic,
       no silent under-fill when the target could still supply `size`.
    5. An era-coverage repair pass (`_repair_era_coverage`) then swaps
       in a representative for any of the 6 broad diagnostic eras
       (PRE-1950 / 1950-1979 / 1980-1999 / 2000-2009 / 2010-2019 /
       2020+) still missing, when the target actually has candidates
       there — without it, step 3's decade-diverse pick can (and in
       production did) end up entirely pre-1990: a small per-band slot
       budget against a much wider decade span exhausts itself on the
       earliest decades it visits first. Never touches matched
       controls, never breaks the tvMovie floor or vote-band coverage
       already established (see that function's docstring).

    Only titles with TMDB_UNATTEMPTED state are pulled into the tvMovie
    quota or vote-band allocation — this pilot exercises the default
    (non-retry) attempt path; `attempted_no_match`/`FAILED` retries are
    a separate, explicit opt-in (`--retry-tmdb-no-match` /
    `--retry-wikidata-failed`) and are intentionally out of scope here.

    Fully reproducible: sorted candidate pools, a fixed `seed`, no
    wall-clock or DB-iteration-order dependency.
    """
    import random as _random

    tconsts = target.tconsts
    if not tconsts:
        return PilotSelection((), (), (), 0, 0, 0, {}, {}, {})

    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"""SELECT t.tconst AS tconst, t.titleType AS titleType, r.numVotes AS numVotes,
                   t.startYear AS startYear,
                   CASE WHEN te.tconst IS NULL THEN ?
                        WHEN te.tmdb_id IS NULL THEN ?
                        ELSE ? END AS tmdb_state
            FROM titles t
            JOIN ratings r ON r.tconst = t.tconst
            LEFT JOIN title_enrichment te ON te.tconst = t.tconst
            WHERE t.tconst IN ({placeholders})""",
        (TMDB_UNATTEMPTED, TMDB_ATTEMPTED_NO_MATCH, TMDB_MATCHED, *tconsts),
    ).fetchall()

    unattempted = [r for r in rows if r["tmdb_state"] == TMDB_UNATTEMPTED]
    matched_pool = sorted(r["tconst"] for r in rows if r["tmdb_state"] == TMDB_MATCHED)

    controls = tuple(matched_pool[: max(0, min(max_matched_controls, len(matched_pool)))])
    remaining_size = max(0, size - len(controls))

    rng = _random.Random(seed)

    tvmovie_pool = [r for r in unattempted if r["titleType"] == "tvMovie"]
    tvmovie_take = _decade_diverse_pick(
        tvmovie_pool, min(tvmovie_quota, remaining_size, len(tvmovie_pool)), rng
    )
    tvmovie_ids = {r["tconst"] for r in tvmovie_take}

    band_population = {label: 0 for label, _, _ in _VOTE_BANDS}
    for r in rows:
        band_population[_vote_band(r["numVotes"])] += 1

    band_pool_remaining = [r for r in unattempted if r["tconst"] not in tvmovie_ids]
    slots_for_bands = remaining_size - len(tvmovie_take)
    band_allocation = _allocate_band_slots(slots_for_bands, band_population)

    band_selected: list = []
    for label, _, _ in _VOTE_BANDS:
        n = band_allocation.get(label, 0)
        band_rows = [r for r in band_pool_remaining if _vote_band(r["numVotes"]) == label]
        band_selected.extend(_decade_diverse_pick(band_rows, n, rng))

    selected_ids = tvmovie_ids | {r["tconst"] for r in band_selected}
    shortfall = slots_for_bands - len(band_selected)
    if shortfall > 0:
        leftover = [r for r in band_pool_remaining if r["tconst"] not in selected_ids]
        leftover.sort(key=lambda r: (-r["numVotes"], r["tconst"]))
        for r in leftover[:shortfall]:
            band_selected.append(r)
            selected_ids.add(r["tconst"])

    network_rows = tvmovie_take + band_selected
    network_rows = _repair_era_coverage(network_rows, unattempted, tvmovie_quota=tvmovie_quota)
    network_attempt = tuple(sorted({r["tconst"] for r in network_rows}))

    full_tconsts = controls + network_attempt

    row_by_tconst = {r["tconst"]: r for r in rows}
    vote_band_counts: dict[str, int] = {}
    decade_counts: dict[int | None, int] = {}
    era_counts: dict[str, int] = {}
    movie_count = 0
    tvmovie_count = 0
    unattempted_tvmovie_count = 0
    for t in full_tconsts:
        r = row_by_tconst[t]
        vote_band_counts[_vote_band(r["numVotes"])] = (
            vote_band_counts.get(_vote_band(r["numVotes"]), 0) + 1
        )
        decade_counts[_decade(r["startYear"])] = decade_counts.get(_decade(r["startYear"]), 0) + 1
        era = _era(r["startYear"])
        if era is not None:
            era_counts[era] = era_counts.get(era, 0) + 1
        if r["titleType"] == "tvMovie":
            tvmovie_count += 1
            if t in network_attempt:
                unattempted_tvmovie_count += 1
        else:
            movie_count += 1

    return PilotSelection(
        tconsts=full_tconsts,
        network_attempt_tconsts=network_attempt,
        matched_control_tconsts=controls,
        movie_count=movie_count,
        tvmovie_count=tvmovie_count,
        unattempted_tvmovie_count=unattempted_tvmovie_count,
        vote_band_counts=vote_band_counts,
        decade_counts=decade_counts,
        era_counts=era_counts,
    )


# ── Production preflight contract ────────────────────────────


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    reasons: tuple[str, ...]


def _external_pids_from_lsof_output(lsof_stdout: str, own_pid: int) -> set[int]:
    """Parse `lsof -Fp <path>...` machine-readable output (one `p<PID>`
    line per matching open file) and return every PID other than
    `own_pid` — the current process's own read connection is expected
    and not a conflict; a stale/external process holding a handle is
    (the R3-2C stale-reader incident, `docs/CONTROLLER_HANDOFF.md` §7.E,
    is exactly what this check exists to catch). Pure/testable without
    a real lsof binary."""
    pids: set[int] = set()
    for line in lsof_stdout.splitlines():
        line = line.strip()
        if line.startswith("p"):
            try:
                pids.add(int(line[1:]))
            except ValueError:
                continue
    pids.discard(own_pid)
    return pids


def _external_db_handle_reasons(db_path: str) -> list[str]:
    """Shared by `production_preflight` and `execute_pilot_preflight` —
    extracted verbatim (R4-2C.3A.3C.2A), same lsof-based self-vs-external
    PID detection, same reason-string wording."""
    import os
    import subprocess

    reasons: list[str] = []
    try:
        result = subprocess.run(
            ["lsof", "-Fp", db_path, f"{db_path}-wal", f"{db_path}-shm"],
            capture_output=True, text=True, timeout=10,
        )
        external_pids = _external_pids_from_lsof_output(result.stdout, os.getpid())
        if external_pids:
            reasons.append(
                f"external DB handles detected via lsof (PIDs: {sorted(external_pids)}) — refusing to proceed"
            )
    except (OSError, subprocess.SubprocessError) as exc:
        reasons.append(f"could not verify DB handle state: {exc}")
    return reasons


def _disk_space_reasons(db_path: str) -> list[str]:
    """Shared by `production_preflight` and `execute_pilot_preflight` —
    extracted verbatim (R4-2C.3A.3C.2A)."""
    import os

    reasons: list[str] = []
    try:
        directory = os.path.dirname(os.path.abspath(db_path)) or "."
        stat = os.statvfs(directory)
        free_bytes = stat.f_bavail * stat.f_frsize
        min_free_bytes = 5 * 1024**3
        if free_bytes < min_free_bytes:
            reasons.append(f"low disk space: {free_bytes} bytes free (minimum {min_free_bytes})")
    except OSError as exc:
        reasons.append(f"could not check disk space: {exc}")
    return reasons


def production_preflight(
    conn: sqlite3.Connection, db_path: str, target: SemanticTarget,
    *, snapshot: TargetSnapshot | None = None,
) -> PreflightResult:
    """Fail-closed checks a future write-mode CLI run must pass before
    its first mutation. Read-only / non-destructive throughout — never
    kills a process, never removes a handle, only reports refusal
    reasons for a human/caller to act on."""
    if snapshot is None:
        snapshot = CURRENT_TARGET_SNAPSHOT
    reasons: list[str] = []

    if not target.matches(snapshot):
        reasons.append(f"target identity does not match target snapshot {snapshot.version!r}")

    reasons.extend(_external_db_handle_reasons(db_path))

    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    schema_version = row[0] if row else None
    if schema_version != 6:
        reasons.append(f"unexpected schema_version: {schema_version!r} (expected 6)")

    reasons.extend(_disk_space_reasons(db_path))

    return PreflightResult(ok=not reasons, reasons=tuple(reasons))


# ── Pilot execution plan (identity-gated, no rediscovery at run time) ─


@dataclass(frozen=True)
class PilotExecutionPlan:
    """R4-2C.3A.3C.2A FINAL CORRECTION: a frozen, hash-identified
    execution plan. `execute_pilot` consumes exactly this — it never
    rediscovers the target or reselects the pilot itself mid-run.

    Two distinct hashes, not one, per the correction's explicit
    requirement:
      `pilot_identity_sha256` — the FULL authorization token. Covers
          every selected title's tconst AND its role (control vs.
          network_attempt) plus the full selection config. This is
          what a write-mode invocation must be handed explicitly
          (`--expected-pilot-sha`) — it changes if a control
          disappears, changes role, or is replaced by another matched
          title, even when the 28 network-attempt titles are
          byte-identical. This is the only value that should ever gate
          `--execute-pilot`.
      `network_attempt_sha256` — an operational/audit-only hash over
          just the ordered network-attempt tconsts (the titles that may
          actually generate a source request). NOT a substitute
          authorization token; it exists so an operator can see "did
          the set of titles a real request will hit change" separately
          from "did the pilot's full authorized composition change."
    """

    target_count: int
    target_movie_count: int
    target_tvmovie_count: int
    target_sha256: str
    pilot_tconsts: tuple[str, ...]
    network_attempt_tconsts: tuple[str, ...]
    matched_control_tconsts: tuple[str, ...]
    pilot_identity_sha256: str
    network_attempt_sha256: str
    profile_version: str
    pilot_config: dict
    # Additive (R4-2C.3A.3C.3D/closure): which TargetSnapshot this plan's
    # target fields were validated against. Defaults to "current" so
    # every pre-existing keyword-argument construction site (tests,
    # scratch scripts) keeps working byte-identically without needing to
    # know this field exists.
    target_snapshot_version: str = CURRENT_TARGET_SNAPSHOT.version


def _canonical_pilot_membership(pilot: PilotSelection) -> str:
    """Explicit role-tagged serialization of the full pilot selection —
    the same tconst appearing under a different role (a control
    silently replaced by / swapped with a network-attempt pick)
    produces a different string, and therefore a different identity
    hash, even if the raw 30-tconst SET were otherwise unchanged.
    Order-sensitive (no sorting here beyond what `PilotSelection`
    itself already guarantees deterministically) — a reordering of
    either role's tuple changes the hash too."""
    parts = [f"control:{t}" for t in pilot.matched_control_tconsts]
    parts += [f"network_attempt:{t}" for t in pilot.network_attempt_tconsts]
    return "|".join(parts)


def _pilot_identity_payload(
    *, profile_version: str, target_sha256: str, size: int, seed: int,
    tvmovie_quota: int, max_matched_controls: int, membership_str: str,
) -> str:
    """R4-2C.3A.3C.2B: the single canonical payload construction shared
    by both the live-selection path (`_pilot_identity_sha256`) and the
    manifest-file path (`_pilot_identity_sha256_from_manifest`) — the
    manifest is a carrier of this identity contract, not a second,
    parallel algorithm that could quietly drift from it."""
    return "|".join([
        profile_version,
        target_sha256,
        f"size={size}",
        f"seed={seed}",
        f"tvmovie_quota={tvmovie_quota}",
        f"max_matched_controls={max_matched_controls}",
        membership_str,
    ])


def _pilot_identity_sha256(
    target: SemanticTarget, pilot: PilotSelection, *,
    size: int, seed: int, tvmovie_quota: int, max_matched_controls: int,
) -> str:
    payload = _pilot_identity_payload(
        profile_version=SEMANTIC_PROFILE_VERSION,
        target_sha256=target.sha256,
        size=size, seed=seed, tvmovie_quota=tvmovie_quota, max_matched_controls=max_matched_controls,
        membership_str=_canonical_pilot_membership(pilot),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _network_attempt_sha256(pilot: PilotSelection) -> str:
    """Audit-only companion hash — see `PilotExecutionPlan`'s docstring
    for why this must never be used as an execute-mode authorization
    token by itself."""
    return hashlib.sha256(",".join(pilot.network_attempt_tconsts).encode()).hexdigest()


def build_pilot_execution_plan(
    conn: sqlite3.Connection, *,
    size: int = 30, seed: int = 42,
    tvmovie_quota: int = _MIN_TVMOVIE_QUOTA,
    max_matched_controls: int = _MAX_MATCHED_CONTROLS,
) -> PilotExecutionPlan:
    """Deterministically (re)derive the exact plan a pilot execution run
    would act on: rediscovers the target, verifies it against the frozen
    snapshot (raises `TargetIdentityMismatchError` on drift — fails
    closed before pilot selection or any network access), then
    reselects the pilot with the exact configured parameters and
    computes both identity hashes. Read-only."""
    target = discover_semantic_target(conn)
    verify_target_identity(target)
    pilot = select_pilot(
        conn, target, size=size, seed=seed,
        tvmovie_quota=tvmovie_quota, max_matched_controls=max_matched_controls,
    )
    identity = _pilot_identity_sha256(
        target, pilot, size=size, seed=seed,
        tvmovie_quota=tvmovie_quota, max_matched_controls=max_matched_controls,
    )
    return PilotExecutionPlan(
        target_count=target.count,
        target_movie_count=target.movie_count,
        target_tvmovie_count=target.tvmovie_count,
        target_sha256=target.sha256,
        target_snapshot_version=CURRENT_TARGET_SNAPSHOT.version,
        pilot_tconsts=pilot.tconsts,
        network_attempt_tconsts=pilot.network_attempt_tconsts,
        matched_control_tconsts=pilot.matched_control_tconsts,
        pilot_identity_sha256=identity,
        network_attempt_sha256=_network_attempt_sha256(pilot),
        profile_version=SEMANTIC_PROFILE_VERSION,
        pilot_config={
            "size": size, "seed": seed,
            "tvmovie_quota": tvmovie_quota,
            "max_matched_controls": max_matched_controls,
        },
    )


# ── Pilot manifest (immutable execution-job definition) ────────
#
# R4-2C.3A.3C.2B: `build_pilot_execution_plan` reselects the pilot from
# CURRENT DB state every time it's called — correct for first-time
# planning, but wrong for resuming a partially-executed pilot, since
# pilot execution itself durably changes the very TMDB/Wikidata state
# `select_pilot` reads to decide membership. A title that moves from
# UNATTEMPTED to MATCHED between two CLI invocations can change which
# titles the reselection would even choose, silently reauthorizing a
# DIFFERENT 30-title job under the same-looking flags. The manifest is
# the fix: a small, versioned, file-based snapshot of the ORIGINAL
# selection (membership + roles + identity hashes), generated once by
# the live selector and then treated as immutable ground truth for
# every subsequent resume — execute mode consumes it instead of ever
# calling `select_pilot` again.

MANIFEST_VERSION = "pilot-manifest@2"
# R4-2C.3A.3C.2B controller correction: @2 makes the loader explicitly
# require manifest.semantic_profile_version == SEMANTIC_PROFILE_VERSION
# (§10) — a pilot-manifest@1 file predates that check and is rejected
# as an unsupported schema version, not silently accepted. Note this
# bump does NOT change pilot_identity_sha256/network_attempt_sha256:
# `manifest_version` (the JSON schema version) was never part of
# `_pilot_identity_payload`'s inputs — only `semantic_profile_version`
# (already present, already hashed as `profile_version`) is.

_MANIFEST_ROLE_CONTROL = "control"
_MANIFEST_ROLE_NETWORK_ATTEMPT = "network_attempt"
_VALID_MANIFEST_ROLES = (_MANIFEST_ROLE_CONTROL, _MANIFEST_ROLE_NETWORK_ATTEMPT)


class PilotManifestError(Exception):
    """Raised by `load_pilot_manifest` on any structural problem, role
    violation, or identity mismatch — always before any network access,
    since manifest loading happens before `execute_pilot` is ever
    reachable in the CLI."""


@dataclass(frozen=True)
class PilotManifestMember:
    tconst: str
    role: str  # "control" | "network_attempt"


@dataclass(frozen=True)
class PilotManifest:
    """The frozen execution-job definition. Not a general job-orchestration
    framework — one local pilot's membership, roles, and identity,
    nothing else. `members` is ordered exactly as `_canonical_pilot_membership`
    expects (controls first, then network-attempt titles, each block in
    its own deterministic order) so `_pilot_identity_sha256_from_manifest`
    reuses the exact same canonical serialization the live-selection path
    already uses — the manifest carries the identity contract, it does
    not define a second one."""

    manifest_version: str
    semantic_profile_version: str
    target_sha256: str
    pilot_size: int
    seed: int
    tvmovie_quota: int
    max_matched_controls: int
    members: tuple[PilotManifestMember, ...]
    pilot_identity_sha256: str
    network_attempt_sha256: str
    # Additive (R4-2C.3A.3C.3D/closure) — see PilotExecutionPlan's field
    # of the same name. Defaults to "current" for the same reason.
    target_snapshot_version: str = CURRENT_TARGET_SNAPSHOT.version

    @property
    def matched_control_tconsts(self) -> tuple[str, ...]:
        return tuple(m.tconst for m in self.members if m.role == _MANIFEST_ROLE_CONTROL)

    @property
    def network_attempt_tconsts(self) -> tuple[str, ...]:
        return tuple(m.tconst for m in self.members if m.role == _MANIFEST_ROLE_NETWORK_ATTEMPT)

    @property
    def pilot_tconsts(self) -> tuple[str, ...]:
        return tuple(m.tconst for m in self.members)


def _canonical_manifest_membership(manifest: PilotManifest) -> str:
    """Mirrors `_canonical_pilot_membership` exactly, over the
    manifest's own already role-ordered `members` tuple."""
    return "|".join(f"{m.role}:{m.tconst}" for m in manifest.members)


def _pilot_identity_sha256_from_manifest(manifest: PilotManifest) -> str:
    payload = _pilot_identity_payload(
        profile_version=manifest.semantic_profile_version,
        target_sha256=manifest.target_sha256,
        size=manifest.pilot_size, seed=manifest.seed,
        tvmovie_quota=manifest.tvmovie_quota, max_matched_controls=manifest.max_matched_controls,
        membership_str=_canonical_manifest_membership(manifest),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _network_attempt_sha256_from_tconsts(network_attempt_tconsts: tuple[str, ...]) -> str:
    return hashlib.sha256(",".join(network_attempt_tconsts).encode()).hexdigest()


def build_pilot_manifest(plan: PilotExecutionPlan) -> PilotManifest:
    """Construct a manifest from an already-built (live-selected)
    `PilotExecutionPlan` — the one-time snapshot step. Read-only; takes
    no connection, performs no I/O."""
    members = tuple(
        PilotManifestMember(tconst=t, role=_MANIFEST_ROLE_CONTROL)
        for t in plan.matched_control_tconsts
    ) + tuple(
        PilotManifestMember(tconst=t, role=_MANIFEST_ROLE_NETWORK_ATTEMPT)
        for t in plan.network_attempt_tconsts
    )
    return PilotManifest(
        manifest_version=MANIFEST_VERSION,
        semantic_profile_version=plan.profile_version,
        target_sha256=plan.target_sha256,
        target_snapshot_version=plan.target_snapshot_version,
        pilot_size=plan.pilot_config["size"],
        seed=plan.pilot_config["seed"],
        tvmovie_quota=plan.pilot_config.get("tvmovie_quota", _MIN_TVMOVIE_QUOTA),
        max_matched_controls=plan.pilot_config.get("max_matched_controls", _MAX_MATCHED_CONTROLS),
        members=members,
        pilot_identity_sha256=plan.pilot_identity_sha256,
        network_attempt_sha256=plan.network_attempt_sha256,
    )


def pilot_manifest_to_dict(manifest: PilotManifest) -> dict:
    return {
        "manifest_version": manifest.manifest_version,
        "semantic_profile_version": manifest.semantic_profile_version,
        "target_sha256": manifest.target_sha256,
        "target_snapshot_version": manifest.target_snapshot_version,
        "pilot_size": manifest.pilot_size,
        "seed": manifest.seed,
        "tvmovie_quota": manifest.tvmovie_quota,
        "max_matched_controls": manifest.max_matched_controls,
        "members": [{"tconst": m.tconst, "role": m.role} for m in manifest.members],
        "pilot_identity_sha256": manifest.pilot_identity_sha256,
        "network_attempt_sha256": manifest.network_attempt_sha256,
    }


def write_pilot_manifest(manifest: PilotManifest, path: str) -> None:
    """Writes the manifest as JSON to an explicit, caller-chosen path.
    No default location — the caller must say exactly where. No DB
    access, no network. Production use should target `scratchpad/`,
    same discipline as every other evidence artifact this session."""
    import json

    with open(path, "w") as f:
        json.dump(pilot_manifest_to_dict(manifest), f, indent=2)
        f.write("\n")


def _manifest_from_dict(data: dict) -> PilotManifest:
    # NOTE: "target_snapshot_version" is deliberately NOT in required_keys.
    # It's additive (R4-2C.3A.3C closure) — a legacy pilot-manifest@2 file
    # written before TargetSnapshot existed (e.g. the production
    # pilot_manifest_v2.json) predates the field and must keep loading
    # unchanged; see the backfill-by-target_sha256 resolution below.
    required_keys = {
        "manifest_version", "semantic_profile_version", "target_sha256",
        "pilot_size", "seed", "tvmovie_quota", "max_matched_controls",
        "members", "pilot_identity_sha256", "network_attempt_sha256",
    }
    missing = required_keys - data.keys()
    if missing:
        raise PilotManifestError(f"manifest missing required keys: {sorted(missing)}")

    if data["manifest_version"] != MANIFEST_VERSION:
        raise PilotManifestError(
            f"unsupported manifest_version: {data['manifest_version']!r} "
            f"(expected {MANIFEST_VERSION!r})"
        )

    if data["semantic_profile_version"] != SEMANTIC_PROFILE_VERSION:
        raise PilotManifestError(
            f"manifest semantic_profile_version {data['semantic_profile_version']!r} does not "
            f"match the currently supported profile {SEMANTIC_PROFILE_VERSION!r} — the manifest "
            f"must be self-describing, not inferred from whichever source code happens to be running"
        )

    members = []
    for m in data["members"]:
        if "tconst" not in m or "role" not in m:
            raise PilotManifestError(f"malformed member entry: {m!r}")
        if m["role"] not in _VALID_MANIFEST_ROLES:
            raise PilotManifestError(f"invalid role {m['role']!r} for {m['tconst']!r}")
        members.append(PilotManifestMember(tconst=m["tconst"], role=m["role"]))

    tconsts = [m.tconst for m in members]
    if len(tconsts) != len(set(tconsts)):
        raise PilotManifestError("duplicate tconst across manifest members")

    target_snapshot_version = data.get("target_snapshot_version")
    if target_snapshot_version is None:
        # Legacy file predating this field — backfill from whichever
        # registered snapshot's sha256 matches, since that's exactly what
        # authorized this manifest at the time it was written. If no
        # registered snapshot matches (a manifest older than the
        # registry itself), fall back to an explicit "unknown" label
        # rather than guessing — this field is informational/audit-only,
        # never part of the identity-hash payload, so it's safe to leave
        # unresolved without invalidating the manifest.
        resolved = _target_snapshot_for_sha256(data["target_sha256"])
        target_snapshot_version = resolved.version if resolved else "unknown"

    return PilotManifest(
        manifest_version=data["manifest_version"],
        semantic_profile_version=data["semantic_profile_version"],
        target_sha256=data["target_sha256"],
        target_snapshot_version=target_snapshot_version,
        pilot_size=data["pilot_size"],
        seed=data["seed"],
        tvmovie_quota=data["tvmovie_quota"],
        max_matched_controls=data["max_matched_controls"],
        members=tuple(members),
        pilot_identity_sha256=data["pilot_identity_sha256"],
        network_attempt_sha256=data["network_attempt_sha256"],
    )


def load_pilot_manifest(path: str) -> PilotManifest:
    """Parse and fully validate a manifest file before any network
    access is reachable: structural completeness, role validity, no
    duplicate/collided membership, the size ceiling, and — critically —
    that the file's declared identity hashes are still an honest
    recomputation of its own declared membership (catches hand-edited
    or corrupted manifest files, not just malformed ones)."""
    import json

    with open(path) as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as exc:
            raise PilotManifestError(f"manifest is not valid JSON: {exc}") from exc

    manifest = _manifest_from_dict(data)

    controls = set(manifest.matched_control_tconsts)
    network = set(manifest.network_attempt_tconsts)
    if not controls.isdisjoint(network):
        raise PilotManifestError(
            f"role collision: tconst(s) appear as both control and network_attempt: "
            f"{sorted(controls & network)}"
        )

    if len(manifest.pilot_tconsts) > MAX_EXECUTABLE_PILOT_SIZE:
        raise PilotManifestError(
            f"manifest pilot size {len(manifest.pilot_tconsts)} exceeds the execute-mode "
            f"maximum of {MAX_EXECUTABLE_PILOT_SIZE}"
        )

    recomputed_full = _pilot_identity_sha256_from_manifest(manifest)
    if recomputed_full != manifest.pilot_identity_sha256:
        raise PilotManifestError(
            f"manifest full pilot SHA does not match its own declared membership: "
            f"declared={manifest.pilot_identity_sha256!r} recomputed={recomputed_full!r}"
        )

    recomputed_network = _network_attempt_sha256_from_tconsts(manifest.network_attempt_tconsts)
    if recomputed_network != manifest.network_attempt_sha256:
        raise PilotManifestError(
            f"manifest network-attempt SHA does not match its own declared membership: "
            f"declared={manifest.network_attempt_sha256!r} recomputed={recomputed_network!r}"
        )

    return manifest


def plan_from_manifest_and_target(manifest: PilotManifest, target: SemanticTarget) -> PilotExecutionPlan:
    """Combine an immutable manifest's frozen membership/roles/identity
    with a freshly (re)discovered target's live authorization-universe
    fields. Per the correction's explicit separation of concerns:
    target discovery is "is this still the same frozen 47,625-title
    universe" (rediscovered fresh, every call, never weakened);
    manifest membership is "is this still the same 30-title
    authorized job" (frozen, never reselected). `target.sha256` here is
    the LIVE value, not the manifest's own recorded `target_sha256` —
    `execute_pilot_preflight`'s target-identity checks must see genuine
    drift if it happens, not a manifest-frozen echo of it."""
    return PilotExecutionPlan(
        target_count=target.count,
        target_movie_count=target.movie_count,
        target_tvmovie_count=target.tvmovie_count,
        target_sha256=target.sha256,
        target_snapshot_version=manifest.target_snapshot_version,
        pilot_tconsts=manifest.pilot_tconsts,
        network_attempt_tconsts=manifest.network_attempt_tconsts,
        matched_control_tconsts=manifest.matched_control_tconsts,
        pilot_identity_sha256=manifest.pilot_identity_sha256,
        network_attempt_sha256=manifest.network_attempt_sha256,
        profile_version=manifest.semantic_profile_version,
        pilot_config={
            "size": manifest.pilot_size, "seed": manifest.seed,
            "tvmovie_quota": manifest.tvmovie_quota,
            "max_matched_controls": manifest.max_matched_controls,
        },
    )


# ── Process hygiene (execute-mode only) ───────────────────────

# R4-2C.3A.3C.1 found a live repo-local frontend dev server that a
# fixed 3000/8000 port check alone would not have caught (it held no
# DB handle, so the narrowly-scoped attempt-table install was still
# safe, but a network-calling pilot run must not rely on that being
# true by luck). Markers chosen to catch this repo's actual backend
# (uvicorn/server.py) and frontend (react-scripts/npm start) dev
# servers specifically — not a blanket "any process that mentions this
# path" match, which would also flag an editor/LSP window with the
# repo open.
_REPO_DEV_SERVER_MARKERS = (
    "uvicorn", "server:app", "server.py", "react-scripts", "npm start", "npm run start",
)


def _repo_dev_server_processes(ps_aux_stdout: str, repo_path: str) -> tuple[str, ...]:
    """Pure parser over `ps aux`-style output — testable without a real
    process table."""
    matches = []
    for line in ps_aux_stdout.splitlines():
        if repo_path not in line:
            continue
        if any(marker in line for marker in _REPO_DEV_SERVER_MARKERS):
            matches.append(line.strip())
    return tuple(matches)


def _current_repo_dev_server_processes(repo_path: str) -> tuple[str, ...]:
    import subprocess

    try:
        result = subprocess.run(["ps", "aux"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        # Fail closed: if process state can't be verified, it can't be
        # proven safe either.
        return ("<could not run `ps aux` to verify no repo dev server is running>",)
    return _repo_dev_server_processes(result.stdout, repo_path)


# ── Pilot execute-mode preflight ──────────────────────────────

# Hard, non-configurable ceiling for this phase — the executor is
# pilot-only. There is deliberately no --force bypass; raising this
# requires a future, separately-authorized batch, not a flag.
MAX_EXECUTABLE_PILOT_SIZE = 50


def execute_pilot_preflight(
    conn: sqlite3.Connection, db_path: str, plan: PilotExecutionPlan, *,
    expected_target_sha256: str | None, expected_pilot_sha256: str | None,
    repo_path: str,
) -> PreflightResult:
    """Fail-closed gate a write-mode pilot run must pass before its
    first network request. Additive to `production_preflight` (its
    external-DB-handle and disk-space checks are reused verbatim via
    the two shared helpers above) — this adds everything execute mode
    needs that a read-only dry-run plan never did: explicit dual-hash
    authorization (no silent default), the pilot-size ceiling, the
    Wikidata attempt-table dependency, and the repo dev-server check."""
    reasons: list[str] = []

    if not expected_target_sha256 or not expected_pilot_sha256:
        reasons.append(
            "execute mode requires both an expected target SHA and an "
            "expected pilot SHA to be supplied explicitly — refusing to "
            "default silently"
        )
    else:
        if plan.target_sha256 != expected_target_sha256:
            reasons.append(
                f"target identity mismatch: live={plan.target_sha256!r} "
                f"expected={expected_target_sha256!r}"
            )
        if plan.pilot_identity_sha256 != expected_pilot_sha256:
            reasons.append(
                f"pilot identity mismatch: live={plan.pilot_identity_sha256!r} "
                f"expected={expected_pilot_sha256!r}"
            )

    # Validates against the JOB's own snapshot lineage (plan.target_snapshot_version
    # — carried from the manifest that authorized this pilot, see
    # plan_from_manifest_and_target), not an implicit "whatever is
    # current" global — this is what makes a manifest from an older
    # snapshot generation keep validating against the snapshot it was
    # actually authorized under, per R4-2C.3A.3C.3D §L/§M.
    try:
        job_snapshot = get_target_snapshot(plan.target_snapshot_version)
    except UnknownTargetSnapshotError as exc:
        reasons.append(str(exc))
        job_snapshot = None

    if job_snapshot is not None and not (
        plan.target_count == job_snapshot.count
        and plan.target_movie_count == job_snapshot.movie_count
        and plan.target_tvmovie_count == job_snapshot.tvmovie_count
        and plan.target_sha256 == job_snapshot.sha256
    ):
        reasons.append(f"target identity does not match target snapshot {job_snapshot.version!r}")

    if len(plan.pilot_tconsts) > MAX_EXECUTABLE_PILOT_SIZE:
        reasons.append(
            f"pilot size {len(plan.pilot_tconsts)} exceeds the execute-mode "
            f"maximum of {MAX_EXECUTABLE_PILOT_SIZE} — this phase is pilot-only, "
            f"there is no --force bypass"
        )

    # R4-2C.3A.3C.2A FINAL CORRECTION §4: defense in depth alongside the
    # pilot-identity hash comparison above — an explicit LIVE re-check
    # that every control is still what a control is supposed to be.
    # The hash comparison alone already changes if select_pilot's
    # deterministic algorithm would choose a different control (see
    # PilotExecutionPlan's docstring), but this makes the failure
    # reason legible on its own, independent of hash-mismatch
    # debugging, and catches a control's state changing in a way that
    # happens not to move it out of the deterministic selection.
    for control_tconst in plan.matched_control_tconsts:
        row = conn.execute(
            "SELECT tmdb_id FROM title_enrichment WHERE tconst = ?", (control_tconst,)
        ).fetchone()
        if row is None or row["tmdb_id"] is None:
            reasons.append(
                f"control {control_tconst} is no longer TMDB-matched — control state drift"
            )
        if control_tconst in plan.network_attempt_tconsts:
            reasons.append(
                f"control {control_tconst} also appears in network_attempt_tconsts — role drift"
            )

    from pipeline.wikidata_attempts import table_exists as _wd_table_exists
    if not _wd_table_exists(conn):
        reasons.append("title_wikidata_attempts is not installed")

    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    schema_version = row[0] if row else None
    if schema_version != 6:
        reasons.append(f"unexpected schema_version: {schema_version!r} (expected 6)")

    reasons.extend(_external_db_handle_reasons(db_path))
    reasons.extend(_disk_space_reasons(db_path))

    dev_server_matches = _current_repo_dev_server_processes(repo_path)
    if dev_server_matches:
        reasons.append(
            f"repo dev server process(es) detected, refusing to proceed: {dev_server_matches}"
        )

    return PreflightResult(ok=not reasons, reasons=tuple(reasons))


# ── Pilot execution ────────────────────────────────────────────


@dataclass(frozen=True)
class PilotTitleResult:
    tconst: str
    title_type: str
    role: str  # "control" | "network_attempt"
    tmdb_prior_state: str
    tmdb_outcome: str  # "matched" | "no_match" | "failed" | "skipped" | "control"
    tmdb_id: int | None
    wikidata_id: str | None
    wikidata_prior_state: str
    # "success_with_genres" | "success_no_genres" | "failed" |
    # "blocked_no_id" | "skipped_existing" | "control"
    wikidata_outcome: str
    error: str | None = None


@dataclass(frozen=True)
class PilotExecutionResult:
    plan: PilotExecutionPlan
    results: tuple[PilotTitleResult, ...]
    interrupted: bool
    planned_total: int
    controls_count: int
    network_attempt_count: int
    tmdb_matched: int
    tmdb_no_match: int
    tmdb_failed: int
    tmdb_skipped: int
    wikidata_success_with_genres: int
    wikidata_success_no_genres: int
    wikidata_failed: int
    wikidata_blocked_no_id: int
    wikidata_skipped_existing: int


def execute_pilot(
    conn: sqlite3.Connection, plan: PilotExecutionPlan, *,
    retry_wikidata_failed: bool = False,
) -> PilotExecutionResult:
    """Sequential (never parallel — throttling is per-service via
    `pipeline.enrich`'s existing rate limiter, and this is a small
    diagnostic pilot, not a throughput job), per-title-durable-commit
    execution of an already-built, already-authorized
    `PilotExecutionPlan`. Never rediscovers the target or reselects the
    pilot — that authorization boundary lives entirely in
    `build_pilot_execution_plan` + `execute_pilot_preflight`, run once
    before this is ever called.

    Matched controls (§7): reported with `role="control"` and
    `tmdb_outcome`/`wikidata_outcome` both `"control"` — their current
    state is read, never re-fetched or re-attempted, regardless of
    pilot membership.

    TMDB phase (per network-attempt title): only attempted if the
    title's current durable state is `TMDB_UNATTEMPTED` — an
    already-matched or already-no-match title from a prior partial run
    is skipped by design (resumability), never re-fetched here. Both
    `enrich_title_semantic`'s outcomes — `None` (transport/API failure,
    remains retryable) vs. a genuine no-match dict (durably recorded) —
    are surfaced distinctly as `"failed"` vs. `"no_match"`.

    Wikidata phase (per network-attempt title, independent of the TMDB
    phase's outcome THIS run — see module docstring §15): blocked if no
    `wikidata_id` is present yet; otherwise follows
    `effective_attempt_state`'s existing durable-state policy — eligible
    if `NOT_ATTEMPTED`, eligible on `FAILED` only if
    `retry_wikidata_failed=True`, otherwise skipped (`"skipped_existing"`).

    Interruptible: a `KeyboardInterrupt` during the loop is caught,
    producing a partial result (`interrupted=True`) covering exactly
    the titles already processed — nothing beyond that point is marked
    attempted, failed, or skipped. Both source functions commit
    per-title internally, so a caught interrupt never loses or corrupts
    already-completed work.

    Target-stable (R4-2C.3A.3C.2B): both source functions are called
    with `sync_effective_genres=False` — the only caller in the codebase
    that ever passes it. TMDB/Wikidata source data, attempt-state, and
    keywords are written exactly as they would be otherwise; only the
    effective `title_genres` projection is deferred. Without this, an
    already-target-member title gaining a new effective genre could, in
    a saturated per-anchor window, displace a *different*, unrelated
    target member and change `discover_semantic_target`'s SHA — which
    `execute_pilot_preflight`'s target-identity check would then
    correctly (but unhelpfully) refuse to authorize on the very next
    resume. Deferring keeps the frozen target byte-stable across every
    interrupt/resume while pilot writes are landing; the deferred
    titles get an explicit, separately-authorized facet-sync pass after
    the pilot is reviewed.
    """
    from pipeline.enrich import enrich_title_semantic, enrich_title_wikidata_semantic
    from pipeline.wikidata_attempts import (
        WD_FAILED,
        WD_NOT_ATTEMPTED,
        effective_attempt_state,
    )

    def _row_state(tconst: str) -> tuple[str, int | None, str | None]:
        row = conn.execute(
            "SELECT tmdb_id, wikidata_id FROM title_enrichment WHERE tconst = ?", (tconst,)
        ).fetchone()
        if row is None:
            return TMDB_UNATTEMPTED, None, None
        if row["tmdb_id"] is None:
            return TMDB_ATTEMPTED_NO_MATCH, None, row["wikidata_id"]
        return TMDB_MATCHED, row["tmdb_id"], row["wikidata_id"]

    def _title_type(tconst: str) -> str:
        row = conn.execute("SELECT titleType FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        return row[0] if row else "unknown"

    def _safe_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs), None
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # a single title's source failure must never abort the pilot
            return None, str(exc)

    results: list[PilotTitleResult] = []
    interrupted = False

    try:
        for tconst in plan.matched_control_tconsts:
            tmdb_state, tmdb_id, wikidata_id = _row_state(tconst)
            wd_state = effective_attempt_state(conn, tconst) if wikidata_id else WD_NOT_ATTEMPTED
            results.append(PilotTitleResult(
                tconst=tconst, title_type=_title_type(tconst), role="control",
                tmdb_prior_state=tmdb_state, tmdb_outcome="control",
                tmdb_id=tmdb_id, wikidata_id=wikidata_id,
                wikidata_prior_state=wd_state, wikidata_outcome="control",
            ))

        for tconst in plan.network_attempt_tconsts:
            title_type = _title_type(tconst)
            tmdb_prior, _, _ = _row_state(tconst)
            error = None

            if tmdb_prior == TMDB_UNATTEMPTED:
                tmdb_result, error = _safe_call(
                    enrich_title_semantic, conn, tconst, sync_effective_genres=False,
                )
                if tmdb_result is None:
                    tmdb_outcome = "failed"
                elif tmdb_result.get("matched"):
                    tmdb_outcome = "matched"
                else:
                    tmdb_outcome = "no_match"
            else:
                tmdb_outcome = "skipped"

            _, tmdb_id_after, wikidata_id_after = _row_state(tconst)

            wd_prior = (
                effective_attempt_state(conn, tconst) if wikidata_id_after else WD_NOT_ATTEMPTED
            )
            if wikidata_id_after is None:
                wd_outcome = "blocked_no_id"
            elif wd_prior == WD_NOT_ATTEMPTED or (wd_prior == WD_FAILED and retry_wikidata_failed):
                wd_result, wd_error = _safe_call(
                    enrich_title_wikidata_semantic, conn, tconst,
                    force=(wd_prior == WD_FAILED), sync_effective_genres=False,
                )
                if wd_result is not None:
                    wd_outcome = wd_result["status"]
                else:
                    wd_outcome = "failed"
                    error = error or wd_error
            else:
                wd_outcome = "skipped_existing"

            results.append(PilotTitleResult(
                tconst=tconst, title_type=title_type, role="network_attempt",
                tmdb_prior_state=tmdb_prior, tmdb_outcome=tmdb_outcome,
                tmdb_id=tmdb_id_after, wikidata_id=wikidata_id_after,
                wikidata_prior_state=wd_prior, wikidata_outcome=wd_outcome,
                error=error,
            ))
    except KeyboardInterrupt:
        interrupted = True

    def _count(role: str, field: str, value: str) -> int:
        return sum(
            1 for r in results if r.role == role and getattr(r, field) == value
        )

    return PilotExecutionResult(
        plan=plan,
        results=tuple(results),
        interrupted=interrupted,
        planned_total=len(plan.pilot_tconsts),
        controls_count=len(plan.matched_control_tconsts),
        network_attempt_count=len(plan.network_attempt_tconsts),
        tmdb_matched=_count("network_attempt", "tmdb_outcome", "matched"),
        tmdb_no_match=_count("network_attempt", "tmdb_outcome", "no_match"),
        tmdb_failed=_count("network_attempt", "tmdb_outcome", "failed"),
        tmdb_skipped=_count("network_attempt", "tmdb_outcome", "skipped"),
        wikidata_success_with_genres=_count(
            "network_attempt", "wikidata_outcome", "success_with_genres"
        ),
        wikidata_success_no_genres=_count(
            "network_attempt", "wikidata_outcome", "success_no_genres"
        ),
        wikidata_failed=_count("network_attempt", "wikidata_outcome", "failed"),
        wikidata_blocked_no_id=_count("network_attempt", "wikidata_outcome", "blocked_no_id"),
        wikidata_skipped_existing=_count(
            "network_attempt", "wikidata_outcome", "skipped_existing"
        ),
    )


# ── CLI (dry-run default; --execute-pilot is the explicit write path) ─


def _build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m pipeline.semantic_enrich",
        description=(
            "R4-2C.3A.3B semantic-only coverage planner. Dry-run only in "
            "this batch — no network calls, no DB writes exist yet."
        ),
    )
    parser.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Plan only. Currently the only supported mode (no flag disables it).",
    )
    parser.add_argument("--pilot-size", type=int, default=30)
    parser.add_argument("--max-titles", type=int, default=None)
    parser.add_argument("--retry-tmdb-no-match", action="store_true", default=False)
    parser.add_argument("--retry-wikidata-failed", action="store_true", default=False)
    parser.add_argument("--db-path", default=None, help="Defaults to config.DB_PATH")
    parser.add_argument(
        "--execute-pilot", action="store_true", default=False,
        help=(
            "Execute the pilot for real: TMDB + Wikidata network calls, DB "
            "writes. Requires --expected-target-sha and --expected-pilot-sha "
            "(both, exactly matching the just-computed identities — no "
            f"silent default). Pilot-only, hard-capped at "
            f"{MAX_EXECUTABLE_PILOT_SIZE} titles, no --force bypass."
        ),
    )
    parser.add_argument("--expected-target-sha", default=None)
    parser.add_argument("--expected-pilot-sha", default=None)
    parser.add_argument(
        "--write-pilot-manifest", default=None, metavar="PATH",
        help=(
            "Dry-run only: write the freshly-selected pilot as an immutable "
            "JSON manifest to this explicit path (e.g. under scratchpad/). "
            "No default location, no DB writes, no network."
        ),
    )
    parser.add_argument(
        "--pilot-manifest", default=None, metavar="PATH",
        help=(
            "Required for --execute-pilot: load the frozen pilot membership/"
            "roles from this manifest file instead of reselecting from "
            "current (execution-mutated) DB state. Execute mode fails "
            "closed before any network access if this is missing."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _build_arg_parser().parse_args(argv)

    from config import DB_PATH

    db_path = args.db_path or DB_PATH
    repo_path = str(Path(__file__).resolve().parent.parent)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    try:
        target = discover_semantic_target(conn)
        print(
            f"Target: {target.count} titles "
            f"({target.movie_count} movie, {target.tvmovie_count} tvMovie)"
        )
        print(f"  SHA-256: {target.sha256}")
        print(f"  Matches frozen R4-2C.3A.2C snapshot: {target.matches_frozen()}")

        try:
            verify_target_identity(target)
        except TargetIdentityMismatchError as exc:
            raise SystemExit(f"target identity mismatch, refusing to plan further: {exc}") from exc

        plan = plan_batch(
            conn, target,
            max_titles=args.max_titles,
            retry_tmdb_no_match=args.retry_tmdb_no_match,
            retry_wikidata_failed=args.retry_wikidata_failed,
        )
        print(
            f"Batch plan: total={plan.total} unattempted={plan.tmdb_unattempted} "
            f"attempted_no_match={plan.tmdb_attempted_no_match} matched={plan.tmdb_matched} "
            f"needs_tmdb={plan.needs_tmdb} needs_wikidata={plan.needs_wikidata} "
            f"already_covered={plan.already_covered}"
        )

        if args.execute_pilot:
            # R4-2C.3A.3C.2B: execute mode NEVER reselects the pilot from
            # current DB state (that state is exactly what pilot execution
            # itself mutates) — it loads the frozen manifest instead. This
            # is the whole fix; do not replace this branch with a
            # select_pilot() call.
            if not args.pilot_manifest:
                raise SystemExit(
                    "--execute-pilot requires --pilot-manifest — execute mode never "
                    "reselects the pilot from current (execution-mutated) DB state"
                )
            try:
                manifest = load_pilot_manifest(args.pilot_manifest)
            except PilotManifestError as exc:
                raise SystemExit(f"pilot manifest invalid, refusing to proceed: {exc}") from exc
            exec_plan = plan_from_manifest_and_target(manifest, target)
            print(f"Loaded pilot manifest: {args.pilot_manifest}")
            print("Ordered pilot selection (role-tagged, from manifest):")
            for t in exec_plan.matched_control_tconsts:
                print(f"  CONTROL          {t}")
            for t in exec_plan.network_attempt_tconsts:
                print(f"  NETWORK_ATTEMPT  {t}")
            print(f"Full pilot identity SHA-256 (from manifest): {exec_plan.pilot_identity_sha256}")
            print(f"Network-attempt SHA-256 (from manifest): {exec_plan.network_attempt_sha256}")
        else:
            pilot = select_pilot(conn, target, size=args.pilot_size)
            print(f"Pilot: {len(pilot.tconsts)} total titles")
            print(
                f"  matched controls ({len(pilot.matched_control_tconsts)}): "
                f"{pilot.matched_control_tconsts}"
            )
            print(
                f"  network-attempt titles ({len(pilot.network_attempt_tconsts)}): "
                f"{pilot.network_attempt_tconsts}"
            )
            print(
                f"  movie={pilot.movie_count} tvMovie={pilot.tvmovie_count} "
                f"(unattempted tvMovie in network-attempt set: {pilot.unattempted_tvmovie_count})"
            )
            print(f"  vote bands: {pilot.vote_band_counts}")
            print(f"  eras: {pilot.era_counts}")
            print(f"  decades: {pilot.decade_counts}")

            exec_plan = PilotExecutionPlan(
                target_count=target.count,
                target_movie_count=target.movie_count,
                target_tvmovie_count=target.tvmovie_count,
                target_sha256=target.sha256,
                target_snapshot_version=CURRENT_TARGET_SNAPSHOT.version,
                pilot_tconsts=pilot.tconsts,
                network_attempt_tconsts=pilot.network_attempt_tconsts,
                matched_control_tconsts=pilot.matched_control_tconsts,
                pilot_identity_sha256=_pilot_identity_sha256(
                    target, pilot, size=args.pilot_size, seed=42,
                    tvmovie_quota=_MIN_TVMOVIE_QUOTA, max_matched_controls=_MAX_MATCHED_CONTROLS,
                ),
                network_attempt_sha256=_network_attempt_sha256(pilot),
                profile_version=SEMANTIC_PROFILE_VERSION,
                pilot_config={"size": args.pilot_size, "seed": 42},
            )
            print("Ordered pilot selection (role-tagged):")
            for t in exec_plan.matched_control_tconsts:
                print(f"  CONTROL          {t}")
            for t in exec_plan.network_attempt_tconsts:
                print(f"  NETWORK_ATTEMPT  {t}")
            print(f"Full pilot identity SHA-256 (execute-mode authorization token): {exec_plan.pilot_identity_sha256}")
            print(f"Network-attempt SHA-256 (audit-only, NOT an authorization token): {exec_plan.network_attempt_sha256}")

            if args.write_pilot_manifest:
                manifest = build_pilot_manifest(exec_plan)
                write_pilot_manifest(manifest, args.write_pilot_manifest)
                print(f"Wrote pilot manifest to: {args.write_pilot_manifest}")

        preflight = production_preflight(conn, db_path, target)
        print(f"Preflight: ok={preflight.ok} reasons={preflight.reasons}")

        if not args.execute_pilot:
            return

        exec_preflight = execute_pilot_preflight(
            conn, db_path, exec_plan,
            expected_target_sha256=args.expected_target_sha,
            expected_pilot_sha256=args.expected_pilot_sha,
            repo_path=repo_path,
        )
        print(f"Execute-pilot preflight: ok={exec_preflight.ok} reasons={exec_preflight.reasons}")
        if not exec_preflight.ok:
            raise SystemExit("execute-pilot preflight failed — refusing to open a write connection")
    finally:
        conn.close()

    # Preflight passed on the read-only connection above; only now is a
    # write connection ever opened, and only because every identity/
    # process/disk/schema check already passed.
    write_conn = sqlite3.connect(db_path)
    write_conn.row_factory = sqlite3.Row
    try:
        result = execute_pilot(write_conn, exec_plan, retry_wikidata_failed=args.retry_wikidata_failed)
    finally:
        write_conn.close()

    # R4-2C.3A.3C.2A FINAL CORRECTION §13-14: an interrupted run must be
    # unmistakable to the operator, not just an internal dataclass flag
    # — an explicit banner plus a non-zero, SIGINT-conventional exit
    # code (130 = 128 + SIGINT), never printed/exited as if it were a
    # normal completed run.
    if result.interrupted:
        print("=" * 70)
        print("INTERRUPTED — pilot execution did not complete all planned titles.")
        print(f"  Completed before interrupt: {len(result.results)} / {result.planned_total}")
        print("=" * 70)
    print(
        f"Execution: planned_total={result.planned_total} "
        f"controls={result.controls_count} network_attempt={result.network_attempt_count} "
        f"interrupted={result.interrupted}"
    )
    print(
        f"  TMDB: matched={result.tmdb_matched} no_match={result.tmdb_no_match} "
        f"failed={result.tmdb_failed} skipped={result.tmdb_skipped}"
    )
    print(
        f"  Wikidata: success_with_genres={result.wikidata_success_with_genres} "
        f"success_no_genres={result.wikidata_success_no_genres} "
        f"failed={result.wikidata_failed} blocked_no_id={result.wikidata_blocked_no_id} "
        f"skipped_existing={result.wikidata_skipped_existing}"
    )
    if result.interrupted:
        raise SystemExit(130)


if __name__ == "__main__":
    main()

"""
pipeline/repair_supplemental_credits.py — one-time recovery of legacy
TMDB-derived rows out of the IMDb-canonical `principals` table.

Part 2 Repair R3-1: before this repair existed, `complete_person_filmography()`
(pipeline/enrich.py) inserted TMDB-derived credit rows directly into
`principals`. Confirmed live (R3-1A audit): 203 such rows across 201
titles and 11 people, identified via `principals.id` values beyond the
row count of the raw `title.principals.tsv.gz` snapshot the canonical
data was originally loaded from. This script moves exactly those rows
into `title_supplemental_credits` (added by migration v6), where they
belong, and removes them from `principals` — without losing the
underlying information: they were useful, real credits (see the Gone
with the Wind / Olivia de Havilland case documented in Part 2B/R3-1A),
just recorded in the wrong table. Moving a row out of `principals` is a
provenance correction, not a claim that the credit is false.

Two-phase design:

  Phase 1 (plan) — fully read-only, no lock held. Streams the raw
  title.principals.tsv.gz twice (~100s each): once for its total row
  count, once for the candidate people's real raw tconst sets, so every
  candidate can be verified absent from canonical IMDb data by content,
  not just by id. Produces a deterministic, hashable plan.

  Phase 2 (apply) — only runs with --apply. Acquires db_lifecycle's
  EXCLUSIVE lock (fails fast if the server or another DB writer is
  running), cheaply re-validates the plan (re-queries current candidate
  rows and a raw-file mtime/size spot check — does NOT re-stream the
  750MB file a third time), and aborts if anything changed since
  planning. Only then does the actual copy+verify+delete+verify run,
  inside one transaction, with rollback on any failure.

Usage:
    python pipeline/repair_supplemental_credits.py            # dry run (default, safe)
    python pipeline/repair_supplemental_credits.py --apply    # actually perform the move
"""
from __future__ import annotations

import argparse
import csv as csv_module
import gzip
import hashlib
import json
import logging
import sqlite3
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH, RAW_DIR  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)


class ClassificationError(RuntimeError):
    """A candidate row (or the plan as a whole) failed a safety check.
    Fail-closed: no partial repair is ever performed."""


@dataclass
class Plan:
    raw_total: int
    raw_file_size: int
    raw_file_mtime: int
    candidate_rows: list[dict] = field(default_factory=list)
    fingerprint: str = ""

    @property
    def candidate_ids(self) -> list[int]:
        return [r["id"] for r in self.candidate_rows]


# ── Phase 1: read-only planning ──────────────────────────────────────

def _raw_principals_path() -> Path:
    return Path(RAW_DIR) / "title.principals.tsv.gz"


def _stream_raw_total(path: Path) -> int:
    """Count total rows in the raw file. ~100s for the real ~754MB file."""
    t0 = time.time()
    total = 0
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        reader = csv_module.DictReader(fh, delimiter="\t", quoting=csv_module.QUOTE_NONE)
        for _ in reader:
            total += 1
    log.info("Raw principals total: %d rows (%.0fs)", total, time.time() - t0)
    return total


def _stream_raw_tconsts_for_nconsts(path: Path, nconsts: set) -> dict:
    """Second pass: the real raw tconst set for each candidate person."""
    t0 = time.time()
    result = {n: set() for n in nconsts}
    if not nconsts:
        return result
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        reader = csv_module.DictReader(fh, delimiter="\t", quoting=csv_module.QUOTE_NONE)
        for row in reader:
            nc = row["nconst"]
            if nc in result:
                result[nc].add(row["tconst"])
    log.info(
        "Raw tconst sets collected for %d candidate person(s) (%.0fs)",
        len(nconsts), time.time() - t0,
    )
    return result


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in row.keys()}


def _classify_candidate(row: dict, raw_tconsts_for_person: dict, tmdb_person_ids: set) -> None:
    """Raise ClassificationError if *row* doesn't match the expected
    legacy-completion signature (job NULL, characters single-element
    JSON list or NULL, person has TMDB identity, (tconst,nconst) absent
    from the raw snapshot). The id-boundary condition itself is the
    caller's responsibility (it's how candidates were selected); this
    checks the other independent signatures as defense in depth."""
    nconst, tconst = row["nconst"], row["tconst"]

    if nconst not in tmdb_person_ids:
        raise ClassificationError(
            f"candidate id={row['id']} nconst={nconst}: no TMDB identity "
            "evidence in person_enrichment"
        )
    if row["job"] is not None:
        raise ClassificationError(
            f"candidate id={row['id']}: job={row['job']!r} is not NULL — "
            "does not match the legacy insertion signature"
        )
    if row["characters"] is not None:
        try:
            val = json.loads(row["characters"])
            if not (isinstance(val, list) and len(val) == 1):
                raise ValueError
        except (ValueError, TypeError) as e:
            raise ClassificationError(
                f"candidate id={row['id']}: characters={row['characters']!r} "
                "does not match the legacy single-element-JSON-list signature"
            ) from e
    if tconst in raw_tconsts_for_person.get(nconst, set()):
        raise ClassificationError(
            f"candidate id={row['id']}: ({tconst},{nconst}) IS present in "
            "the raw IMDb snapshot — not a supplemental candidate"
        )


def _canonical_max_ordering_by_title(
    conn: sqlite3.Connection, tconsts: set, raw_total: int
) -> dict:
    """MAX(ordering) among canonical (id <= raw_total) principals rows,
    per title, for exactly the given candidate-title set — bounded by
    candidate count via idx_principals_tc, never a full-table scan.
    A title with zero canonical rows is absent from the result; callers
    must treat that as 0."""
    if not tconsts:
        return {}
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"SELECT tconst, MAX(ordering) FROM principals "
        f"WHERE tconst IN ({placeholders}) AND id <= ? GROUP BY tconst",
        [*tconsts, raw_total],
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def _verify_ordering_signature(candidate_rows: list[dict], canon_max_by_title: dict) -> None:
    """Verify the legacy completion writer's actual insertion signature:
    for each affected title, the candidate orderings must form the exact
    contiguous suffix directly above that title's canonical maximum
    ordering — {canon_max+1, ..., canon_max+N} — never a gap, never
    interleaved with a canonical value, matching the writer's real
    `ordering = MAX(existing)+1` behavior applied sequentially for
    however many rows it added to one title.

    Verified against all 203 real live candidates (R3-1B controller
    gate, 2026-08-10): 201 titles checked, 203 rows checked, 0
    violations of this exact invariant — so this is not a narrowed
    approximation, it is what the real data actually does.

    Raises ClassificationError (fail-closed) rather than silently
    skipping a title whose candidates don't fit the pattern."""
    by_title = defaultdict(list)
    for r in candidate_rows:
        by_title[r["tconst"]].append(r)

    for tconst, rows in by_title.items():
        canon_max = canon_max_by_title.get(tconst) or 0
        orderings = sorted(r["ordering"] for r in rows)
        expected = list(range(canon_max + 1, canon_max + 1 + len(rows)))
        if orderings != expected:
            raise ClassificationError(
                f"title {tconst}: candidate orderings {orderings} do not "
                f"form the expected contiguous suffix {expected} above "
                f"canonical max ordering {canon_max} — does not match the "
                "legacy insertion signature"
            )


def _compute_fingerprint(
    candidate_rows: list[dict], tmdb_person_ids: set, canon_max_by_title: dict
) -> str:
    """Bundles every DB-side fact classification relied on — row shape,
    TMDB identity of the candidate's person, and the canonical ordering
    ceiling used by the ordering-signature check — so any drift in any
    of them between planning and apply produces a different fingerprint
    and aborts the apply via the existing "changed... rerun" path."""
    parts = [
        f"{r['id']}|{r['tconst']}|{r['nconst']}|{r['category']}|{r['job']}|{r['characters']}|"
        f"{r['ordering']}|{r['nconst'] in tmdb_person_ids}|{canon_max_by_title.get(r['tconst'])}"
        for r in candidate_rows
    ]
    return hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()


def build_plan(conn: sqlite3.Connection) -> Plan:
    """Phase 1. Fully read-only. Does not require any lock — see module
    docstring for why the expensive raw-file streaming deliberately
    happens outside the exclusive DB lifecycle lock."""
    path = _raw_principals_path()
    if not path.exists():
        raise FileNotFoundError(f"Raw IMDb principals file not found: {path}")
    stat = path.stat()

    raw_total = _stream_raw_total(path)

    conn.row_factory = sqlite3.Row
    candidate_rows = [
        _row_to_dict(r)
        for r in conn.execute(
            "SELECT id, tconst, nconst, ordering, category, job, characters "
            "FROM principals WHERE id > ? ORDER BY id",
            (raw_total,),
        ).fetchall()
    ]
    log.info("Candidate rows (id > raw_total): %d", len(candidate_rows))

    # Deliberately no empty-candidates early return: the fingerprint must
    # be computed the same way (_compute_fingerprint) regardless of
    # whether the candidate list is empty, so build_plan() and
    # revalidate_plan() always agree on what "no candidates" fingerprints
    # to — an earlier version special-cased this to fingerprint="", which
    # did not match revalidate_plan()'s always-computed fingerprint and
    # caused a false "database changed" abort on a legitimate empty plan.
    candidate_nconsts = {r["nconst"] for r in candidate_rows}
    candidate_tconsts = {r["tconst"] for r in candidate_rows}
    placeholders = ",".join("?" * len(candidate_nconsts))
    tmdb_person_ids = {
        r[0]
        for r in conn.execute(
            f"SELECT nconst FROM person_enrichment "
            f"WHERE tmdb_id IS NOT NULL AND nconst IN ({placeholders})",
            list(candidate_nconsts),
        ).fetchall()
    }

    raw_tconsts_for_person = _stream_raw_tconsts_for_nconsts(path, candidate_nconsts)

    for row in candidate_rows:
        _classify_candidate(row, raw_tconsts_for_person, tmdb_person_ids)
    log.info("All %d candidate(s) passed classification.", len(candidate_rows))

    canon_max_by_title = _canonical_max_ordering_by_title(conn, candidate_tconsts, raw_total)
    _verify_ordering_signature(candidate_rows, canon_max_by_title)
    log.info("Ordering-signature check passed for %d title(s).", len(candidate_tconsts))

    fingerprint = _compute_fingerprint(candidate_rows, tmdb_person_ids, canon_max_by_title)
    return Plan(
        raw_total=raw_total, raw_file_size=stat.st_size,
        raw_file_mtime=int(stat.st_mtime), candidate_rows=candidate_rows,
        fingerprint=fingerprint,
    )


# ── Phase 2: cheap revalidation + apply ──────────────────────────────

def revalidate_plan(conn: sqlite3.Connection, plan: Plan) -> Plan:
    """Re-derive a fresh plan WITHOUT re-streaming the raw file — only a
    cheap mtime/size spot check plus re-querying the current candidate
    rows and their classification-relevant DB facts (bounded by
    candidate count, not 97M rows). Must be called only while the
    exclusive DB lifecycle lock is held.

    What this protects against TOCTOU-wise: row shape (job/characters/
    category), candidate-set membership, each candidate person's TMDB
    identity, and the canonical ordering ceiling used by the
    ordering-signature check are all folded into the fingerprint here —
    any drift in any of them between build_plan() and this call produces
    a different fingerprint, which apply_plan() then aborts on via the
    "Database changed... rerun" path. The raw-file absence check itself
    still relies on the file-identity (size/mtime) spot check rather
    than a third ~100s decompression pass — see module docstring.
    """
    path = _raw_principals_path()
    stat = path.stat()
    if stat.st_size != plan.raw_file_size or int(stat.st_mtime) != plan.raw_file_mtime:
        raise ClassificationError(
            "Raw IMDb source file changed since the plan was built; rerun."
        )

    conn.row_factory = sqlite3.Row
    candidate_rows = [
        _row_to_dict(r)
        for r in conn.execute(
            "SELECT id, tconst, nconst, ordering, category, job, characters "
            "FROM principals WHERE id > ? ORDER BY id",
            (plan.raw_total,),
        ).fetchall()
    ]

    candidate_nconsts = {r["nconst"] for r in candidate_rows}
    candidate_tconsts = {r["tconst"] for r in candidate_rows}
    tmdb_person_ids = set()
    if candidate_nconsts:
        placeholders = ",".join("?" * len(candidate_nconsts))
        tmdb_person_ids = {
            r[0]
            for r in conn.execute(
                f"SELECT nconst FROM person_enrichment "
                f"WHERE tmdb_id IS NOT NULL AND nconst IN ({placeholders})",
                list(candidate_nconsts),
            ).fetchall()
        }
    canon_max_by_title = _canonical_max_ordering_by_title(
        conn, candidate_tconsts, plan.raw_total
    )

    fingerprint = _compute_fingerprint(candidate_rows, tmdb_person_ids, canon_max_by_title)
    return Plan(
        raw_total=plan.raw_total, raw_file_size=plan.raw_file_size,
        raw_file_mtime=plan.raw_file_mtime, candidate_rows=candidate_rows,
        fingerprint=fingerprint,
    )


def _supplemental_equivalent_exists(conn: sqlite3.Connection, row: dict) -> bool:
    """Factual-equivalence check used for idempotence: source, tconst,
    nconst, category, job, characters — deliberately NOT recorded_at or
    origin, which differ legitimately between repair attempts."""
    return conn.execute(
        "SELECT 1 FROM title_supplemental_credits "
        "WHERE source='tmdb' AND tconst=? AND nconst=? AND category=? "
        "AND job IS ? AND characters IS ?",
        (row["tconst"], row["nconst"], row["category"], row["job"], row["characters"]),
    ).fetchone() is not None


def _copy_candidates(conn: sqlite3.Connection, candidate_rows: list[dict]) -> int:
    recorded_at = datetime.now(timezone.utc).isoformat()
    copied = 0
    for row in candidate_rows:
        if _supplemental_equivalent_exists(conn, row):
            continue  # idempotent — already recorded by a prior attempt
        title_row = conn.execute(
            "SELECT tmdb_id FROM title_enrichment WHERE tconst = ?", (row["tconst"],)
        ).fetchone()
        source_title_id = str(title_row[0]) if title_row and title_row[0] else None
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst, nconst, category, job, characters, source,
                source_title_id, source_credit_id, source_order,
                origin, recorded_at)
               VALUES (?, ?, ?, ?, ?, 'tmdb', ?, NULL, NULL,
                       'legacy_principals_recovery', ?)""",
            (
                row["tconst"], row["nconst"], row["category"], row["job"], row["characters"],
                source_title_id, recorded_at,
            ),
        )
        copied += 1
    return copied


def _verify_copied(conn: sqlite3.Connection, candidate_rows: list[dict]) -> None:
    for row in candidate_rows:
        if not _supplemental_equivalent_exists(conn, row):
            raise ClassificationError(
                f"candidate id={row['id']} ({row['tconst']},{row['nconst']}) "
                "not found in title_supplemental_credits after copy — aborting"
            )


def _delete_candidates(conn: sqlite3.Connection, candidate_ids: list[int]) -> None:
    if not candidate_ids:
        return
    placeholders = ",".join("?" * len(candidate_ids))
    conn.execute(f"DELETE FROM principals WHERE id IN ({placeholders})", candidate_ids)


def _verify_deleted(conn: sqlite3.Connection, candidate_ids: list[int]) -> None:
    if not candidate_ids:
        return
    placeholders = ",".join("?" * len(candidate_ids))
    remaining = conn.execute(
        f"SELECT COUNT(*) FROM principals WHERE id IN ({placeholders})", candidate_ids
    ).fetchone()[0]
    if remaining != 0:
        raise ClassificationError(
            f"{remaining} candidate id(s) still present in principals after delete"
        )


def _verify_principals_count_delta(
    conn: sqlite3.Connection, count_before: int, candidate_ids: list[int]
) -> None:
    """Exact invariant: deleting exactly the candidate IDs must reduce
    `principals` by exactly len(candidate_ids) — no more, no less. This
    is stronger than _verify_deleted (which only checks the candidate
    IDs themselves are gone): it also catches an unrelated/unexpected
    row being deleted alongside them."""
    count_after = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
    expected = count_before - len(candidate_ids)
    if count_after != expected:
        raise ClassificationError(
            f"principals count after delete = {count_after}, expected "
            f"{expected} (before={count_before}, deleted={len(candidate_ids)}) "
            "— aborting"
        )


def _verify_effective_layer_preserved(conn: sqlite3.Connection, candidate_rows: list[dict]) -> None:
    """Every moved relationship must still be visible through
    effective_principals with its semantic payload (category, job,
    characters) intact — the product-facing result must not change even
    though its storage location did. Deliberately does NOT compare
    `ordering`/require source_order == the old ordering: that number was
    always the legacy writer's synthetic MAX+1 value, not a real IMDb
    fact, and correctly has no equivalent once the credit is honestly
    marked as TMDB-sourced.

    credit_source is asserted to be 'tmdb' (never silently shadowed by a
    distinct canonical row) — by construction this can't happen, since
    classification already requires the candidate's (tconst,nconst) pair
    to be absent from the raw snapshot entirely (checked per-pair, not
    per-category — see _classify_candidate), so no other canonical row
    for that pair can exist to shadow it. The assertion stays as a
    fail-closed guard in case that invariant is ever weakened later.
    """
    for row in candidate_rows:
        match = conn.execute(
            "SELECT job, characters, credit_source FROM effective_principals "
            "WHERE tconst=? AND nconst=? AND category=?",
            (row["tconst"], row["nconst"], row["category"]),
        ).fetchone()
        if not match:
            raise ClassificationError(
                f"candidate id={row['id']} ({row['tconst']},{row['nconst']},"
                f"{row['category']}) no longer appears in effective_principals "
                "after the move — aborting"
            )
        if match["credit_source"] != "tmdb":
            raise ClassificationError(
                f"candidate id={row['id']} ({row['tconst']},{row['nconst']},"
                f"{row['category']}) is shadowed by a canonical row "
                f"(credit_source={match['credit_source']!r}) after the move "
                "— classification invariant violated, aborting"
            )
        if match["job"] != row["job"]:
            raise ClassificationError(
                f"candidate id={row['id']}: job changed from {row['job']!r} "
                f"to {match['job']!r} across the move — aborting"
            )
        if match["characters"] != row["characters"]:
            raise ClassificationError(
                f"candidate id={row['id']}: characters changed from "
                f"{row['characters']!r} to {match['characters']!r} across "
                "the move — aborting"
            )


def apply_plan(plan: Plan, *, db_path: str = DB_PATH) -> dict:
    """Phase 2. Requires --apply at the CLI boundary. Acquires the
    exclusive DB lifecycle lock, revalidates cheaply, and performs the
    move inside one transaction with full rollback on any failure."""
    from db_lifecycle import exclusive_database_rebuild
    from db_migrations import apply_migrations

    with exclusive_database_rebuild(db_path):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            fresh = revalidate_plan(conn, plan)
            if fresh.fingerprint != plan.fingerprint:
                raise ClassificationError(
                    "Database changed while the repair was being planned; rerun."
                )

            apply_migrations(conn)  # ensures v6 exists; no-op if already applied

            if not fresh.candidate_rows:
                log.info("Nothing to move — plan is empty.")
                return {"moved": 0}

            conn.execute("BEGIN IMMEDIATE")
            try:
                principals_count_before = conn.execute(
                    "SELECT COUNT(*) FROM principals"
                ).fetchone()[0]
                _copy_candidates(conn, fresh.candidate_rows)
                _verify_copied(conn, fresh.candidate_rows)
                _delete_candidates(conn, fresh.candidate_ids)
                _verify_deleted(conn, fresh.candidate_ids)
                _verify_principals_count_delta(
                    conn, principals_count_before, fresh.candidate_ids
                )
                _verify_effective_layer_preserved(conn, fresh.candidate_rows)
                conn.commit()
                log.info("Repair committed: moved %d row(s).", len(fresh.candidate_rows))
            except BaseException:
                conn.rollback()
                log.error("Repair failed verification — rolled back, no changes made.")
                raise
        finally:
            conn.close()

    return {"moved": len(fresh.candidate_rows)}


# ── CLI ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="Actually perform the move. Without this flag, only plans and reports (safe).",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    try:
        plan = build_plan(conn)
    finally:
        conn.close()

    log.info("=" * 60)
    log.info("Supplemental-credit repair plan")
    log.info("  Raw principals total : %d", plan.raw_total)
    log.info("  Candidate rows       : %d", len(plan.candidate_rows))
    log.info(
        "  Candidate people     : %d",
        len({r["nconst"] for r in plan.candidate_rows}),
    )
    log.info(
        "  Candidate titles     : %d",
        len({r["tconst"] for r in plan.candidate_rows}),
    )
    log.info("  Plan fingerprint     : %s", plan.fingerprint)
    log.info("=" * 60)

    if not args.apply:
        log.info("Dry run only — no changes made. Re-run with --apply to perform the move.")
        return

    if not plan.candidate_rows:
        log.info("Nothing to move.")
        return

    result = apply_plan(plan)
    log.info("Done. Moved %d row(s) from principals to title_supplemental_credits.", result["moved"])


if __name__ == "__main__":
    from db_lifecycle import DatabaseBusyError

    try:
        main()
    except DatabaseBusyError as e:
        log.error(str(e))
        sys.exit(1)
    except ClassificationError as e:
        log.error(str(e))
        sys.exit(1)

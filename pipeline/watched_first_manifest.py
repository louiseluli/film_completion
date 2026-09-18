"""Watched-first priority program: regenerate the frozen watched
manifest and the W0/W1-Wn completion-batch plan from current DB state.

Deliberately does NOT duplicate CSV<->DB reconciliation -- that already
exists, tracked and tested, in watched_csv.py (preview_import /
apply_import / sync_watched_csv_from_db). This module picks up AFTER
titles.isWatched is authoritative and correct: it answers "given the
current watched set, what does the manifest and batch plan look like,"
which is watched-first-program-specific and has no other home."""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field

CINEMORGUE_KNOWN_CONFLICTS = (
    "tt0273923", "tt0238552", "tt0037453", "tt0496436", "tt1411697", "tt0477080",
)


def _sha_key(tconst: str) -> str:
    return hashlib.sha256(tconst.encode()).hexdigest()


def compute_watched_manifest(conn: sqlite3.Connection) -> dict:
    """Read-only. Returns the frozen watched manifest for the CURRENT
    DB watched set: count, SHA256(tconst)-ordered tconst list, and a
    deterministic manifest fingerprint over that order."""
    rows = conn.execute("SELECT tconst FROM titles WHERE isWatched = 1").fetchall()
    tconsts = sorted((r[0] for r in rows), key=_sha_key)
    manifest_sha256 = hashlib.sha256("|".join(tconsts).encode()).hexdigest()
    return {
        "manifest": "watched_first_frozen_manifest",
        "count": len(tconsts),
        "manifest_sha256": manifest_sha256,
        "ordering": "deterministic SHA256(tconst)",
        "tconsts": tconsts,
    }


@dataclass
class BatchPlan:
    w0: list[str]
    w0_missing_features: list[str]
    w0_non_film: list[str]
    w0_cinemorgue_conflicts: list[str]
    w1n_batches: list[list[str]] = field(default_factory=list)

    @property
    def w1n_total(self) -> int:
        return sum(len(b) for b in self.w1n_batches)


def compute_batch_plan(
    conn: sqlite3.Connection, tconsts: list[str], *,
    batch_size: int = 250, cinemorgue_conflicts: tuple[str, ...] = CINEMORGUE_KNOWN_CONFLICTS,
) -> BatchPlan:
    """Read-only. Splits *tconsts* (expected: a watched manifest's
    tconst list, already SHA256-ordered) into W0 (exceptions: missing
    production features, non-movie/tvMovie titles, known Cinemorgue
    conflicts -- deduplicated) and W1..Wn (everything else, in fixed-
    size batches preserving the input order)."""
    if not tconsts:
        return BatchPlan(w0=[], w0_missing_features=[], w0_non_film=[], w0_cinemorgue_conflicts=[])

    placeholders = ",".join("?" * len(tconsts))
    feat_rows = conn.execute(
        f"SELECT tconst FROM title_features WHERE tconst IN ({placeholders})", tconsts
    ).fetchall()
    has_features = {r[0] for r in feat_rows}
    type_rows = conn.execute(
        f"SELECT tconst, titleType FROM titles WHERE tconst IN ({placeholders})", tconsts
    ).fetchall()
    titletype = {r[0]: r[1] for r in type_rows}

    tconst_set = set(tconsts)
    missing_features = sorted(t for t in tconsts if t not in has_features)
    non_film = sorted(t for t in tconsts if titletype.get(t) not in ("movie", "tvMovie"))
    conflicts_in_scope = sorted(tconst_set & set(cinemorgue_conflicts))

    w0_set = set(missing_features) | set(non_film) | set(conflicts_in_scope)
    w1n = [t for t in tconsts if t not in w0_set]  # preserves input (SHA256) order
    batches = [w1n[i:i + batch_size] for i in range(0, len(w1n), batch_size)]

    return BatchPlan(
        w0=sorted(w0_set),
        w0_missing_features=missing_features,
        w0_non_film=non_film,
        w0_cinemorgue_conflicts=conflicts_in_scope,
        w1n_batches=batches,
    )

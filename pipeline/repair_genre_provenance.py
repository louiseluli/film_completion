"""
pipeline/repair_genre_provenance.py — one-time recovery of TMDB-merged
genre tokens out of the IMDb-canonical `titles.genres` column.

Part 2 Repair R3-2: pipeline/enrich.py's enrich_title() used to merge
IMDb + TMDB genres and write the merged, normalized result back into
titles.genres (fixed in this same batch — see pipeline/genre_facets.py
and enrich.py). This script repairs the historical damage: every title
that was ever enriched (title_enrichment) may have a titles.genres value
that no longer matches its raw IMDb source. Confirmed live (R3-2A audit):
of 2,380 enriched titles, 998 differ from raw IMDb (115 alias-spelling-
only, 883 with additive TMDB genres), 0 missing a raw IMDb genre, 0
unexplained. Every additive genre is provably explained by that title's
own title_enrichment.tmdb_genres — no external data loss risk.

Unlike the credits repair, nothing needs to be copied into a new
provenance table first: title_enrichment.tmdb_genres and
title_wikidata_genres already ARE the source-native provenance stores,
untouched by this repair. This script only:
  1. restores titles.genres to the exact raw IMDb string for every
     title that differs from it (never reconstructed via GENRE_ALIAS —
     the raw value is used directly, avoiding alias-reversal ambiguity);
  2. regenerates the genre_mapping crosswalk (fixed to stop seeding its
     'imdb' rows from live titles.genres — see enrich.py);
  3. rebuilds the derived title_genres effective-facet layer so it
     reflects the restored canonical values plus the same TMDB/Wikidata
     provenance it always had.

Two-phase design (same pattern as repair_supplemental_credits.py):

  Phase 1 (plan) — read-only, no lock. Streams the raw
  title.basics.tsv.gz once for every title_enrichment tconst's raw
  genre string, classifies each, and produces a deterministic, hashable
  plan. Fails closed if any title doesn't fit the expected signature
  (missing a raw IMDb genre, or an additive genre not explained by that
  title's own tmdb_genres) — the whole plan is refused, not just that
  one title.

  Phase 2 (apply) — only runs with --apply. Acquires db_lifecycle's
  EXCLUSIVE lock, cheaply re-validates the plan, and performs the
  canonical UPDATE + genre_mapping regeneration + title_genres rebuild
  as one transaction, with rollback on any failure.

Usage:
    python pipeline/repair_genre_provenance.py            # dry run (default, safe)
    python pipeline/repair_genre_provenance.py --apply    # actually perform the repair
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
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH, RAW_DIR  # noqa: E402
from pipeline.genre_facets import normalize_genre, rebuild_title_genres  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)


class ClassificationError(RuntimeError):
    """A candidate title (or the plan as a whole) failed a safety check.
    Fail-closed: no partial repair is ever performed."""


@dataclass
class Candidate:
    tconst: str
    raw_genres: str | None
    current_genres: str | None
    tmdb_genres_json: str | None
    classification: str


@dataclass
class Plan:
    raw_file_size: int
    raw_file_mtime: int
    candidates: list[Candidate] = field(default_factory=list)
    class_counts: dict[str, int] = field(default_factory=dict)
    fingerprint: str = ""

    @property
    def repairable(self) -> list[Candidate]:
        return [c for c in self.candidates if c.classification in ("ALIAS_ONLY", "ADDITIVE_NON_IMDB")]


# ── Classification ─────────────────────────────────────────────────────

def _tokens(genres_csv: str | None) -> set[str]:
    if not genres_csv or genres_csv == "\\N":
        return set()
    return {g.strip() for g in genres_csv.split(",") if g.strip() and g.strip() != "\\N"}


def _classify(current_genres: str | None, raw_genres: str | None, tmdb_genres_json: str | None) -> str:
    """Returns one of EXACT_RAW / ALIAS_ONLY / ADDITIVE_NON_IMDB /
    MISSING_RAW_GENRE / OTHER_DIFFERENCE. Every additive (normalized,
    non-IMDb) genre must be explained by the title's own stored
    tmdb_genres, or the title is fail-closed as OTHER_DIFFERENCE rather
    than silently classified as a safe TMDB addition."""
    raw_set = _tokens(raw_genres)
    current_set = _tokens(current_genres)

    if current_set == raw_set:
        return "EXACT_RAW"

    raw_norm = {normalize_genre(g) for g in raw_set}
    current_norm = {normalize_genre(g) for g in current_set}

    missing = raw_norm - current_norm
    if missing:
        return "MISSING_RAW_GENRE"

    additive = current_norm - raw_norm
    if additive:
        tmdb_set = set()
        if tmdb_genres_json:
            try:
                tmdb_set = set(json.loads(tmdb_genres_json))
            except (ValueError, TypeError):
                tmdb_set = set()
        tmdb_norm = {normalize_genre(g) for g in tmdb_set}
        unexplained = additive - tmdb_norm
        if unexplained:
            return "OTHER_DIFFERENCE"
        return "ADDITIVE_NON_IMDB"

    if current_norm == raw_norm:
        return "ALIAS_ONLY"

    return "OTHER_DIFFERENCE"


def _compute_fingerprint(candidates: list[Candidate]) -> str:
    parts = [
        f"{c.tconst}|{c.raw_genres}|{c.current_genres}|{c.tmdb_genres_json}"
        for c in candidates
    ]
    return hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()


# ── Phase 1: read-only planning ──────────────────────────────────────

def _raw_titles_path() -> Path:
    return Path(RAW_DIR) / "title.basics.tsv.gz"


def _stream_raw_genres_for_tconsts(path: Path, tconsts: set[str]) -> dict[str, str | None]:
    """Single pass over the raw file, capturing the genres string for
    exactly the requested tconsts.

    Normalizes IMDb's "\\N" null sentinel to None, matching
    pipeline/build_database.py::read_tsv_gz()'s existing convention for
    every canonical field. Confirmed live (R3-2C production incident):
    without this, a genuinely genre-less IMDb title (raw field literally
    "\\N") produced Candidate.raw_genres == "\\N" (the literal string,
    not None) — _apply_canonical_updates() then wrote that literal
    sentinel verbatim into titles.genres, and
    genre_facets.rebuild_title_genres()'s bulk json_each() transform
    choked on it ("\\N" is not a valid JSON escape), aborting the whole
    production transaction. The canonical contract is: raw IMDb "\\N" ->
    titles.genres NULL, never the literal string "\\N" and never "".
    """
    result: dict[str, str | None] = {}
    if not tconsts:
        return result
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        reader = csv_module.DictReader(fh, delimiter="\t", quoting=csv_module.QUOTE_NONE)
        for row in reader:
            tc = row["tconst"]
            if tc in tconsts:
                raw = row.get("genres")
                result[tc] = None if raw == "\\N" else raw
    return result


def build_plan(conn: sqlite3.Connection) -> Plan:
    """Phase 1. Fully read-only. Does not require any lock."""
    path = _raw_titles_path()
    if not path.exists():
        raise FileNotFoundError(f"Raw IMDb titles file not found: {path}")
    stat = path.stat()

    conn.row_factory = sqlite3.Row
    enriched = conn.execute("""
        SELECT te.tconst, t.genres AS current_genres, te.tmdb_genres
        FROM title_enrichment te JOIN titles t ON t.tconst = te.tconst
    """).fetchall()
    tconsts = {r["tconst"] for r in enriched}
    log.info("Titles with enrichment evidence: %d", len(tconsts))

    raw_genres = _stream_raw_genres_for_tconsts(path, tconsts)
    log.info("Raw IMDb genres found for %d/%d titles", len(raw_genres), len(tconsts))

    candidates = []
    class_counts: dict[str, int] = {}
    for r in enriched:
        tc = r["tconst"]
        if tc not in raw_genres:
            raise ClassificationError(
                f"tconst {tc} has title_enrichment evidence but is absent "
                "from the raw IMDb snapshot — aborting"
            )
        raw = raw_genres[tc]
        cls = _classify(r["current_genres"], raw, r["tmdb_genres"])
        class_counts[cls] = class_counts.get(cls, 0) + 1
        candidates.append(Candidate(
            tconst=tc, raw_genres=raw, current_genres=r["current_genres"],
            tmdb_genres_json=r["tmdb_genres"], classification=cls,
        ))

    for cls in ("MISSING_RAW_GENRE", "OTHER_DIFFERENCE"):
        if class_counts.get(cls, 0) > 0:
            offenders = [c.tconst for c in candidates if c.classification == cls][:10]
            raise ClassificationError(
                f"{class_counts[cls]} title(s) classified as {cls} — fails closed, "
                f"refusing to plan any repair. Examples: {offenders}"
            )

    fingerprint = _compute_fingerprint(candidates)
    log.info("Classification: %s", class_counts)
    return Plan(
        raw_file_size=stat.st_size, raw_file_mtime=int(stat.st_mtime),
        candidates=candidates, class_counts=class_counts, fingerprint=fingerprint,
    )


# ── Phase 2: cheap revalidation + apply ──────────────────────────────

def revalidate_plan(conn: sqlite3.Connection, plan: Plan) -> Plan:
    """Re-derive a fresh plan WITHOUT re-streaming the raw file — only a
    cheap mtime/size spot check plus re-querying the current DB-side
    facts for exactly the planned tconsts. Must be called only while the
    exclusive DB lifecycle lock is held."""
    path = _raw_titles_path()
    stat = path.stat()
    if stat.st_size != plan.raw_file_size or int(stat.st_mtime) != plan.raw_file_mtime:
        raise ClassificationError(
            "Raw IMDb source file changed since the plan was built; rerun."
        )

    conn.row_factory = sqlite3.Row
    raw_by_tconst = {c.tconst: c.raw_genres for c in plan.candidates}
    tconsts = list(raw_by_tconst.keys())
    if not tconsts:
        return Plan(
            raw_file_size=plan.raw_file_size, raw_file_mtime=plan.raw_file_mtime,
            candidates=[], class_counts={}, fingerprint=_compute_fingerprint([]),
        )

    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"SELECT te.tconst, t.genres AS current_genres, te.tmdb_genres "
        f"FROM title_enrichment te JOIN titles t ON t.tconst = te.tconst "
        f"WHERE te.tconst IN ({placeholders})",
        tconsts,
    ).fetchall()
    fresh_by_tconst = {r["tconst"]: r for r in rows}

    candidates = []
    class_counts: dict[str, int] = {}
    for tc in tconsts:
        fresh = fresh_by_tconst.get(tc)
        current_genres = fresh["current_genres"] if fresh else None
        tmdb_genres_json = fresh["tmdb_genres"] if fresh else None
        raw = raw_by_tconst[tc]
        cls = _classify(current_genres, raw, tmdb_genres_json)
        class_counts[cls] = class_counts.get(cls, 0) + 1
        candidates.append(Candidate(
            tconst=tc, raw_genres=raw, current_genres=current_genres,
            tmdb_genres_json=tmdb_genres_json, classification=cls,
        ))

    fingerprint = _compute_fingerprint(candidates)
    return Plan(
        raw_file_size=plan.raw_file_size, raw_file_mtime=plan.raw_file_mtime,
        candidates=candidates, class_counts=class_counts, fingerprint=fingerprint,
    )


def _apply_canonical_updates(conn: sqlite3.Connection, repairable: list[Candidate]) -> None:
    for c in repairable:
        conn.execute(
            "UPDATE titles SET genres = ? WHERE tconst = ?",
            (c.raw_genres, c.tconst),
        )


def _verify_canonical_updates(conn: sqlite3.Connection, repairable: list[Candidate]) -> None:
    for c in repairable:
        row = conn.execute("SELECT genres FROM titles WHERE tconst = ?", (c.tconst,)).fetchone()
        if row is None or row[0] != c.raw_genres:
            raise ClassificationError(
                f"tconst {c.tconst}: titles.genres = {row[0] if row else None!r} after "
                f"update, expected {c.raw_genres!r} — aborting"
            )


def _effective_snapshot(conn: sqlite3.Connection, candidates: list[Candidate]) -> dict[str, set[str]]:
    """{tconst: set of lowercased effective genre facets}, computed
    fresh (not read from the possibly-stale title_genres table)."""
    from pipeline.genre_facets import get_effective_genres

    return {
        c.tconst: {g.lower() for g in get_effective_genres(conn, c.tconst)}
        for c in candidates
    }


def _verify_effective_preserved(
    before: dict[str, set[str]], after: dict[str, set[str]], candidates: list[Candidate]
) -> None:
    """The product-facing effective genre SET for every candidate must
    be unchanged by this repair — moving a genre's source from "sitting
    directly in titles.genres" to "titles.genres (IMDb) + tmdb_genres
    (TMDB), recombined by get_effective_genres()" must not change what
    the product shows.

    The pre-repair `before` snapshot is a valid capture of intended
    output specifically because classification (build_plan/
    revalidate_plan) already proved, for exactly this candidate set,
    that current canonical storage contains every raw IMDb genre and
    that every addition is explained by that title's own stored TMDB
    provenance — not because get_effective_genres() is safe to trust
    against an arbitrary, unclassified titles.genres value in general.
    An arbitrarily corrupted titles.genres (extra genres with no
    provenance explanation, or a raw IMDb genre missing) would already
    have been refused by classification long before reaching this
    function — see MISSING_RAW_GENRE/OTHER_DIFFERENCE handling in
    build_plan()/apply_plan()."""
    for c in candidates:
        b = before.get(c.tconst, set())
        a = after.get(c.tconst, set())
        if b != a:
            raise ClassificationError(
                f"tconst {c.tconst}: effective genre facets changed from "
                f"{sorted(b)} to {sorted(a)} across the repair — aborting"
            )


def apply_plan(plan: Plan, *, db_path: str = DB_PATH) -> dict:
    """Phase 2. Requires --apply at the CLI boundary. Acquires the
    exclusive DB lifecycle lock, revalidates cheaply, and performs the
    canonical restoration + genre_mapping regeneration + title_genres
    rebuild inside one transaction with full rollback on any failure."""
    from db_lifecycle import exclusive_database_rebuild
    from pipeline.enrich import populate_genre_mapping

    with exclusive_database_rebuild(db_path):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            fresh = revalidate_plan(conn, plan)
            if fresh.fingerprint != plan.fingerprint:
                raise ClassificationError(
                    "Database changed while the repair was being planned; rerun."
                )
            for cls in ("MISSING_RAW_GENRE", "OTHER_DIFFERENCE"):
                if fresh.class_counts.get(cls, 0) > 0:
                    raise ClassificationError(
                        f"revalidation found {fresh.class_counts[cls]} {cls} title(s) "
                        "— aborting"
                    )

            repairable = fresh.repairable
            if not repairable:
                log.info("Nothing to repair — plan is empty.")
                return {"repaired": 0}

            conn.execute("BEGIN IMMEDIATE")
            try:
                before = _effective_snapshot(conn, fresh.candidates)
                _apply_canonical_updates(conn, repairable)
                _verify_canonical_updates(conn, repairable)
                populate_genre_mapping(conn)
                rebuild_title_genres(conn)
                after = _effective_snapshot(conn, fresh.candidates)
                _verify_effective_preserved(before, after, fresh.candidates)
                conn.commit()
                log.info("Repair committed: restored %d title(s).", len(repairable))
            except BaseException:
                conn.rollback()
                log.error("Repair failed verification — rolled back, no changes made.")
                raise
        finally:
            conn.close()

    return {"repaired": len(repairable)}


# ── CLI ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="Actually perform the repair. Without this flag, only plans and reports (safe).",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    try:
        plan = build_plan(conn)
    finally:
        conn.close()

    log.info("=" * 60)
    log.info("Genre provenance repair plan")
    log.info("  Raw source file      : %s", _raw_titles_path())
    log.info("  Raw file size (bytes): %d", plan.raw_file_size)
    log.info("  Raw file mtime       : %d", plan.raw_file_mtime)
    for cls, count in sorted(plan.class_counts.items()):
        log.info("  %-20s: %d", cls, count)
    log.info("  Titles requiring canonical UPDATE: %d", len(plan.repairable))
    log.info("  Plan fingerprint: %s", plan.fingerprint)
    log.info("=" * 60)

    if not args.apply:
        log.info("Dry run only — no changes made. Re-run with --apply to perform the repair.")
        return

    if not plan.repairable:
        log.info("Nothing to repair.")
        return

    result = apply_plan(plan)
    log.info("Done. Restored %d title(s) to raw IMDb genres.", result["repaired"])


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

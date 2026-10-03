"""Orchestrates checkpoint A2's bounded execution: import the frozen
candidate manifest's IMDb canonical data into film_completion_v2,
fetch the specific missing TMDB/Wikidata/DDD data each candidate
actually needs (per the manifest's own cache_state, never re-fetching
anything already detail_complete or completed_no_data), process the
local Cinemorgue dump for these titles, and sync everything into
Postgres with provenance. No watch-ledger rows are added at any point.

Each phase is independently callable and reports its own counts --
this is meant to be run with `python -m
pipeline.postgres.execute_candidate_batch_a2 <manifest.json>` once,
but a later resume only re-does the phases that didn't finish (every
underlying enrich.py/full_catalog_acquisition.py function is itself
already resume-safe: SOURCE_FAILURE writes nothing, a *_complete state
is never re-fetched).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

import psycopg2

import pipeline.enrich as enrich
from pipeline.full_catalog_acquisition import run_ddd_chunk, run_wikidata_chunk
from pipeline.postgres.build_candidate_manifest_a2 import (
    PINNED_SNAPSHOT_DIR,
    PINNED_SNAPSHOT_ID,
    recheck_watched_before_import,
)
from pipeline.postgres.import_imdb_candidates import import_candidate_titles
from pipeline.postgres.reconcile_enrichment import sync_watched_titles
from config import DATA_DIR

SQLITE_DB = os.path.join(DATA_DIR, "film_completion.db")
CINEMORGUE_SNAPSHOT_ID = "2026-05-04"


def pg_conn():
    return psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])


def sqlite_conn():
    conn = sqlite3.connect(SQLITE_DB)
    conn.row_factory = sqlite3.Row
    return conn


def phase1_import_titles(manifest: list[dict]) -> dict:
    """Re-verifies watched-ledger membership immediately before
    writing (the manifest may have been frozen earlier; the ledger can
    change in between) -- any candidate now watched is skipped, not
    imported as a fresh 'unwatched candidate'."""
    all_tconsts = [e["tconst"] for e in manifest]
    now_watched = recheck_watched_before_import(all_tconsts)
    to_import = [t for t in all_tconsts if t not in now_watched]

    conn = pg_conn()
    report = import_candidate_titles(
        conn, PINNED_SNAPSHOT_DIR, PINNED_SNAPSHOT_ID, to_import,
        datetime.now(timezone.utc).isoformat(),
    )
    conn.close()
    return {
        "requested": len(all_tconsts),
        "skipped_now_watched": sorted(now_watched),
        "imported_to_core_titles": report.tconsts_found_in_basics,
        "missing_from_pinned_snapshot": report.missing_from_basics,
        "people_imported": report.people_imported,
    }


def phase2_enrich_tmdb(manifest: list[dict]) -> dict:
    needing = [e["tconst"] for e in manifest if "tmdb" in e["planned_source_work"]]
    conn = sqlite_conn()
    results = {"attempted": 0, "success": 0, "no_match_or_failure": 0}
    for t in needing:
        results["attempted"] += 1
        outcome = enrich.enrich_title(conn, t)
        if outcome is not None:
            results["success"] += 1
        else:
            results["no_match_or_failure"] += 1
        conn.commit()
    conn.close()
    results["titles"] = needing
    return results


def phase3_enrich_wikidata(manifest: list[dict]) -> dict:
    """run_wikidata_chunk itself filters to wikidata_unattempted and
    splits not-applicable (no wikidata_id -- zero network) from
    eligible (batched fetch) -- passing the FULL candidate list is
    correct and safe; titles already detail_complete/completed_no_data
    are no-ops."""
    all_tconsts = [e["tconst"] for e in manifest]
    conn = sqlite_conn()
    outcomes = run_wikidata_chunk(conn, all_tconsts)
    conn.commit()
    conn.close()
    by_state: dict[str, int] = {}
    for o in outcomes:
        by_state[o.outcome] = by_state.get(o.outcome, 0) + 1
    return {"processed": len(outcomes), "by_state": by_state}


def phase4_enrich_ddd(manifest: list[dict]) -> dict:
    needing = [e["tconst"] for e in manifest if "ddd" in e["planned_source_work"]]
    title_meta = {e["tconst"]: {"primaryTitle": e["title"], "startYear": e["year"]} for e in manifest}
    conn = sqlite_conn()
    outcomes = run_ddd_chunk(conn, needing, title_meta)
    conn.commit()
    conn.close()
    by_state: dict[str, int] = {}
    for o in outcomes:
        by_state[o.outcome] = by_state.get(o.outcome, 0) + 1
    return {"requested": len(needing), "processed": len(outcomes), "by_state": by_state}


def phase5_sync_to_postgres(manifest: list[dict]) -> dict:
    all_tconsts = [e["tconst"] for e in manifest]
    sconn = sqlite_conn()
    pconn = pg_conn()
    report = sync_watched_titles(sconn, pconn, all_tconsts, sources=("tmdb", "wikidata", "ddd"))
    pconn.commit()
    sconn.close()
    pconn.close()
    return report


def phase6_cinemorgue(manifest: list[dict]) -> dict:
    """Local-dump only -- no live Cinemorgue access. resolve_all_pages
    is snapshot-wide (it has to be: a candidate's matching Cinemorgue
    page, if any, can only be found by re-running title/year matching
    now that these titles exist in core.titles for the first time) but
    confirmed matches are never recomputed, and the actual claim/event
    population below is explicitly bounded to this batch's tconsts."""
    from pipeline.postgres.cinemorgue_reconcile import populate_title_page_claims_for_titles, resolve_all_pages

    conn = pg_conn()
    resolve_report = resolve_all_pages(conn, CINEMORGUE_SNAPSHOT_ID)
    conn.commit()

    all_tconsts = [e["tconst"] for e in manifest]
    claims_report = populate_title_page_claims_for_titles(conn, all_tconsts)
    conn.commit()
    conn.close()
    return {"resolve_all_pages": resolve_report, "claims": claims_report}


def run_all(manifest_path: str) -> dict:
    with open(manifest_path) as f:
        manifest = json.load(f)

    t0 = time.time()
    report = {"manifest_path": manifest_path, "manifest_size": len(manifest), "started_at": datetime.now(timezone.utc).isoformat()}

    report["phase1_import"] = phase1_import_titles(manifest)
    report["phase2_tmdb"] = phase2_enrich_tmdb(manifest)
    report["phase3_wikidata"] = phase3_enrich_wikidata(manifest)
    report["phase4_ddd"] = phase4_enrich_ddd(manifest)
    report["phase5_sync"] = phase5_sync_to_postgres(manifest)
    report["phase6_cinemorgue"] = phase6_cinemorgue(manifest)

    report["elapsed_seconds"] = time.time() - t0
    return report


if __name__ == "__main__":
    manifest_path = sys.argv[1]
    out_path = sys.argv[2] if len(sys.argv) > 2 else "candidate_batch_a2_execution_report.json"
    report = run_all(manifest_path)
    with open(out_path, "w") as f:
        json.dump(report, f, indent=2, default=str)
    print(f"Wrote execution report to {out_path}", file=sys.stderr)

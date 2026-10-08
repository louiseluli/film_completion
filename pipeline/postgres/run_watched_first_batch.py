"""Orchestrates one bounded watched-first Cinemorgue-identity batch:
selects the next N watched titles with incomplete coverage (excluding
every previously processed manifest), persists Wikidata cast evidence,
matches it against unresolved mentions, confirms the safe matches
(single nconst, no conflict -- profession implausibility is recorded
but never blocks), reconciles the affected titles, and writes a
before/after report -- the same sequence verified manually for batches
5 and 6, now a single reusable entry point instead of one-off scripts.

Usage:
    python -m pipeline.postgres.run_watched_first_batch <batch_label> [--size 50] [--apply]

Without --apply, only selects the manifest and reports what WOULD be
queried/matched -- never touches the database beyond reads. --apply
performs the real work: Wikidata fetch, persistence, confirmation, and
reconciliation.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re

import psycopg2

from pilot.identity_review import apply_reconciliation, confirm_identity, import_and_confirm_identity
from pipeline.postgres.name_basics_index import lookup_nconst_index
from pipeline.postgres.wikidata_cast_resolve import (
    fetch_cast_statements,
    find_candidate_matches,
    persist_cast_statements,
    profession_review_flag,
)

NAME_BASICS_PATH = "data/raw/imdb_snapshot_2026-09-17/name.basics.tsv.gz"
INDEX_PATH = "data/name_basics_index_2026-09-17.db"
PINNED_SNAPSHOT_ID = "2026-09-17"
MANIFEST_DIR = "pipeline/postgres"


def _previously_processed_tconsts() -> set[str]:
    """Every tconst that has ever appeared in a watched_first_batch*_manifest.json
    in this directory -- the exclusion set, so a new batch never repeats
    a title already worked."""
    seen: set[str] = set()
    for path in glob.glob(os.path.join(MANIFEST_DIR, "watched_first_batch*_manifest.json")):
        with open(path) as f:
            seen |= {row["tconst"] for row in json.load(f)}
    return seen


def select_manifest(cur, size: int) -> list[dict]:
    excluded = _previously_processed_tconsts()
    cur.execute(
        "SELECT t.tconst, t.primary_title, t.start_year, tsa.coverage_state "
        "FROM personal.watch_sessions ws "
        "JOIN core.titles t ON t.tconst = ws.tconst "
        "JOIN cinemorgue.title_snapshot_attempts tsa ON tsa.tconst = t.tconst "
        "WHERE tsa.coverage_state = 'processing_incomplete' "
        "GROUP BY t.tconst, t.primary_title, t.start_year, tsa.coverage_state "
        "ORDER BY t.tconst",
    )
    candidates = [r for r in cur.fetchall() if r[0] not in excluded]
    return [
        {"tconst": t, "title": title, "year": year, "coverage_state_before": cs}
        for t, title, year, cs in candidates[:size]
    ]


def _evidence_snapshot(cur, tconsts: list[str]) -> dict[tuple, dict]:
    """A stable-identity snapshot of cinemorgue.death_events for exactly
    these tconsts, keyed by (nconst, tconst, character_name) -- NOT by
    event_id, which is regenerated (a new, different id) every time
    populate_title_page_claims_for_titles does its full delete-and-
    reinsert rebuild. Comparing two of these snapshots (taken right
    before and right after a reconciliation call) is what lets
    _diff_evidence tell a genuinely NEW fact apart from the SAME fact
    simply being rewritten under a new row id -- the distinction the
    gross claims_inserted/death_events_inserted counts can't make."""
    if not tconsts:
        return {}
    cur.execute(
        "SELECT nconst, tconst, character_name, death_depiction, finality, certainty, canonical_outcome "
        "FROM cinemorgue.death_events WHERE tconst = ANY(%s) AND nconst IS NOT NULL",
        (tconsts,),
    )
    return {
        (nconst, tconst, character_name): {
            "death_depiction": depiction, "finality": finality, "certainty": certainty,
            "canonical_outcome": canonical_outcome,
        }
        for nconst, tconst, character_name, depiction, finality, certainty, canonical_outcome in cur.fetchall()
    }


def _diff_evidence(before: dict[tuple, dict], after: dict[tuple, dict]) -> dict:
    """Gross writes (claims_inserted/death_events_inserted elsewhere in
    this report) count every regenerated row; this counts actual
    change in the stable-identity evidence set instead -- newly
    acquired facts, facts whose classification changed, and facts that
    were simply rewritten unchanged (gross write, zero net effect)."""
    before_keys, after_keys = set(before), set(after)
    newly_acquired = sorted(after_keys - before_keys)
    no_longer_present = sorted(before_keys - after_keys)
    changed = sorted(k for k in (before_keys & after_keys) if before[k] != after[k])
    return {
        "net_evidence_delta": len(after_keys) - len(before_keys),
        "newly_acquired_evidence_count": len(newly_acquired),
        "newly_acquired_evidence": [
            {"nconst": n, "tconst": t, "character_name": c} for n, t, c in newly_acquired
        ],
        "no_longer_present_count": len(no_longer_present),
        "changed_classification_count": len(changed),
        "changed_classifications": [
            {"nconst": n, "tconst": t, "character_name": c, "before": before[(n, t, c)], "after": after[(n, t, c)]}
            for n, t, c in changed
        ],
        "rewritten_unchanged_count": len(before_keys & after_keys) - len(changed),
    }


def before_state(cur, tconsts: list[str]) -> dict:
    cur.execute(
        "SELECT COUNT(DISTINCT (um.mentioned_name, tm.tconst)) FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id WHERE tm.tconst = ANY(%s)",
        (tconsts,),
    )
    unresolved = cur.fetchone()[0]
    cur.execute(
        "SELECT status, COUNT(*) FROM reporting.title_cinemorgue_status WHERE tconst = ANY(%s) GROUP BY status",
        (tconsts,),
    )
    status = dict(cur.fetchall())
    return {"unresolved_mentions": unresolved, "status_distribution": status}


def run_batch(conn, batch_label: str, size: int = 50) -> dict:
    cur = conn.cursor()
    manifest = select_manifest(cur, size)
    tconsts = [m["tconst"] for m in manifest]
    before = before_state(cur, tconsts)

    cur.execute(
        "SELECT tconst, wikidata_id FROM enrichment.wikidata_facts WHERE tconst = ANY(%s) AND wikidata_id IS NOT NULL",
        (tconsts,),
    )
    qid_rows = cur.fetchall()
    tconst_by_qid = {q: t for t, q in qid_rows}
    qids = list(tconst_by_qid.keys())

    bindings = fetch_cast_statements(qids) if qids else []
    persisted = persist_cast_statements(conn, bindings, tconst_by_qid, f"watched_first_{batch_label}") if bindings else 0

    candidates = find_candidate_matches(cur, tconsts)
    confirmed, conflicts, no_imdb_id, rejected_not_in_catalog = [], [], [], []
    for c in candidates:
        if c.conflict:
            conflicts.append({"mentioned_name": c.mentioned_name, "tconst": c.tconst, "nconsts": sorted(c.distinct_nconsts)})
            continue
        nconst = next(iter(c.distinct_nconsts), None)
        if nconst is None:
            no_imdb_id.append({"mentioned_name": c.mentioned_name, "tconst": c.tconst})
            continue
        identity = lookup_nconst_index(INDEX_PATH, NAME_BASICS_PATH, nconst)
        flag = profession_review_flag(identity)
        cur.execute("SELECT wikidata_id FROM enrichment.wikidata_facts WHERE tconst=%s", (c.tconst,))
        qid = cur.fetchone()[0]
        statement = next((h for h in c.hits if h["nconst"] == nconst), {})
        note = (
            f"Confirmed via title-specific evidence ({batch_label}): Wikidata item {qid} "
            f"(tconst {c.tconst}) carries a P161 (cast member) statement for a person labeled "
            f"{c.mentioned_name.split(' (')[0]!r}, which carries P345 (IMDb ID) = {nconst}. "
            f"matched_via={c.matched_via}, statement_rank={statement.get('statement_rank')}. "
            f"Full evidence persisted in enrichment.wikidata_cast_statements. "
            + (f"Review flag: {flag}. " if flag else "")
            + (f"Pinned-catalog identity: professions={identity['professions']}, birth_year={identity['birth_year']}."
               if identity else "Not found in the pinned catalog by nconst lookup (unexpected; review before trusting).")
        )
        cur.execute("SELECT 1 FROM core.persons WHERE nconst=%s", (nconst,))
        if cur.fetchone():
            correction_id = confirm_identity(cur, c.mentioned_name, c.tconst, nconst, note=note)
        else:
            result = import_and_confirm_identity(
                conn, NAME_BASICS_PATH, INDEX_PATH, c.mentioned_name, c.tconst, nconst, PINNED_SNAPSHOT_ID, note=note,
            )
            correction_id = result["correction_id"]
        conn.commit()
        confirmed.append({
            "mentioned_name": c.mentioned_name, "tconst": c.tconst, "nconst": nconst,
            "correction_id": correction_id, "profession_flag": flag,
        })

    recon_tconsts = sorted({c["tconst"] for c in confirmed})
    evidence_before = _evidence_snapshot(cur, recon_tconsts)
    diff = apply_reconciliation(conn, recon_tconsts) if recon_tconsts else None
    evidence_after = _evidence_snapshot(cur, recon_tconsts)
    evidence_diff = _diff_evidence(evidence_before, evidence_after)

    after = before_state(cur, tconsts)

    report = {
        "batch_label": batch_label, "manifest_size": len(manifest),
        "wikidata_qids_available": len(qid_rows), "wikidata_cast_statements_persisted": persisted,
        "candidate_matches_found": len(candidates), "conflicts_detected": len(conflicts),
        "no_imdb_id_on_statement": len(no_imdb_id),
        "unique_identities_confirmed": len(confirmed), "confirmed": confirmed,
        "conflicts": conflicts,
        "reconciliation_gross_writes": diff["reconcile_report"] if diff else None,
        "evidence_net_diff": evidence_diff,
        "before": before, "after": after,
        "net_unresolved_mentions_removed": before["unresolved_mentions"] - after["unresolved_mentions"],
    }
    with open(os.path.join(MANIFEST_DIR, f"watched_first_{batch_label}_manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2)
    with open(os.path.join(MANIFEST_DIR, f"watched_first_{batch_label}_report.json"), "w") as f:
        json.dump(report, f, indent=2, default=str)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("batch_label")
    parser.add_argument("--size", type=int, default=50)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    if not re.fullmatch(r"[a-z0-9_]+", args.batch_label):
        raise SystemExit("batch_label must be lowercase alnum/underscore only")

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    if not args.apply:
        cur = conn.cursor()
        manifest = select_manifest(cur, args.size)
        print(json.dumps({"would_select": len(manifest), "tconsts": [m["tconst"] for m in manifest]}, indent=2))
    else:
        report = run_batch(conn, args.batch_label, args.size)
        print(json.dumps({k: v for k, v in report.items() if k not in ("confirmed", "conflicts")}, indent=2, default=str))

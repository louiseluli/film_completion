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
    """Every tconst that has ever appeared in a watched_first_*_manifest.json
    in this directory -- the exclusion set, so a new batch never repeats
    a title already worked. Deliberately NOT anchored to the literal
    substring "batch" -- a real bug found and fixed this round: the
    glob used to be "watched_first_batch*_manifest.json", which
    silently stopped matching the moment batch labels were changed to
    "watched_identity_N" (to avoid confusion with the paused full-
    catalog Batch 13), so that manifest's titles were not being
    excluded from the next run at all."""
    seen: set[str] = set()
    for path in glob.glob(os.path.join(MANIFEST_DIR, "watched_first_*_manifest.json")):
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


def _unresolved_mention_keys(cur, tconsts: list[str]) -> set[tuple]:
    """(source_page_id, mentioned_name, character_name) -- identifies ONE
    specific mention on ONE specific page, content-stable across a
    destructive rebuild (the mention's own row id is not, so it is
    never used here)."""
    if not tconsts:
        return set()
    cur.execute(
        "SELECT um.source_page_id, um.mentioned_name, um.character_name "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE tm.tconst = ANY(%s)",
        (tconsts,),
    )
    return {(row[0], row[1], row[2]) for row in cur.fetchall()}


def _claim_snapshot(cur, tconsts: list[str]) -> dict[tuple, dict]:
    """cinemorgue.outcome_claims (ONE source assertion -- one page's
    text about one character) keyed by (source_page_id, nconst,
    character_name, original_text_excerpt), NOT claim_id, which is
    regenerated on every destructive rebuild just like event_id. The
    excerpt is part of the key because the same page can carry more
    than one distinct assertion about the same character (e.g. a
    title-page bullet AND that same actor's own person-page
    paragraph) -- both must stay visible as separate source
    assertions, never merged into one key."""
    if not tconsts:
        return {}
    cur.execute(
        "SELECT source_page_id, nconst, tconst, character_name, original_text_excerpt, "
        "outcome_claimed FROM cinemorgue.outcome_claims WHERE tconst = ANY(%s)",
        (tconsts,),
    )
    out = {}
    for source_page_id, nconst, tconst, character_name, excerpt, outcome in cur.fetchall():
        out[(source_page_id, nconst, character_name, excerpt)] = {"tconst": tconst, "outcome_claimed": outcome}
    return out


def _event_snapshot(cur, tconsts: list[str]) -> dict[tuple, dict]:
    """cinemorgue.death_events keyed by (nconst, tconst, character_name,
    event_sequence) -- NOT by event_id (regenerated every rebuild) and
    NOT by (nconst, tconst, character_name) alone, which silently
    collapses a character with more than one recorded incident onto a
    single dict entry. event_sequence is the schema's own field for
    distinguishing multiple incidents of the same character
    (cinemorgue.death_events.event_sequence) -- always 1 in current
    production data (reconciliation currently clusters every claim
    about a character into one event), but the key includes it anyway
    so a future second incident is never silently merged into or
    overwritten by the first (see
    tests/test_run_watched_first_batch.py::TestEventSnapshot for a
    constructed two-event fixture proving this)."""
    if not tconsts:
        return {}
    cur.execute(
        "SELECT nconst, tconst, character_name, event_sequence, death_depiction, finality, "
        "certainty, canonical_outcome FROM cinemorgue.death_events WHERE tconst = ANY(%s) AND nconst IS NOT NULL",
        (tconsts,),
    )
    out = {}
    for nconst, tconst, character_name, event_sequence, depiction, finality, certainty, outcome in cur.fetchall():
        out[(nconst, tconst, character_name, event_sequence)] = {
            "death_depiction": depiction, "finality": finality, "certainty": certainty, "canonical_outcome": outcome,
        }
    return out


def _diff_accounting(
    before_unresolved: set[tuple], before_claims: dict, after_claims: dict,
    before_events: dict, after_events: dict,
) -> dict:
    """Six separately-reported figures, at the correct granularity for
    each (point 3 of this round's correction): identity resolution is a
    (mention) fact, a source assertion is a (page, character, text)
    fact, and a canonical event is a (character, incident) fact -- none
    of these three layers is a stand-in for another, and collapsing
    them (the prior round's 26/14/24 "newly acquired evidence" figures)
    obscured which layer actually changed.

    - newly_attributable_existing_source_assertions: a claim that is
      new in outcome_claims this pass, but whose (page, character) was
      ALREADY a known, unresolved mention before this pass -- the text
      was always there, it just didn't have a confirmed identity
      attached yet.
    - new_source_assertions_acquired: a claim that is new in
      outcome_claims this pass AND whose (page, character) was NOT a
      previously-known unresolved mention either -- content genuinely
      entering scope for the first time (e.g. a person page reprocessed
      for the first time because its person only just became relevant
      to one of these titles).
    - added/removed/reclassified canonical events: the death_events
      layer, diffed at (nconst, tconst, character_name, event_sequence)
      granularity so a character's second incident is never hidden by
      (or silently overwrites) their first."""
    before_unresolved_page_char = {(sp, char) for (sp, _name, char) in before_unresolved}

    before_claim_keys, after_claim_keys = set(before_claims), set(after_claims)
    new_claim_keys = sorted(after_claim_keys - before_claim_keys, key=str)
    newly_attributable, new_assertions = [], []
    for key in new_claim_keys:
        source_page_id, nconst, character_name, excerpt = key
        entry = {"source_page_id": source_page_id, "nconst": nconst, "character_name": character_name,
                  "tconst": after_claims[key]["tconst"], "excerpt": excerpt}
        if (source_page_id, character_name) in before_unresolved_page_char:
            newly_attributable.append(entry)
        else:
            new_assertions.append(entry)

    before_event_keys, after_event_keys = set(before_events), set(after_events)
    added_events = sorted(after_event_keys - before_event_keys, key=str)
    removed_events = sorted(before_event_keys - after_event_keys, key=str)
    common_events = before_event_keys & after_event_keys
    reclassified = sorted((k for k in common_events if before_events[k] != after_events[k]), key=str)

    return {
        "newly_attributable_existing_source_assertions_count": len(newly_attributable),
        "newly_attributable_existing_source_assertions": newly_attributable,
        "new_source_assertions_acquired_count": len(new_assertions),
        "new_source_assertions_acquired": new_assertions,
        "canonical_events_added_count": len(added_events),
        "canonical_events_added": [
            {"nconst": n, "tconst": t, "character_name": c, "event_sequence": s} for n, t, c, s in added_events
        ],
        "canonical_events_removed_count": len(removed_events),
        "canonical_events_removed": [
            {"nconst": n, "tconst": t, "character_name": c, "event_sequence": s} for n, t, c, s in removed_events
        ],
        "reclassified_events_count": len(reclassified),
        "reclassified_events": [
            {"nconst": n, "tconst": t, "character_name": c, "event_sequence": s,
             "before": before_events[(n, t, c, s)], "after": after_events[(n, t, c, s)]}
            for n, t, c, s in reclassified
        ],
        "events_rewritten_unchanged_count": len(common_events) - len(reclassified),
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
    before_unresolved = _unresolved_mention_keys(cur, recon_tconsts)
    before_claims = _claim_snapshot(cur, recon_tconsts)
    before_events = _event_snapshot(cur, recon_tconsts)
    diff = apply_reconciliation(conn, recon_tconsts) if recon_tconsts else None
    after_claims = _claim_snapshot(cur, recon_tconsts)
    after_events = _event_snapshot(cur, recon_tconsts)
    accounting = _diff_accounting(before_unresolved, before_claims, after_claims, before_events, after_events)

    after = before_state(cur, tconsts)

    report = {
        "batch_label": batch_label, "manifest_size": len(manifest),
        "wikidata_qids_available": len(qid_rows), "wikidata_cast_statements_persisted": persisted,
        "candidate_matches_found": len(candidates), "conflicts_detected": len(conflicts),
        "no_imdb_id_on_statement": len(no_imdb_id),
        "newly_resolved_identities_count": len(confirmed), "newly_resolved_identities": confirmed,
        "conflicts": conflicts,
        "reconciliation_gross_writes": diff["reconcile_report"] if diff else None,
        "evidence_accounting": accounting,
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
        summary_keys = ("newly_resolved_identities", "conflicts", "evidence_accounting")
        print(json.dumps({k: v for k, v in report.items() if k not in summary_keys}, indent=2, default=str))

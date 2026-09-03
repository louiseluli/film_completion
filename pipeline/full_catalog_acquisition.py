"""pipeline/full_catalog_acquisition.py — reusable, resume-safe
full-catalog acquisition primitives, promoted from the Batch 8/9
scratch runners after Wave 5 (Batch 9) independently reproduced the
same bug three times: a batch-fetch network helper
(`fetch_cinemorgue_page_lookups_batch` / `fetch_title_ddd_batch` /
`fetch_titles_wikidata_batch`) knows nothing about prior attempts, so a
hand-written per-wave runner that forgets to check durable source state
before calling it will blindly re-fetch already-completed titles on
every resume. This module centralizes that check ONCE per source
instead of leaving it to be reimplemented (and re-forgotten) by every
new batch script.

Deliberately NOT included here: disk/git preflight, catalog-identity
verification, cohort construction against a controller-specified prior-
manifest union, and CLI/argparse wiring. Those are legitimately
per-wave/per-controller-order concerns (exact disk floors, exact prior
union, exact evidence directory) that have varied every batch this
program has run — baking them in here would just recreate the same
one-script-per-wave brittleness this module exists to end. What
belongs here is the part that must NEVER vary between waves: the
resume-safety contract and the fetch/persist composition shape for
each accelerated source.

Every function takes a `sqlite3.Connection` explicitly rather than
opening its own — callers control the ONE-writer discipline (a single
connection, reused serially across a whole chunk/wave) rather than this
module deciding it."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from pipeline.cinemorgue import (
    CINEMORGUE_LOOKUP_SOURCE_FAILURE,
    CINEMORGUE_TITLE_SOURCE_FAILURE,
    fetch_cinemorgue_page_lookups_batch,
    persist_cinemorgue_lookup_result,
)
from pipeline.enrich import (
    DDD_LOOKUP_SOURCE_FAILURE,
    collect_wikidata_label_qids,
    enrich_title_wikidata,
    fetch_title_ddd_batch,
    fetch_titles_wikidata_batch,
    persist_title_ddd_result,
    persist_title_wikidata_result,
    wikidata_get_labels,
)
from pipeline.source_status import cinemorgue_title_state, ddd_state, wikidata_full_state

# ── Durable "already done, zero network calls needed" state sets ──────
# A title/QID in one of these states must never be re-fetched. Anything
# else (including a prior SOURCE_FAILURE, which is deliberately never
# recorded durably) remains eligible and will be retried.
CINEMORGUE_DONE_STATES = frozenset({"matched", "no_match"})
DDD_DONE_STATES = frozenset({"matched", "no_match"})
WIKIDATA_DONE_STATES = frozenset({
    "full_success_with_data", "full_success_empty", "not_applicable",
})


def filter_unattempted(conn: sqlite3.Connection, tconsts: list[str], state_fn, done_states: frozenset) -> list[str]:
    """The central resume-safety primitive. Returns only the tconsts
    whose current durable state (via `state_fn(conn, tconst)`) is NOT
    in `done_states` — i.e., titles a batch-fetch call is actually
    allowed to touch. Calling this before every fetch, for every
    source, is the fix for all three Wave-5 resume bugs at once."""
    return [t for t in tconsts if state_fn(conn, t) not in done_states]


def cinemorgue_unattempted(conn: sqlite3.Connection, tconsts: list[str]) -> list[str]:
    return filter_unattempted(conn, tconsts, cinemorgue_title_state, CINEMORGUE_DONE_STATES)


def ddd_unattempted(conn: sqlite3.Connection, tconsts: list[str]) -> list[str]:
    return filter_unattempted(conn, tconsts, ddd_state, DDD_DONE_STATES)


def wikidata_unattempted(conn: sqlite3.Connection, tconsts: list[str]) -> list[str]:
    return filter_unattempted(conn, tconsts, wikidata_full_state, WIKIDATA_DONE_STATES)


# ── Per-source fetch+persist composition, resume-safety built in ──────

@dataclass(frozen=True)
class ChunkOutcome:
    """Uniform per-title outcome record across all three sources, so a
    caller's evidence/hygiene code doesn't need source-specific
    branching to summarize results."""
    tconst: str
    outcome: str  # a source's own durable-state string, or "source_failure"
    persisted: bool  # False for source_failure -- never durably recorded


def persist_cinemorgue_results(conn: sqlite3.Connection, fetched: dict) -> list[ChunkOutcome]:
    """Persist-only half of the Cinemorgue chunk contract: `fetched`
    maps tconst -> CinemorguePageLookupResult (or an equivalent object/
    dict with a `.status`/`["status"]` and `.page_name`/`["page_name"]`
    shape, e.g. reconstructed from a durable spool). Never re-fetches.
    Split out so a caller that fetched separately (e.g. a concurrent
    producer thread) can persist without a redundant network call."""
    results: list[ChunkOutcome] = []
    for tconst, lookup in fetched.items():
        status = lookup.status if hasattr(lookup, "status") else lookup["status"]
        if status == CINEMORGUE_LOOKUP_SOURCE_FAILURE:
            results.append(ChunkOutcome(tconst, "source_failure", persisted=False))
            continue
        outcome = persist_cinemorgue_lookup_result(conn, tconst, lookup)
        results.append(ChunkOutcome(tconst, outcome, persisted=True))
    return results


def run_cinemorgue_chunk(
    conn: sqlite3.Connection, tconsts: list[str], title_meta: dict, *, max_workers: int = 2,
) -> list[ChunkOutcome]:
    """Resume-safe Cinemorgue chunk: filters to unattempted titles,
    batch-fetches (max_workers hard-capped at 2 by
    fetch_cinemorgue_page_lookups_batch itself), then persists serially
    on `conn` via persist_cinemorgue_results. `title_meta` maps
    tconst -> {"primaryTitle": ..., "startYear": ...}."""
    to_fetch = cinemorgue_unattempted(conn, tconsts)
    if not to_fetch:
        return []
    titles_for_fetch = [
        (t, title_meta[t]["primaryTitle"], title_meta[t].get("originalTitle"), title_meta[t]["startYear"])
        for t in to_fetch
    ]
    fetched = fetch_cinemorgue_page_lookups_batch(titles_for_fetch, max_workers=max_workers)
    return persist_cinemorgue_results(conn, fetched)


def persist_ddd_results(conn: sqlite3.Connection, fetched: dict) -> list[ChunkOutcome]:
    """Persist-only half of the DDD chunk contract: `fetched` maps
    tconst -> DDDLookupResult (or equivalent). Never re-fetches."""
    results: list[ChunkOutcome] = []
    for tconst, result in fetched.items():
        status = result.status if hasattr(result, "status") else result["status"]
        if status == DDD_LOOKUP_SOURCE_FAILURE:
            results.append(ChunkOutcome(tconst, "source_failure", persisted=False))
            continue
        persist_title_ddd_result(conn, tconst, result)
        results.append(ChunkOutcome(tconst, status, persisted=True))
    return results


def run_ddd_chunk(
    conn: sqlite3.Connection, tconsts: list[str], title_meta: dict, *, max_workers: int = 2,
) -> list[ChunkOutcome]:
    """Resume-safe DDD chunk. `title_meta` maps tconst -> {"primaryTitle": ..., "startYear": ...}."""
    to_fetch = ddd_unattempted(conn, tconsts)
    if not to_fetch:
        return []
    titles_for_fetch = [(t, title_meta[t]["primaryTitle"], title_meta[t]["startYear"]) for t in to_fetch]
    fetched = fetch_title_ddd_batch(titles_for_fetch, max_workers=max_workers)
    return persist_ddd_results(conn, fetched)


def persist_wikidata_not_applicable(conn: sqlite3.Connection, tconsts: list[str]) -> list[ChunkOutcome]:
    """Persist-only path for titles with no wikidata_id at all -- zero
    network, existing single-title contract."""
    results: list[ChunkOutcome] = []
    for tconst in tconsts:
        enrich_title_wikidata(conn, tconst, sync_effective_genres=False)
        results.append(ChunkOutcome(tconst, wikidata_full_state(conn, tconst), persisted=True))
    return results


def persist_wikidata_results(
    conn: sqlite3.Connection, entities: dict, failed_qids, qid_to_tconst: dict,
    *, prefetched_labels: dict[str, str] | None = None,
) -> list[ChunkOutcome]:
    """Persist-only half of the Wikidata eligible-QID contract.
    `entities`/`failed_qids` are exactly `fetch_titles_wikidata_batch`'s
    return shape (or a JSON-round-tripped equivalent -- `failed_qids`
    may be a list here, not just a set). Never re-fetches entities.

    `prefetched_labels` (Batch 10.1): the deduplicated label map for
    every QID referenced across this whole batch's entities, resolved
    ONCE by the caller (see run_wikidata_chunk) instead of leaving
    persist_title_wikidata_result to make its own up-to-4-HTTP-calls-
    per-title label fetch (measured at 604 label requests for 500
    titles -- 98.4% of all Wikidata HTTP traffic, zero cross-title
    caching). Passing it through makes this function's persistence
    genuinely zero-HTTP, matching its own name. `None` preserves the
    old per-title live-fetch behavior for any caller that hasn't been
    updated to prefetch (e.g. a not-yet-updated spool payload).

    Batch 9 hardening preserved: a QID present in `entities` with value
    None is treated identically to a QID in `failed_qids` -- both are
    SOURCE_FAILURE, never persisted, never durably recorded."""
    failed_qids = set(failed_qids)
    results: list[ChunkOutcome] = []
    for qid, tconst in qid_to_tconst.items():
        if qid in failed_qids or entities.get(qid) is None:
            results.append(ChunkOutcome(tconst, "source_failure", persisted=False))
            continue
        persist_title_wikidata_result(
            conn, tconst, entities[qid], full_table_installed=True, sync_effective_genres=False,
            prefetched_labels=prefetched_labels,
        )
        results.append(ChunkOutcome(tconst, wikidata_full_state(conn, tconst), persisted=True))
    return results


def run_wikidata_chunk(
    conn: sqlite3.Connection, tconsts: list[str],
) -> list[ChunkOutcome]:
    """Resume-safe Wikidata chunk. Splits into not-applicable (no
    wikidata_id -- handled via the existing single-title contract, zero
    network) and eligible (batched fetch, up to 50 QIDs/request), then
    persists via persist_wikidata_not_applicable / persist_wikidata_results.

    Batch 10.1: collects every label QID referenced across the whole
    chunk's fetched entities and resolves them ONCE (deduplicated)
    before persisting, instead of persist_title_wikidata_result doing
    its own per-title, uncached label fetch -- the confirmed root cause
    of Batch 10's Wikidata degradation (604 label HTTP calls for 500
    titles vs 10 entity calls).

    Batch 9 hardening: a QID present in a successful batch response but
    individually None (`entities.get(qid) is None`) is treated
    identically to `qid in failed_qids` -- both are SOURCE_FAILURE,
    never persisted, never durably recorded. This was the exact
    uncaught-crash gap found live in Wave 5; centralizing it here means
    no future runner can reintroduce it by hand-writing this check
    (or forgetting to)."""
    to_fetch = wikidata_unattempted(conn, tconsts)
    if not to_fetch:
        return []

    qid_to_tconst: dict[str, str] = {}
    na_tconsts: list[str] = []
    for tconst in to_fetch:
        row = conn.execute("SELECT wikidata_id FROM title_enrichment WHERE tconst=?", (tconst,)).fetchone()
        if row and row["wikidata_id"]:
            qid_to_tconst[row["wikidata_id"]] = tconst
        else:
            na_tconsts.append(tconst)

    results = persist_wikidata_not_applicable(conn, na_tconsts)
    if not qid_to_tconst:
        return results

    entities, failed_qids = fetch_titles_wikidata_batch(list(qid_to_tconst.keys()))

    label_qids: set[str] = set()
    for entity in entities.values():
        if entity is not None:
            label_qids |= collect_wikidata_label_qids(entity)
    prefetched_labels = wikidata_get_labels(list(label_qids)) if label_qids else {}

    results.extend(persist_wikidata_results(
        conn, entities, failed_qids, qid_to_tconst, prefetched_labels=prefetched_labels,
    ))
    return results


def chunked(items: list, size: int) -> list[list]:
    """Split `items` into consecutive slices of at most `size`."""
    return [items[i:i + size] for i in range(0, len(items), size)]

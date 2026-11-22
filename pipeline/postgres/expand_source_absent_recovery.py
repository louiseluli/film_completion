"""Point 4 of this round's third correction: expands recovery beyond
the two already-imported cases (Young and Innocent, Diabolique) to a
bounded, reproducible sample of 50 watched source_absent titles, using
the tightened pipeline (source_absent_audit.py + cinemorgue_reconcile's
extra_person_page_ids extension), and builds a reason-based queue for
the titles this pass still can't resolve.

Sampling method (deterministic, documented, never re-randomized): for
each decade bucket present among watched source_absent titles, a fixed
quota (proportional to that bucket's share of the whole pool, floored
at 1) is drawn; within a decade, candidates are ordered by (their
first IMDb genre alphabetically, tconst) and taken by even stride
across that list -- so the sample spans both decades and genres by
construction, not by chance, and the exact same input always produces
the exact same sample.

Only CONFIRMED (recoverable_matching_gap) findings are imported, via
the same apply_reconciliation(extra_person_page_ids=...) path point 1
used -- never a guess from resemblance alone. unresolved_possible_match
candidates are preserved, not imported, and go into the review queue
with the specific reason the search couldn't confirm them.
"""
from __future__ import annotations

import json

from pilot.identity_review import apply_reconciliation
from pipeline.postgres.cinemorgue_resolve import resolve_title_page
from pipeline.postgres.source_absent_audit import (
    AUDIT_RESOLVER_VERSION, PRIOR_AUDIT_RESOLVER_VERSION, _candidate_pages, audit_title,
)

SAMPLE_SIZE = 50
EXCLUDE_TCONSTS = {"tt0029811", "tt0046911"}   # already recovered/imported in point 1


def _decade_quotas(cur, size: int = SAMPLE_SIZE, exclude: frozenset = frozenset()) -> dict[int, int]:
    cur.execute("""
        SELECT (t.start_year / 10) * 10 AS decade, COUNT(DISTINCT t.tconst)
        FROM personal.watch_sessions ws
        JOIN core.titles t ON t.tconst = ws.tconst
        JOIN cinemorgue.title_snapshot_attempts tsa ON tsa.tconst = t.tconst
        WHERE tsa.coverage_state = 'source_absent' AND t.start_year IS NOT NULL
          AND NOT (t.tconst = ANY(%s))
        GROUP BY 1 ORDER BY 1
    """, (sorted(exclude | EXCLUDE_TCONSTS),))
    counts = dict(cur.fetchall())
    total = sum(counts.values())
    quotas = {decade: max(1, round(size * count / total)) for decade, count in counts.items()}
    # Trim/pad to exactly SAMPLE_SIZE, adjusting the largest decades
    # first (deterministic: by decade value descending, so the same
    # input always adjusts the same way).
    diff = size - sum(quotas.values())
    for decade in sorted(quotas, key=lambda d: -counts[d]):
        if diff == 0:
            break
        step = 1 if diff > 0 else -1
        if quotas[decade] + step >= 1:
            quotas[decade] += step
            diff -= step
    return quotas


def _sample_for_decade(cur, decade: int, quota: int, exclude: frozenset = frozenset()) -> list[str]:
    cur.execute("""
        SELECT t.tconst, COALESCE(MIN(g.genre), 'zzz_none') AS first_genre
        FROM personal.watch_sessions ws
        JOIN core.titles t ON t.tconst = ws.tconst
        JOIN cinemorgue.title_snapshot_attempts tsa ON tsa.tconst = t.tconst
        LEFT JOIN core.title_genres_imdb g ON g.tconst = t.tconst
        WHERE tsa.coverage_state = 'source_absent' AND (t.start_year / 10) * 10 = %s
        GROUP BY t.tconst ORDER BY first_genre, t.tconst
    """, (decade,))
    ordered = [r[0] for r in cur.fetchall() if r[0] not in EXCLUDE_TCONSTS and r[0] not in exclude]
    if not ordered or quota <= 0:
        return []
    if quota >= len(ordered):
        return ordered
    stride = len(ordered) / quota
    return [ordered[int(i * stride)] for i in range(quota)]


def build_sample(cur, size: int = SAMPLE_SIZE, exclude: frozenset = frozenset()) -> list[str]:
    quotas = _decade_quotas(cur, size, exclude)
    sample: list[str] = []
    for decade in sorted(quotas):
        sample.extend(_sample_for_decade(cur, decade, quotas[decade], exclude))
    return sample[:size]


_REASON_LABELS = (
    "absent_supplemental_credit", "missing_imdb_crosslink", "conflicting_identity",
    "actor_page_alias_unconfirmed", "ambiguous_character_or_person_attribution", "insufficient_evidence",
)


def _classify_unresolved_mention_reason(cur, mentioned_name: str, tconst: str, character_name: str | None) -> str:
    """One reason per unresolved mention, for the reason-based queue --
    never a generic 'still unresolved' bucket. Mapped from
    cinemorgue.person_identity_candidates.evidence_type's real,
    verified-live vocabulary (multiple_knownfor_matches,
    name_candidates_without_knownfor_match, no_match_among_title_principals,
    no_name_candidate_in_name_basics, manual_review,
    unique_knownfor_match), never guessed from the label alone."""
    if character_name and "/" in character_name:
        return "ambiguous_character_or_person_attribution"
    cur.execute(
        "SELECT resolved, evidence_type FROM cinemorgue.person_identity_candidates "
        "WHERE mentioned_name=%s AND tconst=%s", (mentioned_name, tconst),
    )
    candidate = cur.fetchone()
    if candidate is None:
        return "insufficient_evidence"
    resolved, evidence_type = candidate
    if evidence_type == "no_name_candidate_in_name_basics":
        return "missing_imdb_crosslink"
    if evidence_type in ("multiple_knownfor_matches", "manual_review") and not resolved:
        return "conflicting_identity"
    if evidence_type == "name_candidates_without_knownfor_match":
        return "absent_supplemental_credit"
    if evidence_type == "no_match_among_title_principals":
        return "insufficient_evidence"
    return "insufficient_evidence"


def build_unresolved_reason_queue(cur, limit: int = 500) -> dict:
    """For the watched cohort's currently-unresolved mentions: one
    reason per (mentioned_name, tconst) pair, aggregated -- so the
    1,194-mention backlog is actually actionable instead of one opaque
    count."""
    cur.execute(
        "SELECT DISTINCT um.mentioned_name, tm.tconst, um.character_name "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "JOIN personal.watch_sessions ws ON ws.tconst = tm.tconst "
        "ORDER BY tm.tconst, um.mentioned_name LIMIT %s", (limit,),
    )
    rows = cur.fetchall()
    by_reason: dict[str, list[dict]] = {r: [] for r in _REASON_LABELS}
    for mentioned_name, tconst, character_name in rows:
        reason = _classify_unresolved_mention_reason(cur, mentioned_name, tconst, character_name)
        by_reason[reason].append({"mentioned_name": mentioned_name, "tconst": tconst, "character_name": character_name})
    return {"sampled": len(rows), "counts_by_reason": {k: len(v) for k, v in by_reason.items()}, "by_reason": by_reason}


def process_title(conn, cur, tconst: str, candidate_pages) -> dict:
    """Audits ONE title and, only for a confirmed recoverable gap, links
    and imports through the existing resolver/reconciliation path."""
    result = audit_title(cur, tconst, candidate_pages=candidate_pages)
    if result["classification"] != "recoverable_matching_gap":
        return result
    extra_person_page_ids = [h["person_page_id"] for h in result["actor_page_hits"] if h["confirmed"]]
    # A confirmed TITLE-page match has no cinemorgue.title_matches row yet
    # (that's WHY the title is source_absent) -- link it through the
    # existing, already-tested cinemorgue_resolve.resolve_title_page for
    # exactly this one verified page, never a sweep, before reconciling.
    title_links_created = []
    for m in result["title_page_candidates"]:
        # `confirmed` = year-confirmed AND independently corroborated
        # (embedded IMDb id / cast overlap, or no competing same-title+
        # year film) -- title+year alone only ever generated the candidate.
        if not m["confirmed"]:
            continue
        page_id = m["redirect_target_page_id"] if m["is_redirect"] else m["page_id"]
        cur.execute("SELECT 1 FROM cinemorgue.title_matches WHERE source_page_id=%s", (page_id,))
        if cur.fetchone():
            continue
        cur.execute("SELECT page_title, raw_wikitext FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
        page_title, wikitext = cur.fetchone()
        link = resolve_title_page(cur, page_id, page_title, wikitext)
        conn.commit()
        title_links_created.append({"page_id": page_id, "page_title": page_title, "match": link})

    # Only proceed for links the resolver ITSELF confirmed as 'matched' to
    # THIS tconst -- never trust the audit's confirmation alone if the
    # resolver's own independent logic disagreed.
    confirmed_links = [
        lk for lk in title_links_created
        if lk["match"]["match_status"] == "matched" and lk["match"]["tconst"] == tconst
    ]
    result["title_links_rejected_by_resolver"] = [lk for lk in title_links_created if lk not in confirmed_links]
    if extra_person_page_ids or confirmed_links:
        diff = apply_reconciliation(conn, [tconst], extra_person_page_ids=extra_person_page_ids)
        result["imported"] = True
        result["title_links_created"] = confirmed_links
        result["reconcile_report"] = diff["reconcile_report"]
        result["before_after"] = {"before": diff["before"], "after": diff["after"]}
    else:
        result["imported"] = False
    return result


def run(conn) -> dict:
    """Original one-shot 50-title sample (kept for reproducibility of the
    earlier round's result file); batches use run_batch below."""
    cur = conn.cursor()
    sample = build_sample(cur)
    candidate_pages = _candidate_pages(cur)
    recovered, unresolved_leads, no_evidence = [], [], []
    for tconst in sample:
        result = process_title(conn, cur, tconst, candidate_pages)
        {"recoverable_matching_gap": recovered, "unresolved_possible_match": unresolved_leads}.get(
            result["classification"], no_evidence).append(result)
    reason_queue = build_unresolved_reason_queue(cur)
    return {
        "sample_size": len(sample), "sample_tconsts": sample,
        "recovered_count": len(recovered), "recovered": recovered,
        "unresolved_leads_count": len(unresolved_leads), "unresolved_leads": unresolved_leads,
        "no_evidence_count": len(no_evidence),
        "unresolved_mentions_reason_queue": reason_queue,
    }


# ---------------------------------------------------------------------------
# Persisted, resumable batches: cinemorgue.source_absent_audit_log
# ---------------------------------------------------------------------------

def pinned_snapshot_id(cur) -> str:
    cur.execute("SELECT snapshot_id FROM cinemorgue.source_snapshots ORDER BY downloaded_at DESC, snapshot_id")
    rows = cur.fetchall()
    if not rows:
        raise RuntimeError("no Cinemorgue snapshot is pinned")
    return rows[0][0]


def audited_tconsts(cur, snapshot_id: str, *, current_version_only: bool = False) -> frozenset:
    """Titles already checked against this snapshot. By default ANY resolver
    version counts (a title audited under v1 is not a "previously
    unaudited" title); current_version_only=True is the explicit way to
    re-select titles that were only audited under older logic."""
    if current_version_only:
        cur.execute("SELECT tconst FROM cinemorgue.source_absent_audit_log WHERE snapshot_id=%s AND resolver_version=%s",
                    (snapshot_id, AUDIT_RESOLVER_VERSION))
    else:
        cur.execute("SELECT tconst FROM cinemorgue.source_absent_audit_log WHERE snapshot_id=%s", (snapshot_id,))
    return frozenset(r[0] for r in cur.fetchall())


def log_audit(cur, tconst: str, snapshot_id: str, version: str, classification: str, batch_label: str,
              evidence: dict) -> None:
    cur.execute(
        "INSERT INTO cinemorgue.source_absent_audit_log (tconst, snapshot_id, resolver_version, classification, "
        "batch_label, evidence) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (tconst, snapshot_id, version, classification, batch_label, json.dumps(evidence, default=str)),
    )


def backfill_prior_audits(conn, result_path: str | None = None) -> int:
    """Records the earlier round's 52 audited titles (the 2 demonstrated
    gaps + the 50-title sample) under the PRIOR resolver version, so they
    are never counted as "previously unaudited". Idempotent."""
    import pathlib
    cur = conn.cursor()
    snapshot_id = pinned_snapshot_id(cur)
    path = pathlib.Path(result_path or pathlib.Path(__file__).with_name("expand_source_absent_recovery_result.json"))
    prior = json.loads(path.read_text())
    rows = {t: ("recoverable_matching_gap", "round-2-demonstrated-gap") for t in sorted(EXCLUDE_TCONSTS)}
    for key, cls in (("recovered", "recoverable_matching_gap"), ("unresolved_leads", "unresolved_possible_match")):
        for r in prior.get(key, []):
            rows[r["tconst"]] = (cls, "round-3-sample-50")
    for t in prior["sample_tconsts"]:
        rows.setdefault(t, ("no_evidence_found", "round-3-sample-50"))
    cur.execute("SELECT tconst FROM core.titles WHERE tconst = ANY(%s)", (sorted(rows),))
    known = {r[0] for r in cur.fetchall()}
    n = 0
    for tconst, (cls, label) in sorted(rows.items()):
        if tconst in known:
            log_audit(cur, tconst, snapshot_id, PRIOR_AUDIT_RESOLVER_VERSION, cls, label, {"backfilled": True})
            n += 1
    conn.commit()
    return n


def _evidence_summary(result: dict) -> dict:
    return {
        "title_pages_confirmed": [m["page_title"] for m in result["title_page_candidates"] if m["confirmed"]],
        "title_pages_unconfirmed": [m["page_title"] for m in result["title_page_candidates"] if not m["confirmed"]],
        "conflicting_evidence_excluded": [m["page_title"] for m in result.get("conflicting_evidence_excluded", [])],
        "actor_page_hits": [{"actor": h["actor_name"], "page_id": h["person_page_id"], "confirmed": h["confirmed"]}
                            for h in result["actor_page_hits"]],
        "imported": result.get("imported", False),
    }


def run_batch(conn, batch_label: str, size: int = SAMPLE_SIZE) -> dict:
    """One persisted batch of up to `size` previously unaudited watched
    source_absent titles. Every title's outcome is committed to the audit
    log as it finishes, so an interrupted batch resumes without redoing
    or skipping anything, and unchanged cases are never selected again."""
    cur = conn.cursor()
    snapshot_id = pinned_snapshot_id(cur)
    sample = build_sample(cur, size, audited_tconsts(cur, snapshot_id))
    candidate_pages = _candidate_pages(cur)

    linked_pages, imported, ambiguous, no_evidence, recovered = [], [], [], [], []
    for tconst in sample:
        result = process_title(conn, cur, tconst, candidate_pages)
        cls = result["classification"]
        log_audit(cur, tconst, snapshot_id, AUDIT_RESOLVER_VERSION, cls, batch_label, _evidence_summary(result))
        conn.commit()
        if cls == "recoverable_matching_gap":
            recovered.append(tconst)
            linked_pages.extend({"tconst": tconst, **lk} for lk in result.get("title_links_created", []))
            ba = result.get("before_after")
            if ba:
                imported.append({
                    "tconst": tconst,
                    "claims_added": ba["after"]["claims"].get(tconst, 0) - ba["before"]["claims"].get(tconst, 0),
                    "events_added": ba["after"]["events"].get(tconst, 0) - ba["before"]["events"].get(tconst, 0),
                    "status_before": ba["before"]["status"].get(tconst), "status_after": ba["after"]["status"].get(tconst),
                })
        elif cls == "unresolved_possible_match":
            ambiguous.append({"tconst": tconst, **_evidence_summary(result)})
        else:
            no_evidence.append(tconst)
    return {
        "batch_label": batch_label, "snapshot_id": snapshot_id, "resolver_version": AUDIT_RESOLVER_VERSION,
        "selected": len(sample), "sample_tconsts": sample,
        "recoverable": recovered, "linked_pages": linked_pages,
        "imported_assertions": imported,
        "assertions_added": sum(i["claims_added"] for i in imported),
        "events_added": sum(i["events_added"] for i in imported),
        "ambiguous_leads": ambiguous, "no_evidence_count": len(no_evidence),
    }


if __name__ == "__main__":
    import os
    import sys

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    if len(sys.argv) > 1 and sys.argv[1] == "backfill":
        print(backfill_prior_audits(conn))
    elif len(sys.argv) > 2 and sys.argv[1] == "batch":
        print(json.dumps(run_batch(conn, sys.argv[2]), indent=2, default=str))
    else:
        print("usage: python -m pipeline.postgres.expand_source_absent_recovery backfill | batch <label>")

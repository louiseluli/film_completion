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
from pipeline.postgres.source_absent_audit import _candidate_pages, audit_title

SAMPLE_SIZE = 50
EXCLUDE_TCONSTS = {"tt0029811", "tt0046911"}   # already recovered/imported in point 1


def _decade_quotas(cur) -> dict[int, int]:
    cur.execute("""
        SELECT (t.start_year / 10) * 10 AS decade, COUNT(DISTINCT t.tconst)
        FROM personal.watch_sessions ws
        JOIN core.titles t ON t.tconst = ws.tconst
        JOIN cinemorgue.title_snapshot_attempts tsa ON tsa.tconst = t.tconst
        WHERE tsa.coverage_state = 'source_absent' AND t.start_year IS NOT NULL
        GROUP BY 1 ORDER BY 1
    """)
    counts = dict(cur.fetchall())
    total = sum(counts.values())
    quotas = {decade: max(1, round(SAMPLE_SIZE * count / total)) for decade, count in counts.items()}
    # Trim/pad to exactly SAMPLE_SIZE, adjusting the largest decades
    # first (deterministic: by decade value descending, so the same
    # input always adjusts the same way).
    diff = SAMPLE_SIZE - sum(quotas.values())
    for decade in sorted(quotas, key=lambda d: -counts[d]):
        if diff == 0:
            break
        step = 1 if diff > 0 else -1
        if quotas[decade] + step >= 1:
            quotas[decade] += step
            diff -= step
    return quotas


def _sample_for_decade(cur, decade: int, quota: int) -> list[str]:
    cur.execute("""
        SELECT t.tconst, COALESCE(MIN(g.genre), 'zzz_none') AS first_genre
        FROM personal.watch_sessions ws
        JOIN core.titles t ON t.tconst = ws.tconst
        JOIN cinemorgue.title_snapshot_attempts tsa ON tsa.tconst = t.tconst
        LEFT JOIN core.title_genres_imdb g ON g.tconst = t.tconst
        WHERE tsa.coverage_state = 'source_absent' AND (t.start_year / 10) * 10 = %s
        GROUP BY t.tconst ORDER BY first_genre, t.tconst
    """, (decade,))
    ordered = [r[0] for r in cur.fetchall() if r[0] not in EXCLUDE_TCONSTS]
    if not ordered or quota <= 0:
        return []
    if quota >= len(ordered):
        return ordered
    stride = len(ordered) / quota
    return [ordered[int(i * stride)] for i in range(quota)]


def build_sample(cur) -> list[str]:
    quotas = _decade_quotas(cur)
    sample: list[str] = []
    for decade in sorted(quotas):
        sample.extend(_sample_for_decade(cur, decade, quotas[decade]))
    return sample[:SAMPLE_SIZE]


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


def run(conn) -> dict:
    cur = conn.cursor()
    sample = build_sample(cur)
    candidate_pages = _candidate_pages(cur)

    recovered, unresolved_leads, no_evidence = [], [], []
    for tconst in sample:
        result = audit_title(cur, tconst, candidate_pages=candidate_pages)
        if result["classification"] == "recoverable_matching_gap":
            extra_person_page_ids = [h["person_page_id"] for h in result["actor_page_hits"] if h["confirmed"]]
            # A confirmed, year-verified TITLE-page match has no
            # cinemorgue.title_matches row yet (that's WHY the title is
            # source_absent) -- link it through the existing, already-
            # tested cinemorgue_resolve.resolve_title_page (same
            # function the normal unscoped sweep uses per-page, called
            # here for exactly this one verified page, never a sweep)
            # before reconciling, so the normal title-page auto-
            # discovery in populate_title_page_claims_for_titles finds
            # it on its own.
            title_links_created = []
            for m in result["title_page_candidates"]:
                # `confirmed` = year-confirmed AND independently
                # corroborated (embedded IMDb id / cast overlap, or no
                # competing same-title+year film) -- title+year alone
                # only ever generated the candidate.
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

            # Only proceed to reconciliation for links the resolver
            # itself confirmed as 'matched' to THIS tconst -- never
            # trust the audit's own confirmation alone if the
            # resolver's own (independent, already-tested) logic
            # disagreed (e.g. an embedded IMDb link pointing elsewhere).
            confirmed_links = [
                lk for lk in title_links_created
                if lk["match"]["match_status"] == "matched" and lk["match"]["tconst"] == tconst
            ]
            result["title_links_rejected_by_resolver"] = [
                lk for lk in title_links_created if lk not in confirmed_links
            ]
            if extra_person_page_ids or confirmed_links:
                diff = apply_reconciliation(conn, [tconst], extra_person_page_ids=extra_person_page_ids)
                result["imported"] = True
                result["title_links_created"] = confirmed_links
                result["reconcile_report"] = diff["reconcile_report"]
            else:
                result["imported"] = False
            recovered.append(result)
        elif result["classification"] == "unresolved_possible_match":
            unresolved_leads.append(result)
        else:
            no_evidence.append(result)

    reason_queue = build_unresolved_reason_queue(cur)

    return {
        "sample_size": len(sample), "sample_tconsts": sample,
        "recovered_count": len(recovered), "recovered": recovered,
        "unresolved_leads_count": len(unresolved_leads), "unresolved_leads": unresolved_leads,
        "no_evidence_count": len(no_evidence),
        "unresolved_mentions_reason_queue": reason_queue,
    }


if __name__ == "__main__":
    import os

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    report = run(conn)
    print(json.dumps(report, indent=2, default=str))

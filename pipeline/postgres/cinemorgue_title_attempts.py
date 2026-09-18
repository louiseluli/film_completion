"""Explicit per-title snapshot-attempt records (cinemorgue.title_snapshot_attempts).

cinemorgue.title_matches has one row per INGESTED PAGE, resolved page-
first: does this page's own title/year point at a known tconst. That
leaves an important reverse question unanswered for every watched
title that never got a direct hit -- did the whole snapshot genuinely
never mention this film (source_absent), or does some page exist whose
own title/year textually corresponds to it, just not safely linked
(candidate_unresolved / ambiguous_match)? Those are structurally
different facts and must not collapse into one "not checked" bucket
once the dump has actually been searched.
"""
from __future__ import annotations


def _title_strings(cur, tconst: str) -> tuple[set[str], int | None]:
    cur.execute("SELECT primary_title, original_title, start_year FROM core.titles WHERE tconst = %s", (tconst,))
    row = cur.fetchone()
    if row is None:
        return set(), None
    primary_title, original_title, start_year = row
    strings = {t for t in (primary_title, original_title) if t}
    cur.execute("SELECT title FROM core.title_akas WHERE tconst = %s", (tconst,))
    strings |= {r[0] for r in cur.fetchall() if r[0]}
    return strings, start_year


def classify_title_attempt(cur, tconst: str) -> dict:
    """Reverse-searches the full ingested snapshot for tconst, checking
    every place Cinemorgue evidence about a title can live:

    1. A matched TITLE page (title_matches.tconst = this tconst,
       however it was resolved -- an embedded IMDb link's page title
       text may not textually resemble this title's own AKAs at all,
       so this path never depends on the text search below).
    2. Absent that, a resolved PERSON-page claim already referencing
       this tconst (outcome_claims.tconst) -- a person-page claim
       resolves straight to a tconst without ever touching
       title_matches, so this title can have real, resolved Cinemorgue
       death data with no dedicated title page at all
       (person_claims_only) -- e.g. Beyond the Forest, only ever
       covered via Bette Davis's own person page.
    3. Absent that, a textually-plausible but unlinked candidate --
       either an ingested title page (title_matches, any status) or an
       unresolved person-page mention of this title's own name/AKA
       (cinemorgue.unresolved_title_mentions) -- candidate_unresolved
       or ambiguous_match.
    4. Otherwise, source_absent: nothing anywhere, by any of the above."""
    cur.execute(
        "SELECT source_page_id FROM cinemorgue.title_matches WHERE tconst = %s AND match_status = 'matched'",
        (tconst,),
    )
    direct_matches = [r[0] for r in cur.fetchall()]
    if direct_matches:
        cur.execute(
            "SELECT count(*) FROM cinemorgue.unresolved_mentions um "
            "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
            "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
            "WHERE tm.tconst = %s AND tm.match_status = 'matched'", (tconst,),
        )
        unresolved_count = cur.fetchone()[0]
        return {
            "coverage_state": "processing_incomplete" if unresolved_count else "matched_checked",
            "candidate_page_ids": direct_matches,
        }

    cur.execute(
        "SELECT DISTINCT sp.id FROM cinemorgue.outcome_claims oc "
        "JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
        "WHERE oc.tconst = %s AND sp.page_type = 'person'", (tconst,),
    )
    person_claim_pages = [r[0] for r in cur.fetchall()]
    if person_claim_pages:
        return {"coverage_state": "person_claims_only", "candidate_page_ids": person_claim_pages}

    title_strings, start_year = _title_strings(cur, tconst)
    if not title_strings:
        return {"coverage_state": "source_absent", "candidate_page_ids": []}
    lowered = [t.lower() for t in title_strings]

    cur.execute(
        "SELECT id, match_status, tconst, source_page_id FROM cinemorgue.title_matches "
        "WHERE lower(normalized_title) = ANY(%s) AND (normalized_year = %s OR normalized_year IS NULL)",
        (lowered, start_year),
    )
    title_page_candidates = cur.fetchall()
    cur.execute(
        "SELECT id, source_page_id FROM cinemorgue.unresolved_title_mentions "
        "WHERE lower(mentioned_title) = ANY(%s) AND (mentioned_year = %s OR mentioned_year IS NULL)",
        (lowered, start_year),
    )
    person_mention_candidates = cur.fetchall()

    if not title_page_candidates and not person_mention_candidates:
        return {"coverage_state": "source_absent", "candidate_page_ids": []}

    distinct_resolved_tconsts = {c[2] for c in title_page_candidates if c[2]}
    if len(distinct_resolved_tconsts) > 1 or any(c[1] == "ambiguous" for c in title_page_candidates):
        return {
            "coverage_state": "ambiguous_match",
            "candidate_page_ids": [c[3] for c in title_page_candidates] + [c[1] for c in person_mention_candidates],
        }

    # Exactly one candidate (a title page that never resolved to it, or
    # an unresolved person-page mention of it) -- a page that may be
    # about this film, without safe evidence linking it.
    return {
        "coverage_state": "candidate_unresolved",
        "candidate_page_ids": [c[3] for c in title_page_candidates] + [c[1] for c in person_mention_candidates],
    }


def populate_title_snapshot_attempts(conn, tconsts: list[str]) -> dict:
    """Computes and stores one attempt record per tconst. Idempotent:
    clears and recomputes every row passed in, same as the rest of
    this pipeline's rerunnable reconciliation steps."""
    cur = conn.cursor()
    counts: dict[str, int] = {}
    for tconst in tconsts:
        result = classify_title_attempt(cur, tconst)
        counts[result["coverage_state"]] = counts.get(result["coverage_state"], 0) + 1
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state, candidate_page_ids, checked_at) "
            "VALUES (%s, %s, %s, now()) ON CONFLICT (tconst) DO UPDATE SET "
            "coverage_state = EXCLUDED.coverage_state, candidate_page_ids = EXCLUDED.candidate_page_ids, "
            "checked_at = EXCLUDED.checked_at",
            (tconst, result["coverage_state"], result["candidate_page_ids"]),
        )
    conn.commit()
    return counts

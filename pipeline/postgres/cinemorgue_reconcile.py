"""Orchestrates Cinemorgue parsing + resolution + claim/event population
across an ingested snapshot's raw pages (cinemorgue.source_pages).

Person pages are resolved first so their {page_title: nconst} map is
available when resolving actor names mentioned on title pages (see
cinemorgue_resolve.resolve_actor_name) -- a title-page claim about
"Vincent Price" reuses his own person page's identity rather than a
second, independent lookup.

Only pages whose subject resolves against the CURRENT core.persons/
core.titles (both currently scoped to Louise's watched cohort, not the
full IMDb catalog) produce usable claims -- everything else correctly
reports needs_review/no_match/ambiguous rather than a guess. This is
expected, not a bug: as core.* grows to cover more of the catalog,
reprocessing (idempotent, see below) picks up newly-resolvable pages.
"""
from __future__ import annotations

from pipeline.postgres.cinemorgue_parse import parse_person_page, parse_title_page
from pipeline.postgres.cinemorgue_resolve import (
    resolve_actor_name,
    resolve_claim_title,
    resolve_person_page,
    resolve_title_page,
)


def _fetch_pages(cur, snapshot_id: str, page_type: str):
    cur.execute(
        "SELECT id, page_title, raw_wikitext FROM cinemorgue.source_pages "
        "WHERE snapshot_id = %s AND page_type = %s", (snapshot_id, page_type),
    )
    return cur.fetchall()


def resolve_all_pages(conn, snapshot_id: str) -> dict:
    """Step 1: resolve every person and title page's IMDb identity.
    Idempotent per page (re-running clears this snapshot's prior
    matches first, since a page's resolution is cheap to redo and
    keeping stale rows around after a resolver improvement would be
    worse than recomputing)."""
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
    )
    conn.commit()

    person_pages = _fetch_pages(cur, snapshot_id, "person")
    counts = {"person_matched": 0, "person_needs_review": 0, "person_no_match": 0,
              "title_matched": 0, "title_ambiguous": 0, "title_no_match": 0, "title_needs_review": 0}
    resolved_person_pages: dict[str, str] = {}
    for i, (page_id, page_title, wikitext) in enumerate(person_pages, start=1):
        match = resolve_person_page(cur, page_id, wikitext or "")
        if match["match_status"] == "matched":
            counts["person_matched"] += 1
            resolved_person_pages[page_title] = match["nconst"]
        elif match["match_status"] == "needs_review":
            counts["person_needs_review"] += 1
        else:
            counts["person_no_match"] += 1
        if i % 5000 == 0:
            conn.commit()
    conn.commit()

    title_pages = _fetch_pages(cur, snapshot_id, "title")
    for i, (page_id, page_title, wikitext) in enumerate(title_pages, start=1):
        match = resolve_title_page(cur, page_id, page_title, wikitext or "")
        counts[f"title_{match['match_status']}" if f"title_{match['match_status']}" in counts
               else "title_needs_review"] += 1
        if i % 5000 == 0:
            conn.commit()
    conn.commit()

    return {**counts, "resolved_person_pages": resolved_person_pages}


def populate_claims(conn, snapshot_id: str, resolved_person_pages: dict[str, str]) -> dict:
    """Step 2: parse claims from every resolved person/title page and
    insert outcome_claims + death_events. Requires resolve_all_pages to
    have run first for this snapshot."""
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM cinemorgue.death_events WHERE claim_id IN "
        "(SELECT claim_id FROM cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp "
        "ON sp.id = oc.source_page_id WHERE sp.snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    conn.commit()

    # person-page claims: nconst known (from person_matches), tconst per-claim
    cur.execute(
        "SELECT sp.id, pm.nconst, sp.raw_wikitext FROM cinemorgue.source_pages sp "
        "JOIN cinemorgue.person_matches pm ON pm.source_page_id = sp.id "
        "WHERE sp.snapshot_id = %s AND sp.page_type = 'person' AND pm.match_status = 'matched'",
        (snapshot_id,),
    )
    person_rows = cur.fetchall()

    claim_rows = []
    unresolved_title_count = 0
    for page_id, nconst, wikitext in person_rows:
        for claim in parse_person_page(wikitext or ""):
            title_part = claim.counterpart_title_or_actor or ""
            if "|" in title_part:
                title_str, year_str = title_part.split("|", 1)
                year = int(year_str) if year_str.isdigit() else None
            else:
                title_str, year = title_part, None
            tconst = resolve_claim_title(cur, title_str, year)
            if tconst is None:
                unresolved_title_count += 1
                continue
            claim_rows.append((
                page_id, nconst, tconst, claim.character_name, claim.outcome_claimed,
                claim.original_text_excerpt, claim.visibility, claim.certainty,
            ))

    # title-page claims: tconst known (from title_matches), nconst per-claim
    cur.execute(
        "SELECT sp.id, tm.tconst, sp.raw_wikitext FROM cinemorgue.source_pages sp "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE sp.snapshot_id = %s AND sp.page_type = 'title' AND tm.match_status = 'matched'",
        (snapshot_id,),
    )
    title_rows = cur.fetchall()

    unresolved_actor_count = 0
    for page_id, tconst, wikitext in title_rows:
        for claim in parse_title_page(wikitext or ""):
            actor_name = claim.counterpart_title_or_actor
            nconst = resolve_actor_name(cur, actor_name, resolved_person_pages) if actor_name else None
            if nconst is None:
                unresolved_actor_count += 1
                continue
            claim_rows.append((
                page_id, nconst, tconst, claim.character_name, claim.outcome_claimed,
                claim.original_text_excerpt, claim.visibility, claim.certainty,
            ))

    # Inserted one row at a time (not execute_values) because each
    # claim's returned claim_id feeds its own death_event insert right
    # below -- claim volume here (thousands, not millions) makes the
    # round-trip cost a non-issue.
    event_count = 0
    for pid, n, t, ch, oc, txt, vis, cert in claim_rows:
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, %s, %s, %s) "
            "RETURNING claim_id",
            (pid, n, t, ch, oc, txt),
        )
        claim_id = cur.fetchone()[0]
        if oc == "dies":
            cur.execute(
                "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, "
                "death_description, visibility, certainty) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (claim_id, n, t, ch, txt, vis, cert),
            )
            event_count += 1
    conn.commit()

    return {
        "claims_inserted": len(claim_rows), "death_events_inserted": event_count,
        "person_claims_unresolved_title": unresolved_title_count,
        "title_claims_unresolved_actor": unresolved_actor_count,
    }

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

    Resolution priority: (1) a direct IMDb id embedded in the page
    itself, (2) an EXISTING manually-verified mapping -- a prior
    person_matches/title_matches row with review_status='confirmed' is
    never recomputed or discarded here, since it represents a human
    decision, not something a rerun should silently overwrite -- (3)
    normalized title/year including AKAs. Cast/director/character
    overlap and fuzzy matching (tiers 5-6 of the full priority order)
    are NOT implemented -- deliberately deferred, not silently skipped:
    building a reliable overlap/fuzzy matcher is real, separate work,
    and a weak version of it would undermine the "conservative
    resolution, never guess" principle this whole module follows.

    Idempotent per page for everything BELOW tier 2: re-running clears
    and recomputes any non-confirmed match, since that's cheap to redo
    and keeping a stale automated guess around after a resolver
    improvement would be worse than recomputing it."""
    cur = conn.cursor()
    cur.execute(
        "SELECT source_page_id, nconst, match_status, match_method, confidence, evidence "
        "FROM cinemorgue.person_matches WHERE review_status = 'confirmed' AND source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
    )
    confirmed_person_matches = cur.fetchall()
    cur.execute(
        "SELECT source_page_id, tconst, match_status, normalized_title, normalized_year, match_method, "
        "confidence, alternative_title_evidence, cast_overlap_evidence FROM cinemorgue.title_matches "
        "WHERE review_status = 'confirmed' AND source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
    )
    confirmed_title_matches = cur.fetchall()
    confirmed_person_page_ids = {row[0] for row in confirmed_person_matches}
    confirmed_title_page_ids = {row[0] for row in confirmed_title_matches}

    cur.execute(
        "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s) AND review_status != 'confirmed'",
        (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s) AND review_status != 'confirmed'",
        (snapshot_id,),
    )
    conn.commit()

    person_pages = _fetch_pages(cur, snapshot_id, "person")
    counts = {"person_matched": 0, "person_needs_review": 0, "person_no_match": 0,
              "person_manually_confirmed": 0,
              "title_matched": 0, "title_ambiguous": 0, "title_no_match": 0, "title_needs_review": 0,
              "title_manually_confirmed": 0}
    resolved_person_pages: dict[str, str] = {}

    # honor tier-2 priority: an existing confirmed mapping is reused
    # as-is, never recomputed.
    for page_id, nconst, status, _method, _conf, _evid in confirmed_person_matches:
        counts["person_manually_confirmed"] += 1
        if status == "matched" and nconst:
            cur.execute("SELECT page_title FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            resolved_person_pages[cur.fetchone()[0]] = nconst

    for i, (page_id, page_title, wikitext) in enumerate(person_pages, start=1):
        if page_id in confirmed_person_page_ids:
            continue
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

    counts["title_manually_confirmed"] = len(confirmed_title_matches)
    title_pages = _fetch_pages(cur, snapshot_id, "title")
    for i, (page_id, page_title, wikitext) in enumerate(title_pages, start=1):
        if page_id in confirmed_title_page_ids:
            continue
        match = resolve_title_page(cur, page_id, page_title, wikitext or "")
        counts[f"title_{match['match_status']}" if f"title_{match['match_status']}" in counts
               else "title_needs_review"] += 1
        if i % 5000 == 0:
            conn.commit()
    conn.commit()

    return {**counts, "resolved_person_pages": resolved_person_pages}


def _store_categories(cur, page_id: int, wikitext: str) -> None:
    from pipeline.postgres.cinemorgue_parse import extract_categories

    cats = extract_categories(wikitext or "")
    if cats:
        cur.executemany(
            "INSERT INTO cinemorgue.page_categories (source_page_id, category) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING", [(page_id, c) for c in cats],
        )


def populate_claims(conn, snapshot_id: str, resolved_person_pages: dict[str, str]) -> dict:
    """Step 2: parse claims from every resolved person/title page,
    insert outcome_claims, store Cinemorgue's own page categories
    (kept structurally separate from IMDb genres/professions), and
    reconcile claims into death_events.

    Reconciliation merges an actor-page claim and a title-page claim
    about the SAME (nconst, tconst) into ONE death_event backed by
    BOTH claims as sources (cinemorgue.death_event_sources) -- not two
    separate events. If the group's claims disagree (one says dies,
    another survives), the event is still created from the strongest
    'dies' evidence but its certainty is downgraded to 'disputed' and
    ALL claims (agreeing or not) are linked as sources, so the
    disagreement is visible via the claims themselves rather than
    silently picked one way. Requires resolve_all_pages to have run
    first for this snapshot."""
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN "
        "(SELECT claim_id FROM cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp "
        "ON sp.id = oc.source_page_id WHERE sp.snapshot_id = %s)", (snapshot_id,),
    )
    # claim_id-based, matching death_event_sources' delete above -- an
    # nconst-based delete would miss events whose primary claim's
    # nconst came from resolve_actor_name's core.persons name fallback
    # (no corresponding person_matches row to key off of), orphaning
    # the claim_id FK when outcome_claims is cleared next.
    cur.execute(
        "DELETE FROM cinemorgue.death_events WHERE claim_id IN "
        "(SELECT claim_id FROM cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp "
        "ON sp.id = oc.source_page_id WHERE sp.snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.page_categories WHERE source_page_id IN "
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

    resolved_claims = []   # (source_page_id, nconst, tconst, RawClaim)
    unresolved_title_count = 0
    for page_id, nconst, wikitext in person_rows:
        _store_categories(cur, page_id, wikitext)
        for claim in parse_person_page(wikitext or ""):
            if claim.medium != "film":
                continue   # TV/video-game claims don't resolve against core.titles (movie-scoped)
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
            resolved_claims.append((page_id, nconst, tconst, claim))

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
        _store_categories(cur, page_id, wikitext)
        for claim in parse_title_page(wikitext or ""):
            actor_name = claim.counterpart_title_or_actor
            nconst = resolve_actor_name(cur, actor_name, resolved_person_pages) if actor_name else None
            if nconst is None:
                unresolved_actor_count += 1
                continue
            resolved_claims.append((page_id, nconst, tconst, claim))
    conn.commit()

    # insert every claim, tracking claim_id per (nconst, tconst) group
    groups = {}   # {(nconst, tconst): [(claim_id, RawClaim), ...]}
    for page_id, nconst, tconst, claim in resolved_claims:
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, %s, %s, %s) RETURNING claim_id",
            (page_id, nconst, tconst, claim.character_name, claim.outcome_claimed, claim.original_text_excerpt),
        )
        claim_id = cur.fetchone()[0]
        groups.setdefault((nconst, tconst), []).append((claim_id, claim))
    conn.commit()

    event_count = 0
    for (nconst, tconst), members in groups.items():
        dying = [(cid, c) for cid, c in members if c.outcome_claimed == "dies"]
        surviving = [(cid, c) for cid, c in members if c.outcome_claimed == "survives"]
        if not dying:
            continue
        primary_id, primary = max(dying, key=lambda pair: len(pair[1].original_text_excerpt))
        certainty = "disputed" if surviving else primary.certainty
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, "
            "death_description, presentation, certainty, finality, appearance_status, medium, "
            "event_scope, method_raw, method_normalized) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING event_id",
            (primary_id, nconst, tconst, primary.character_name, primary.original_text_excerpt,
             primary.presentation, certainty, primary.finality, primary.appearance_status, primary.medium,
             primary.event_scope, primary.original_text_excerpt, primary.method_normalized),
        )
        event_id = cur.fetchone()[0]
        cur.executemany(
            "INSERT INTO cinemorgue.death_event_sources (event_id, claim_id) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING", [(event_id, cid) for cid, _c in members],
        )
        event_count += 1
    conn.commit()

    return {
        "claims_inserted": len(resolved_claims), "death_events_inserted": event_count,
        "person_claims_unresolved_title": unresolved_title_count,
        "title_claims_unresolved_actor": unresolved_actor_count,
    }

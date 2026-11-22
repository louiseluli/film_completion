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

from difflib import SequenceMatcher

from pipeline.postgres.cinemorgue_parse import DOPPELGANGER_SUFFIX_RE, parse_person_page, parse_title_page
from pipeline.postgres.cinemorgue_resolve import (
    resolve_actor_name,
    resolve_claim_title,
    resolve_person_page,
    resolve_title_page,
)


def _character_names_match(a: str | None, b: str | None) -> bool:
    """Two claims about the same (nconst, tconst) are about the same
    character if: either name is missing (a title-page bullet with no
    character bracket at all is a wildcard -- it matches whatever the
    other source names, e.g. The Brave One's bare "* [[Naveen
    Andrews]]"), the names match exactly, or one is a case-insensitive
    substring of the other ("Thor" vs "Thor Odinson" -- Avengers: Age
    of Ultron names the same character differently on each page), or
    they're a near-exact spelling variant (A Serious Man: one page has
    "Larry Gopnick", the other "Larry Gopnik" -- a one-letter crowd-
    sourced typo). Composite ("A/B") names never fuzzy-match anything,
    including their own split-out sub-names -- "Nicholas" must not
    silently reabsorb into "Nicholas Medina/Sebastian Medina"; that
    composite stays its own claim, flagged for manual review (see
    cinemorgue_parse.try_split_composite_character)."""
    if not a or not b:
        return True
    if "/" in a or "/" in b:
        return a.strip().lower() == b.strip().lower()
    a_l, b_l = a.strip().lower(), b.strip().lower()
    if a_l == b_l:
        return True
    # A doppelganger/duplicate/clone-style suffix marks a DIFFERENT
    # character from its base name, not a more-specific mention of the
    # SAME one (unlike "Thor" vs "Thor Odinson") -- otherwise the
    # substring check below would silently reunite a real/double pair
    # that try_split_doppelganger_character deliberately split apart.
    if a_l.startswith(b_l + " ") and DOPPELGANGER_SUFFIX_RE.search(a_l[len(b_l):]):
        return False
    if b_l.startswith(a_l + " ") and DOPPELGANGER_SUFFIX_RE.search(b_l[len(a_l):]):
        return False
    if a_l in b_l or b_l in a_l:
        return True
    # Typo tolerance: a high threshold (0.85) keeps genuinely different
    # names ("Nicholas" vs "Sebastian Medina" scores ~0.17) from ever
    # matching -- this only catches near-identical spellings.
    return SequenceMatcher(None, a_l, b_l).ratio() > 0.85


def _cluster_claims_by_character(members: list[tuple[int, "RawClaim"]]) -> list[list[tuple[int, "RawClaim"]]]:  # noqa: F821
    """Greedily groups a (nconst, tconst) pair's claims into per-
    character clusters using _character_names_match. A cluster's
    representative name is upgraded from empty to a real name as soon
    as one is seen, so a wildcard-matched claim doesn't stop later,
    more specific claims from also joining correctly."""
    clusters: list[list] = []   # each: [representative_name, [(claim_id, RawClaim), ...]]
    for cid, claim in members:
        placed = False
        for cluster in clusters:
            if _character_names_match(cluster[0], claim.character_name):
                cluster[1].append((cid, claim))
                if not cluster[0] and claim.character_name:
                    cluster[0] = claim.character_name
                placed = True
                break
        if not placed:
            clusters.append([claim.character_name, [(cid, claim)]])
    return [cluster[1] for cluster in clusters]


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
              "person_manually_confirmed": 0, "person_source_identity_conflict": 0,
              "title_matched": 0, "title_ambiguous": 0, "title_no_match": 0, "title_needs_review": 0,
              "title_manually_confirmed": 0, "title_source_identity_conflict": 0}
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
        elif match["match_status"] == "source_identity_conflict":
            counts["person_source_identity_conflict"] += 1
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
    about the SAME (nconst, tconst, character) into ONE death_event
    backed by BOTH claims as sources (cinemorgue.death_event_sources)
    -- not two separate events. Disagreement is judged on
    canonical_outcome, not the raw outcome_claimed: a vision-death
    claim that explicitly resolves as "survives in reality" does NOT
    conflict with a terse title-page listing of the same death (that
    listing's canonical_outcome is 'unresolved', which never counts
    toward disagreement). A genuine disagreement, or a claim the parser
    flagged needs_manual_review (an unsplit composite character),
    downgrades the event's certainty to 'disputed' rather than picking
    a side. Requires resolve_all_pages to have run first for this
    snapshot."""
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
    cur.execute(
        "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.execute(
        "DELETE FROM cinemorgue.unresolved_title_mentions WHERE source_page_id IN "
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
    unresolved_title_mentions = []   # (source_page_id, title_str, year, character_name) -- stay visible, never disappear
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
                unresolved_title_mentions.append((page_id, title_str, year, claim.character_name))
                continue
            resolved_claims.append((page_id, nconst, tconst, claim))
    if unresolved_title_mentions:
        cur.executemany(
            "INSERT INTO cinemorgue.unresolved_title_mentions (source_page_id, mentioned_title, mentioned_year, "
            "character_name) VALUES (%s, %s, %s, %s)", unresolved_title_mentions,
        )

    # title-page claims: tconst known (from title_matches), nconst per-claim
    cur.execute(
        "SELECT sp.id, tm.tconst, sp.raw_wikitext FROM cinemorgue.source_pages sp "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE sp.snapshot_id = %s AND sp.page_type = 'title' AND tm.match_status = 'matched'",
        (snapshot_id,),
    )
    title_rows = cur.fetchall()

    unresolved_actor_count = 0
    unresolved_mentions = []   # (source_page_id, mentioned_name, character_name) -- stay visible, never disappear
    for page_id, tconst, wikitext in title_rows:
        _store_categories(cur, page_id, wikitext)
        for claim in parse_title_page(wikitext or ""):
            actor_name = claim.counterpart_title_or_actor
            nconst = resolve_actor_name(cur, actor_name, resolved_person_pages, tconst) if actor_name else None
            if nconst is None:
                unresolved_actor_count += 1
                if actor_name:
                    unresolved_mentions.append((page_id, actor_name, claim.character_name))
                continue
            resolved_claims.append((page_id, nconst, tconst, claim))
    if unresolved_mentions:
        cur.executemany(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, %s, %s)", unresolved_mentions,
        )
    conn.commit()

    # insert every claim, tracking claim_id per (nconst, tconst) pair for
    # subsequent character clustering (see _cluster_claims_by_character).
    pair_claims = {}   # {(nconst, tconst): [(claim_id, RawClaim), ...]}
    for page_id, nconst, tconst, claim in resolved_claims:
        status = "disputed" if claim.needs_manual_review else "unverified"
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt, manual_verification_status) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s) RETURNING claim_id",
            (page_id, nconst, tconst, claim.character_name, claim.outcome_claimed,
             claim.original_text_excerpt, status),
        )
        claim_id = cur.fetchone()[0]
        pair_claims.setdefault((nconst, tconst), []).append((claim_id, claim))
    conn.commit()

    event_count = 0
    for (nconst, tconst), pair_members in pair_claims.items():
        clusters = _cluster_claims_by_character(pair_members)
        # A composite (unsplit dual/triple-role) cluster never becomes
        # its own event -- see cinemorgue_parse.try_split_composite_character
        # / try_split_doppelganger_character for why splitting can fail.
        # It's either linked as an extra SOURCE onto an already-split
        # event for one of its sub-characters (the title page's terse
        # "Nicholas Medina/Sebastian Medina" bullet next to the person
        # page's already-split Nicholas + Sebastian claims), or, if no
        # sub-name matches anything (Tales of Terror's Locke/Fortunato/
        # Valdemar, never split by any source), it stays quarantined:
        # visible in outcome_claims (already flagged disputed above) but
        # contributing no event -- it must never count as one death for
        # roles that were never actually distinguished.
        composite_clusters = [
            m for m in clusters
            if any(c.character_name and "/" in c.character_name for _cid, c in m)
        ]
        resolved_clusters = [m for m in clusters if m not in composite_clusters]

        pair_events = []   # [(character_name, event_id), ...] for this pair's resolved clusters
        for members in resolved_clusters:
            depicting = [(cid, c) for cid, c in members if c.death_depiction is not None]
            if not depicting:
                continue
            primary_id, primary = max(depicting, key=lambda pair: len(pair[1].original_text_excerpt))
            # A real disagreement is about the CANONICAL outcome, not the
            # raw outcome_claimed -- a vision-death claim (outcome_claimed=
            # 'dies') and its own "survives in reality" resolution, or a
            # terse title-page listing with canonical_outcome='unresolved',
            # are NOT conflicts with each other. Neither is a deleted-scene/
            # alternate-ending claim (canonical_outcome='not_applicable')
            # against an explicit 'survives' elsewhere -- "this footage
            # never aired" and "he survives the film" both agree nothing
            # happens to him in the released story (see Final Destination's
            # Alex Browning: an alternate-ending death vs. the person page's
            # "survives the actual movie"). Neither 'unresolved' nor
            # 'not_applicable' is a STANCE on the canonical outcome, so
            # neither counts toward the disagreement set. Nor is a bare
            # bullet's default: a title-page "* [[Actor]] [Character]"
            # with no text at all defaults outcome_claimed to 'dies' for
            # lack of anything else to say (see cinemorgue_parse), not
            # because anyone asserted it -- it must not out-vote an
            # explicit, detailed claim from another source (found via
            # hand review: 72% of all disputed events were exactly this
            # pattern, e.g. There's Something About Mary's "Sully" --
            # a bare "dies" bullet against the person page's detailed
            # "survives in the theatrical version"). Only falls back to
            # counting bare claims when EVERY member is bare, since a
            # lone default is still the only information available.
            detailed_outcomes = {c.canonical_outcome for _cid, c in members if c.has_details} - {"unresolved", "not_applicable"}
            canonical_outcomes = detailed_outcomes or (
                {c.canonical_outcome for _cid, c in members} - {"unresolved", "not_applicable"}
            )
            disputed = len(canonical_outcomes) > 1 or any(c.needs_manual_review for _cid, c in members)
            certainty = "disputed" if disputed else primary.certainty
            cur.execute(
                "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, "
                "death_description, presentation, certainty, finality, appearance_status, medium, "
                "event_scope, method_raw, method_normalized, death_depiction, canonical_outcome, "
                "scope_evidence) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING event_id",
                (primary_id, nconst, tconst, primary.character_name, primary.original_text_excerpt,
                 primary.presentation, certainty, primary.finality, primary.appearance_status, primary.medium,
                 primary.event_scope, primary.original_text_excerpt, primary.method_normalized,
                 primary.death_depiction, primary.canonical_outcome, primary.scope_evidence),
            )
            event_id = cur.fetchone()[0]
            cur.executemany(
                "INSERT INTO cinemorgue.death_event_sources (event_id, claim_id) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING", [(event_id, cid) for cid, _c in members],
            )
            pair_events.append((primary.character_name, event_id))
            event_count += 1

        for members in composite_clusters:
            composite_name = next((c.character_name for _cid, c in members if c.character_name), None)
            sub_names = [s.strip() for s in (composite_name or "").split("/") if s.strip()]
            linked_event_ids = {
                event_id for sub in sub_names for char_name, event_id in pair_events
                if _character_names_match(sub, char_name)
            }
            if linked_event_ids:
                cur.executemany(
                    "INSERT INTO cinemorgue.death_event_sources (event_id, claim_id) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    [(eid, cid) for eid in linked_event_ids for cid, _c in members],
                )
            else:
                # Quarantined -- no event at all. A wildcard (empty-
                # character) claim can cluster with the composite here
                # via _character_names_match's None-matches-anything
                # rule (e.g. a bare title-page "* [[Vincent Price]]"
                # bullet next to his own page's unsplit "Charles Dexter
                # Ward/Joseph Curwen" dual role) -- that's the SAME
                # unresolved situation seen from two source pages, not
                # a second independent fact. Every claim in the cluster
                # must show as disputed, not just the one that
                # originally carried needs_manual_review, or the
                # outcomes view ends up reporting one unlinked claim as
                # a confident 'dies' right alongside the same pair's
                # 'ambiguous' -- two contradictory-looking rows for
                # what is really one open question.
                cur.executemany(
                    "UPDATE cinemorgue.outcome_claims SET manual_verification_status='disputed' "
                    "WHERE claim_id = %s AND manual_verification_status != 'disputed'",
                    [(cid,) for cid, _c in members],
                )
    conn.commit()

    return {
        "claims_inserted": len(resolved_claims), "death_events_inserted": event_count,
        "person_claims_unresolved_title": unresolved_title_count,
        "title_claims_unresolved_actor": unresolved_actor_count,
        "unresolved_mentions_recorded": len(unresolved_mentions),
        "unresolved_title_mentions_recorded": len(unresolved_title_mentions),
    }


def populate_title_page_claims_for_titles(
    conn, tconsts: list[str], *, extra_person_page_ids: list[int] | None = None,
) -> dict:
    """Bounded counterpart to populate_claims: re-derives outcome_claims/
    death_events for an explicit tconst list -- never the snapshot-wide
    delete-and-recompute populate_claims performs, and never touching
    any OTHER title's claims or the broader ~46,000-row needs_review
    backlog.

    Re-parses BOTH sides for these tconsts: the titles' own title pages,
    AND any person page that already has an existing claim about one of
    these tconsts (a bounded, small set -- only pages that already
    intersect this scope, never an unscoped sweep of all person pages).
    This is required, not optional: a real bug was found and fixed here
    -- the first version of this function only looked at title-page
    claims, so a (nconst, tconst) pair with a pre-existing person-page
    claim (e.g. Gone with the Wind's Olivia de Havilland, claimed on
    both her own person page and the title page) got a SECOND,
    unmerged death_event instead of one corroborated event -- a real,
    confirmed double-count (44 of 46 affected pairs in the first real
    run). Re-parsing both sides and clustering them together, exactly
    like populate_claims does, is what actually merges corroborating
    descriptions of the same event.

    extra_person_page_ids: an explicit, caller-verified list of person
    page ids to ALSO include, beyond the auto-discovered already-
    intersecting set -- for the real recoverable-gap case this exists
    for: a person page that names a film by title/year with no
    title-page match and no pre-existing outcome_claims row at all, so
    the auto-discovery query above would never find it on its own. The
    caller is responsible for having verified the match (see
    pipeline/postgres/import_person_page_recovered_evidence.py) --
    still bounded to a caller-supplied, explicit page list, never an
    unscoped sweep.

    Ends by recomputing cinemorgue.title_snapshot_attempts for exactly
    these tconsts, so a title whose cast is now fully resolved actually
    flips to 'matched_checked'."""
    from pipeline.postgres.cinemorgue_title_attempts import populate_title_snapshot_attempts

    cur = conn.cursor()
    # page_type 'unknown' is included on purpose: ingest classifies a page as
    # 'title' only when its name ends in a bare "(YYYY)", so a real film page
    # named like "The Lion King (1994; animated)" is 'unknown'. Such a page only
    # has a matched title_matches row through an explicit, evidence-checked
    # recovery link (source_absent_audit), and this stays bounded to the
    # caller's tconst list.
    cur.execute(
        "SELECT sp.id, sp.raw_wikitext FROM cinemorgue.source_pages sp "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE tm.tconst = ANY(%s) AND tm.match_status = 'matched' AND sp.page_type IN ('title', 'unknown')",
        (tconsts,),
    )
    title_page_rows = cur.fetchall()
    title_page_ids = [r[0] for r in title_page_rows]

    # Bounded: only person pages that ALREADY have a claim about one of
    # these tconsts -- not every person page in the snapshot.
    cur.execute(
        "SELECT DISTINCT sp.id, sp.raw_wikitext, pm.nconst FROM cinemorgue.source_pages sp "
        "JOIN cinemorgue.outcome_claims oc ON oc.source_page_id = sp.id "
        "JOIN cinemorgue.person_matches pm ON pm.source_page_id = sp.id AND pm.match_status = 'matched' "
        "WHERE sp.page_type = 'person' AND oc.tconst = ANY(%s)", (tconsts,),
    )
    person_page_rows = cur.fetchall()

    if extra_person_page_ids:
        already = {r[0] for r in person_page_rows}
        cur.execute(
            "SELECT DISTINCT sp.id, sp.raw_wikitext, pm.nconst FROM cinemorgue.source_pages sp "
            "JOIN cinemorgue.person_matches pm ON pm.source_page_id = sp.id AND pm.match_status = 'matched' "
            "WHERE sp.page_type = 'person' AND sp.id = ANY(%s)", (extra_person_page_ids,),
        )
        for row in cur.fetchall():
            if row[0] not in already:
                person_page_rows.append(row)
                already.add(row[0])

    person_page_ids = [r[0] for r in person_page_rows]
    all_page_ids = title_page_ids + person_page_ids

    # Full recompute of derived events for these tconsts specifically
    # (not just claims sourced from the pages being reprocessed) --
    # tconst-scoped deletes are always safe here since death_events is
    # per-film. outcome_claims deletes stay page-scoped AND tconst-
    # scoped: a person page's claims about OTHER films (outside this
    # batch) are never touched.
    cur.execute(
        "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN "
        "(SELECT claim_id FROM cinemorgue.outcome_claims WHERE tconst = ANY(%s))", (tconsts,),
    )
    cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst = ANY(%s)", (tconsts,))
    cur.execute(
        "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id = ANY(%s) AND tconst = ANY(%s)",
        (all_page_ids, tconsts),
    )
    cur.execute("DELETE FROM cinemorgue.page_categories WHERE source_page_id = ANY(%s)", (title_page_ids,))
    cur.execute("DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id = ANY(%s)", (title_page_ids,))
    conn.commit()

    # Read-only lookup, not a recompute: every already-resolved person
    # page in the whole snapshot, so resolve_actor_name's first tier
    # (reuse a mentioned actor's own person-page identity) still works
    # exactly as it does in the unscoped path. Nothing here is written.
    cur.execute(
        "SELECT sp.page_title, pm.nconst FROM cinemorgue.person_matches pm "
        "JOIN cinemorgue.source_pages sp ON sp.id = pm.source_page_id "
        "WHERE pm.match_status = 'matched'",
    )
    resolved_person_pages = dict(cur.fetchall())

    cur.execute(
        "SELECT sp.id, tm.tconst FROM cinemorgue.source_pages sp "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE sp.id = ANY(%s)", (title_page_ids,),
    )
    tconst_by_title_page = dict(cur.fetchall())

    resolved_claims = []   # (page_id, nconst, tconst, RawClaim)
    unresolved_actor_count = 0
    unresolved_mentions = []
    for page_id, wikitext in title_page_rows:
        tconst = tconst_by_title_page[page_id]
        _store_categories(cur, page_id, wikitext)
        for claim in parse_title_page(wikitext or ""):
            actor_name = claim.counterpart_title_or_actor
            nconst = resolve_actor_name(cur, actor_name, resolved_person_pages, tconst) if actor_name else None
            if nconst is None:
                unresolved_actor_count += 1
                if actor_name:
                    unresolved_mentions.append((page_id, actor_name, claim.character_name))
                continue
            resolved_claims.append((page_id, nconst, tconst, claim))
    if unresolved_mentions:
        cur.executemany(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, %s, %s)", unresolved_mentions,
        )
    conn.commit()

    # Person-page claims: only the ones resolving to one of OUR tconsts
    # are re-inserted -- this same person page's claims about other
    # films (outside this batch's scope) were never deleted and are
    # correctly left alone (never re-derived here).
    person_claims_readded = 0
    for page_id, wikitext, nconst in person_page_rows:
        for claim in parse_person_page(wikitext or ""):
            if claim.medium != "film":
                continue
            title_part = claim.counterpart_title_or_actor or ""
            if "|" in title_part:
                title_str, year_str = title_part.split("|", 1)
                year = int(year_str) if year_str.isdigit() else None
            else:
                title_str, year = title_part, None
            claim_tconst = resolve_claim_title(cur, title_str, year)
            if claim_tconst in tconsts:
                resolved_claims.append((page_id, nconst, claim_tconst, claim))
                person_claims_readded += 1

    pair_claims = {}
    for page_id, nconst, tconst, claim in resolved_claims:
        status = "disputed" if claim.needs_manual_review else "unverified"
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt, manual_verification_status) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s) RETURNING claim_id",
            (page_id, nconst, tconst, claim.character_name, claim.outcome_claimed,
             claim.original_text_excerpt, status),
        )
        claim_id = cur.fetchone()[0]
        pair_claims.setdefault((nconst, tconst), []).append((claim_id, claim))
    conn.commit()

    event_count = 0
    for (nconst, tconst), pair_members in pair_claims.items():
        clusters = _cluster_claims_by_character(pair_members)
        composite_clusters = [
            m for m in clusters
            if any(c.character_name and "/" in c.character_name for _cid, c in m)
        ]
        resolved_clusters = [m for m in clusters if m not in composite_clusters]

        pair_events = []
        for members in resolved_clusters:
            depicting = [(cid, c) for cid, c in members if c.death_depiction is not None]
            if not depicting:
                continue
            primary_id, primary = max(depicting, key=lambda pair: len(pair[1].original_text_excerpt))
            detailed_outcomes = {c.canonical_outcome for _cid, c in members if c.has_details} - {"unresolved", "not_applicable"}
            canonical_outcomes = detailed_outcomes or (
                {c.canonical_outcome for _cid, c in members} - {"unresolved", "not_applicable"}
            )
            disputed = len(canonical_outcomes) > 1 or any(c.needs_manual_review for _cid, c in members)
            certainty = "disputed" if disputed else primary.certainty
            cur.execute(
                "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, "
                "death_description, presentation, certainty, finality, appearance_status, medium, "
                "event_scope, method_raw, method_normalized, death_depiction, canonical_outcome, "
                "scope_evidence) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING event_id",
                (primary_id, nconst, tconst, primary.character_name, primary.original_text_excerpt,
                 primary.presentation, certainty, primary.finality, primary.appearance_status, primary.medium,
                 primary.event_scope, primary.original_text_excerpt, primary.method_normalized,
                 primary.death_depiction, primary.canonical_outcome, primary.scope_evidence),
            )
            event_id = cur.fetchone()[0]
            cur.executemany(
                "INSERT INTO cinemorgue.death_event_sources (event_id, claim_id) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING", [(event_id, cid) for cid, _c in members],
            )
            pair_events.append((primary.character_name, event_id))
            event_count += 1

        for members in composite_clusters:
            composite_name = next((c.character_name for _cid, c in members if c.character_name), None)
            sub_names = [s.strip() for s in (composite_name or "").split("/") if s.strip()]
            linked_event_ids = {
                event_id for sub in sub_names for char_name, event_id in pair_events
                if _character_names_match(sub, char_name)
            }
            if linked_event_ids:
                cur.executemany(
                    "INSERT INTO cinemorgue.death_event_sources (event_id, claim_id) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    [(eid, cid) for eid in linked_event_ids for cid, _c in members],
                )
            else:
                cur.executemany(
                    "UPDATE cinemorgue.outcome_claims SET manual_verification_status='disputed' "
                    "WHERE claim_id = %s AND manual_verification_status != 'disputed'",
                    [(cid,) for cid, _c in members],
                )
    conn.commit()

    populate_title_snapshot_attempts(conn, tconsts)
    conn.commit()

    return {
        "titles_in_scope": len(tconsts), "title_pages_processed": len(title_page_ids),
        "person_pages_reprocessed": len(person_page_ids),
        "claims_inserted": len(resolved_claims), "person_claims_readded": person_claims_readded,
        "death_events_inserted": event_count,
        "title_claims_unresolved_actor": unresolved_actor_count,
        "unresolved_mentions_recorded": len(unresolved_mentions),
    }

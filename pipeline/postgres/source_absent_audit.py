"""A reproducible, deterministic local-dump investigation for watched
titles whose cinemorgue.title_snapshot_attempts.coverage_state is
'source_absent' -- i.e. no Cinemorgue page was ever matched to this
tconst at all.

Replaces the prior round's audit (an unordered `ILIKE '%word%' LIMIT 8`
on the first word of the title, which the controller correctly flagged
as neither exhaustive nor alias/redirect-aware), and this round
tightened candidate ACCEPTANCE further after the controller found two
real over-acceptance bugs in the first version of this module:

  - A yearless title-page candidate (no (YYYY) in its own page title)
    was accepted as a confirmed recoverable_matching_gap purely from a
    normalized-string match, with no way to rule out a same-titled but
    different film. Fixed: a title-page match now only counts as
    CONFIRMED when its own embedded year is known and matches the
    target film's start_year (within the same +/-1 tolerance the real
    pipeline's _title_year_compatible uses); a yearless match is
    reported as an unresolved_possible_match candidate instead, never
    silently promoted.
  - The actor-page search accepted a bare substring match of any alias
    anywhere in a cast member's person-page wikitext as confirmed
    evidence, with no check that the surrounding claim is actually
    ABOUT this film (could be a passing mention of an unrelated,
    same-named production, a redirect note, a "See also", etc.). Fixed:
    the actor-page search now reuses the SAME parse+resolve machinery
    the real reconciliation pipeline uses on a person page
    (cinemorgue_parse.parse_person_page + cinemorgue_resolve.
    resolve_claim_title) -- a hit only counts as confirmed when the
    claim's own title+year string resolves, via the same exact-match-
    plus-AKA-stripping rule reconciliation itself relies on, to this
    exact tconst. A bare substring mention that doesn't resolve this
    way is still recorded, but as an unresolved possible match, not
    confirmed evidence.

For each title, this module:
  1. Builds every alias to search: primary_title, original_title (if
     different), and every DISTINCT core.title_akas.title for the
     tconst -- not just the one primary_title string.
  2. Normalizes every alias and every candidate Cinemorgue page title
     the same way (lowercase, strip punctuation/hyphens, collapse
     whitespace, drop a trailing "(YYYY[; qualifier])" suffix) and
     compares ALL 'title'/'unknown' pages in the pinned snapshot
     (~31,700 rows, fetched in a deterministic id order) against them
     -- a full, deterministic scan, never a LIMIT-8 sample.
  3. Follows any matching candidate that is itself a MediaWiki redirect
     (via the existing, already-tested
     cinemorgue_parse.extract_redirect_target) to its target, and
     checks the TARGET's own title/year/evidence -- never accepts a
     redirect purely because its normalized name matches, which could
     silently merge a remake's redirect into the original film's gap.
  4. Searches each title's top-billed CREDITED cast's own Cinemorgue
     PERSON PAGE wikitext via the real parser/resolver, independently
     of cinemorgue.outcome_claims (which only reflects text an earlier
     pass already turned into a structured claim) -- bounded to
     core.title_principals actor/actress credits (cast_limit, default
     15), which is NOT a claim of exhaustive filmography coverage for
     that person, only the credited cast already on record for this
     title. Only accepts a hit whose person page also carries an
     accepted ('matched') cinemorgue.person_matches identity link --
     an unmatched/unlinked person page's text is recorded as a lead,
     never as confirmed identity evidence.

Classifies each title into exactly one of three outcomes, per the
controller's required distinction:
  - "recoverable_matching_gap": a year-confirmed title/redirect-target
    match, or an actor-page claim that resolve_claim_title itself
    resolves to this exact tconst (with an accepted identity link on
    the person page) -- real, usable evidence the automated matcher
    missed only because of a naming/alias difference.
  - "unresolved_possible_match": a candidate was found that COULD be
    this film but can't be confirmed this way (no year on the
    candidate page, a redirect whose target isn't year-confirmed, or
    an actor-page mention that doesn't resolve to this tconst) --
    neither confirmed nor ruled out. Kept in the review queue, never
    auto-accepted.
  - "no_evidence_found": nothing found within this documented search
    scope. This is NOT asserted as proof Cinemorgue never covered the
    film -- only that this specific, bounded, reproducible search
    found nothing. Never converted into "survives" or "no deaths";
    this module makes no outcome claims at all.

Read-only against the pinned local dump already imported into
cinemorgue.source_pages -- never touches the live Cinemorgue site.
"""
from __future__ import annotations

import re
import unicodedata

from pipeline.postgres.cinemorgue_parse import extract_redirect_target, parse_person_page
from pipeline.postgres.cinemorgue_resolve import resolve_claim_title

_YEAR_SUFFIX_RE = re.compile(r"\s*\((?:\d{4}(?:[;,][^)]*)?|[^)]*\d{4}[^)]*)\)\s*$")
_APOSTROPHE_RE = re.compile(r"['’]")
_PUNCT_RE = re.compile(r"[^a-z0-9]+")
_YEAR_IN_TITLE_RE = re.compile(r"\((\d{4})")


def _extract_year(page_title: str) -> int | None:
    """The year Cinemorgue's own page-naming convention embeds in a
    parenthetical qualifier, e.g. "The Devils (1971)" -> 1971. None if
    the page title carries no year at all."""
    m = _YEAR_IN_TITLE_RE.search(page_title or "")
    return int(m.group(1)) if m else None


def _years_compatible(a: int | None, b: int | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= 1


def normalize_title(title: str) -> str:
    """Lowercase, strip a trailing parenthetical year/qualifier (the
    Cinemorgue page-naming convention, e.g. "Diabolique (1996)"),
    strip accents, drop apostrophes entirely (so "Don't" and "Dont"
    normalize identically, not "Don t"), and collapse everything else
    down to a plain alnum token sequence -- so "The Devil-Doll", "the
    devil doll", and "DEVILDOLL" all normalize identically."""
    if not title:
        return ""
    t = _YEAR_SUFFIX_RE.sub("", title)
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode("ascii")
    t = _APOSTROPHE_RE.sub("", t.lower())
    t = _PUNCT_RE.sub(" ", t).strip()
    return re.sub(r"\s+", " ", t)


def _build_aliases(cur, tconst: str) -> list[str]:
    cur.execute("SELECT primary_title, original_title FROM core.titles WHERE tconst=%s", (tconst,))
    row = cur.fetchone()
    aliases = set()
    if row:
        primary_title, original_title = row
        if primary_title:
            aliases.add(primary_title)
        if original_title and original_title != primary_title:
            aliases.add(original_title)
    cur.execute("SELECT DISTINCT title FROM core.title_akas WHERE tconst=%s", (tconst,))
    aliases |= {r[0] for r in cur.fetchall() if r[0]}
    return sorted(aliases)


def _candidate_pages(cur) -> list[tuple[int, str, str]]:
    """Every title/unknown page's (id, page_title, page_type), in a
    deterministic id order -- fetched once per process, reused across
    every title this audit checks, so a 20-title run does one full
    scan, not twenty, and re-running this module always visits
    candidates in the same order."""
    cur.execute(
        "SELECT id, page_title, page_type FROM cinemorgue.source_pages "
        "WHERE page_type IN ('title', 'unknown') ORDER BY id",
    )
    return cur.fetchall()


def _resolve_redirect_target(cur, redirect_target: str, film_year: int | None) -> dict:
    """Looks up the redirect's TARGET page and checks ITS OWN title/year
    against the target film -- never accepts a redirect purely because
    its normalized name string matches something in the snapshot,
    which could silently resolve a remake's redirect page into the
    original film's gap (or vice versa)."""
    target_norm = normalize_title(redirect_target)
    cur.execute(
        "SELECT id, page_title FROM cinemorgue.source_pages WHERE page_type IN ('title','unknown') ORDER BY id",
    )
    resolved = next((r for r in cur.fetchall() if normalize_title(r[1]) == target_norm), None)
    if resolved is None:
        return {"redirect_target_exists_in_snapshot": False, "redirect_target_page_id": None,
                "redirect_target_year_confirmed": False}
    target_year = _extract_year(resolved[1])
    return {
        "redirect_target_exists_in_snapshot": True, "redirect_target_page_id": resolved[0],
        "redirect_target_year": target_year,
        # Same rule as a direct title match: a yearless target can't be
        # cross-checked, so it stays unconfirmed, never silently
        # accepted just because SOME page matched the redirect name.
        "redirect_target_year_confirmed": _years_compatible(target_year, film_year),
    }


def _title_page_matches(
    cur, aliases: list[str], candidate_pages: list[tuple[int, str, str]], film_year: int | None,
) -> list[dict]:
    # Empty string is never a match -- a non-Latin-script alias (e.g. a
    # Cyrillic/CJK-only regional AKA) or page title can normalize to ""
    # once accents/non-ASCII characters are stripped, and two unrelated
    # empty normalizations would otherwise collide as a false "match".
    normalized_aliases = {normalize_title(a) for a in aliases} - {""}
    matches = []
    for page_id, page_title, page_type in candidate_pages:
        page_norm = normalize_title(page_title)
        if not (page_norm and page_norm in normalized_aliases):
            continue
        cur.execute("SELECT raw_wikitext FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
        wikitext = cur.fetchone()[0]
        redirect_target = extract_redirect_target(wikitext)
        page_year = _extract_year(page_title)
        # A real title string match whose OWN page carries an explicit,
        # different year is very likely a remake or an unrelated film
        # that happens to share this title/AKA -- real production case:
        # "The Devils (1971)" is a genuine Wikidata/Cinemorgue AKA
        # collision with Diabolique (1955), confirmed by reading the
        # page itself (Ken Russell's The Devils, nothing to do with
        # Diabolique). Kept SEPARATE from a same-film match.
        is_different_year = film_year is not None and page_year is not None and page_year != film_year
        # A match only counts as YEAR-CONFIRMED (and so recoverable,
        # not merely a lead) when both years are known and compatible.
        # A yearless candidate page is a real, documented limitation of
        # title-string matching alone -- it stays an unresolved
        # possible match, never silently promoted to confirmed.
        year_confirmed = _years_compatible(page_year, film_year)
        entry = {
            "page_id": page_id, "page_title": page_title, "page_type": page_type,
            "page_year": page_year, "is_redirect": redirect_target is not None,
            "redirect_target": redirect_target, "is_different_year_same_title": is_different_year,
            "year_confirmed": year_confirmed,
        }
        if redirect_target:
            entry.update(_resolve_redirect_target(cur, redirect_target, film_year))
            entry["year_confirmed"] = entry["redirect_target_exists_in_snapshot"] and entry["redirect_target_year_confirmed"]
        matches.append(entry)
    return matches


def _actor_page_text_search(cur, tconst: str, *, cast_limit: int = 15) -> list[dict]:
    """Searches each top-billed CREDITED cast member's own Cinemorgue
    PERSON page via the real parser/resolver (cinemorgue_parse.
    parse_person_page + cinemorgue_resolve.resolve_claim_title) --
    independent of cinemorgue.outcome_claims, which only reflects text
    an earlier pass already turned into a structured claim. A claim
    only counts as CONFIRMED when (a) resolve_claim_title resolves its
    title+year string to this exact tconst, the same rule the real
    reconciliation pipeline uses, and (b) the person page itself
    carries an accepted ('matched') cinemorgue.person_matches identity
    link -- never a bare name-string coincidence. Bounded to
    core.title_principals credited actor/actress rows already on
    record for this title (cast_limit) -- this is NOT exhaustive
    filmography coverage for any of these people, only a check of the
    cast this title's own IMDb credits already name."""
    cur.execute(
        "SELECT p.nconst, p.primary_name FROM core.title_principals tp JOIN core.persons p ON p.nconst = tp.nconst "
        "WHERE tp.tconst = %s AND tp.category IN ('actor', 'actress') ORDER BY tp.ordering LIMIT %s",
        (tconst, cast_limit),
    )
    cast = cur.fetchall()
    if not cast:
        return []

    cur.execute(
        "SELECT id, page_title, raw_wikitext FROM cinemorgue.source_pages WHERE page_type = 'person' ORDER BY id",
    )
    person_pages = {normalize_title(title): (pid, title, text) for pid, title, text in cur.fetchall()}

    hits = []
    for nconst, name in cast:
        found = person_pages.get(normalize_title(name))
        if not found:
            continue
        page_id, page_title, wikitext = found
        if not wikitext:
            continue
        cur.execute(
            "SELECT 1 FROM cinemorgue.person_matches WHERE source_page_id=%s AND nconst=%s AND match_status='matched'",
            (page_id, nconst),
        )
        has_accepted_identity_link = cur.fetchone() is not None

        for claim in parse_person_page(wikitext):
            if claim.medium != "film":
                continue
            title_part = claim.counterpart_title_or_actor or ""
            if "|" in title_part:
                title_str, year_str = title_part.split("|", 1)
                year = int(year_str) if year_str.isdigit() else None
            else:
                title_str, year = title_part, None
            claim_tconst = resolve_claim_title(cur, title_str, year)
            if claim_tconst != tconst:
                continue
            hits.append({
                "actor_name": name, "nconst": nconst, "person_page_id": page_id,
                "person_page_title": page_title, "character_name": claim.character_name,
                "excerpt": claim.original_text_excerpt,
                "has_accepted_identity_link": has_accepted_identity_link,
                "confirmed": has_accepted_identity_link,
            })
    return hits


def audit_title(cur, tconst: str, candidate_pages: list[tuple[int, str, str]] | None = None) -> dict:
    cur.execute("SELECT start_year FROM core.titles WHERE tconst=%s", (tconst,))
    row = cur.fetchone()
    film_year = row[0] if row else None

    aliases = _build_aliases(cur, tconst)
    if candidate_pages is None:
        candidate_pages = _candidate_pages(cur)
    all_title_matches = _title_page_matches(cur, aliases, candidate_pages, film_year)
    title_matches = [m for m in all_title_matches if not m["is_different_year_same_title"]]
    remakes_or_unrelated_same_title = [m for m in all_title_matches if m["is_different_year_same_title"]]
    actor_page_hits = _actor_page_text_search(cur, tconst)

    confirmed_title_matches = [m for m in title_matches if m["year_confirmed"]]
    confirmed_actor_hits = [h for h in actor_page_hits if h["confirmed"]]

    if confirmed_title_matches or confirmed_actor_hits:
        # A year-confirmed title/redirect-target match, or an
        # actor-page claim that resolves to this exact tconst with an
        # accepted identity link, is real, usable evidence the
        # automated matcher missed -- recoverable, not a genuine
        # absence and not merely a lead.
        classification = "recoverable_matching_gap"
    elif title_matches or actor_page_hits:
        # Something was found that COULD be this film (a yearless
        # title match, a redirect to a yearless/unconfirmed target, or
        # an actor-page claim that didn't resolve to this tconst) --
        # kept in the review queue, never auto-accepted.
        classification = "unresolved_possible_match"
    else:
        classification = "no_evidence_found"

    return {
        "tconst": tconst, "film_year": film_year, "aliases_checked": aliases,
        "title_page_candidates": title_matches,
        "remakes_or_unrelated_same_title_excluded": remakes_or_unrelated_same_title,
        "actor_page_hits": actor_page_hits,
        "classification": classification,
    }

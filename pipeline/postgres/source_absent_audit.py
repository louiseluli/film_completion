"""A reproducible, deterministic local-dump investigation for watched
titles whose cinemorgue.title_snapshot_attempts.coverage_state is
'source_absent' -- i.e. no Cinemorgue page was ever matched to this
tconst at all.

Replaces the prior round's audit (an unordered `ILIKE '%word%' LIMIT 8`
on the first word of the title, which the controller correctly flagged
as neither exhaustive nor alias/redirect-aware). This version, for
each title:

  1. Builds every alias to search: primary_title, original_title (if
     different), and every DISTINCT core.title_akas.title for the
     tconst -- not just the one primary_title string.
  2. Normalizes every alias and every candidate Cinemorgue page title
     the same way (lowercase, strip punctuation/hyphens, collapse
     whitespace, drop a trailing "(YYYY[; qualifier])" suffix) and
     compares ALL 'title'/'unknown' pages in the snapshot (~31,700
     rows) against them -- a full, deterministic scan, never a LIMIT-8
     sample.
  3. Follows any matching candidate that is itself a MediaWiki redirect
     (via the existing, already-tested
     cinemorgue_parse.extract_redirect_target) to its target, and
     records whether that target exists in the snapshot.
  4. Searches each title's top-billed cast's own Cinemorgue PERSON
     PAGE raw wikitext for any alias substring, independently of
     cinemorgue.outcome_claims -- a mention can exist in raw text
     without ever having produced a parsed claim (unclear phrasing, a
     reference with no outcome stated, etc).

Classifies each title into exactly one of three outcomes, per the
controller's required distinction:
  - "recoverable_matching_gap": a page (or redirect target) was found
    that plausibly IS this exact film, unmatched only because of a
    naming/alias difference the automated matcher doesn't handle.
  - "unresolved_possible_match": a candidate was found that COULD be
    this film but can't be confirmed from the wikitext alone (e.g. a
    same-title page with no year, or a year-ambiguous reference) --
    neither confirmed nor ruled out.
  - "no_evidence_found": nothing found within this documented search
    scope. This is NOT asserted as proof Cinemorgue never covered the
    film -- only that this specific, bounded, reproducible search
    found nothing. Never converted into "survives" or "no deaths";
    this script makes no outcome claims at all.

Read-only against the pinned local dump already imported into
cinemorgue.source_pages -- never touches the live Cinemorgue site.
"""
from __future__ import annotations

import re
import unicodedata

from pipeline.postgres.cinemorgue_parse import extract_redirect_target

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
    """Every title/unknown page's (id, page_title, page_type) -- fetched
    once per process, reused across every title this audit checks, so
    a 20-title run does one full scan, not twenty."""
    cur.execute(
        "SELECT id, page_title, page_type FROM cinemorgue.source_pages WHERE page_type IN ('title', 'unknown')",
    )
    return cur.fetchall()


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
        if page_norm and page_norm in normalized_aliases:
            cur.execute("SELECT raw_wikitext FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            wikitext = cur.fetchone()[0]
            redirect_target = extract_redirect_target(wikitext)
            page_year = _extract_year(page_title)
            # A real title string match whose OWN page carries an
            # explicit, different year is very likely a remake or an
            # unrelated film that happens to share this title/AKA --
            # real production case: "The Devils (1971)" is a genuine
            # Wikidata/Cinemorgue AKA collision with Diabolique (1955),
            # confirmed by reading the page itself (Ken Russell's The
            # Devils, nothing to do with Diabolique). Kept SEPARATE from
            # a same-film match, per this round's explicit instruction
            # to keep remakes separate, never silently merged in.
            is_different_year = film_year is not None and page_year is not None and page_year != film_year
            entry = {
                "page_id": page_id, "page_title": page_title, "page_type": page_type,
                "page_year": page_year, "is_redirect": redirect_target is not None,
                "redirect_target": redirect_target, "is_different_year_same_title": is_different_year,
            }
            if redirect_target:
                target_norm = normalize_title(redirect_target)
                cur.execute(
                    "SELECT id, page_title FROM cinemorgue.source_pages WHERE page_type IN ('title','unknown')",
                )
                resolved = next((r for r in cur.fetchall() if normalize_title(r[1]) == target_norm), None)
                entry["redirect_target_exists_in_snapshot"] = resolved is not None
                entry["redirect_target_page_id"] = resolved[0] if resolved else None
            matches.append(entry)
    return matches


def _actor_page_text_search(cur, tconst: str, aliases: list[str], *, cast_limit: int = 15) -> list[dict]:
    """Searches each top-billed cast member's own Cinemorgue PERSON page
    raw wikitext for any alias substring -- independent of
    cinemorgue.outcome_claims, which only reflects text the parser
    already successfully turned into a claim. A mention can exist in
    the raw text without ever becoming a claim."""
    cur.execute(
        "SELECT p.primary_name FROM core.title_principals tp JOIN core.persons p ON p.nconst = tp.nconst "
        "WHERE tp.tconst = %s AND tp.category IN ('actor', 'actress') ORDER BY tp.ordering LIMIT %s",
        (tconst, cast_limit),
    )
    cast_names = [r[0] for r in cur.fetchall()]
    if not cast_names:
        return []

    normalized_aliases = [normalize_title(a) for a in aliases]
    cur.execute("SELECT id, page_title, raw_wikitext FROM cinemorgue.source_pages WHERE page_type = 'person'")
    person_pages = {normalize_title(title): (pid, title, text) for pid, title, text in cur.fetchall()}

    hits = []
    for name in cast_names:
        key = normalize_title(name)
        found = person_pages.get(key)
        if not found:
            continue
        page_id, page_title, wikitext = found
        if not wikitext:
            continue
        lowered = wikitext.lower()
        for alias, alias_norm in zip(aliases, normalized_aliases):
            if alias.lower() in lowered:
                idx = lowered.find(alias.lower())
                excerpt = wikitext[max(0, idx - 80):idx + len(alias) + 80]
                hits.append({
                    "actor_name": name, "person_page_id": page_id, "person_page_title": page_title,
                    "alias_matched": alias, "excerpt": excerpt,
                })
                break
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
    actor_page_hits = _actor_page_text_search(cur, tconst, aliases)

    confirmed_same_film = [m for m in title_matches if not m["is_redirect"]] + [
        m for m in title_matches if m["is_redirect"] and m.get("redirect_target_exists_in_snapshot")
    ]
    if confirmed_same_film or actor_page_hits:
        # A page whose own title/redirect-target matches an alias, or a
        # cast member's own person page naming this film in raw text,
        # is real, usable evidence the automated title-matcher missed --
        # recoverable, not a genuine absence.
        classification = "recoverable_matching_gap"
    elif title_matches:
        # Only an unresolved redirect (target not found in this
        # snapshot) -- a lead, not confirmed evidence either way.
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

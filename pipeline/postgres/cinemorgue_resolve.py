"""Conservative IMDb entity resolution for Cinemorgue pages and claims.
IMDb stays canonical throughout -- every match records its method and
confidence, and an ambiguous or unverifiable case is left unresolved
(match_status='ambiguous'/'needs_review') rather than guessed at.

Resolution order, most to least reliable:
  1. An IMDb id embedded directly in the page's own wikitext
     (imdb.com/name/nmXXXXXXX or imdb.com/title/ttXXXXXXX) -- exact,
     not a string match at all. For a TITLE page, this is still
     cross-checked against the linked tconst's own real title/year
     (see _title_year_compatible): a crowd-sourced wiki page can
     embed a wrong link (a real, confirmed case -- Cinemorgue's own
     "Hellraiser: Bloodline (1996)" page links tt0104409, which is
     actually Hellraiser III). A mismatch becomes
     match_status='source_identity_conflict', not a silent
     confidence-1.0 match, however strong the link normally is.
  2. For titles without an embedded id: normalized title+year against
     core.titles (primary_title OR original_title OR an AKA), exact
     match only -- multiple hits is 'ambiguous', zero hits is 'no_match'.
  3. For an actor name inside a claim (not the page's own subject):
     first check whether that exact Cinemorgue page title already has
     a resolved person_matches row (ties a title-page claim to the
     SAME identity as that actor's own person page, rather than
     re-deriving it from a second, independent name lookup); then a
     direct core.persons.primary_name lookup, but ONLY if it's
     unambiguous (exactly one person with that name in the whole
     cohort); if that name collides across multiple people, narrow by
     cast overlap -- exactly one of the name-colliding candidates
     credited as actor/actress on THIS specific tconst in
     core.title_principals -- never by name alone. Two or zero cast-
     overlap hits stays unresolved.
"""
from __future__ import annotations

import re
import unicodedata

from pipeline.postgres.cinemorgue_parse import (
    extract_imdb_nconst,
    extract_imdb_tconst,
    normalize_title_and_year,
)


STATED_BIRTH_YEAR_RE = re.compile(r"\]+\s*\((\d{4})\s*-")


def _person_birth_year_compatible(cur, nconst: str, raw_wikitext: str) -> tuple[bool, str]:
    """Cross-checks a directly-linked nconst's OWN real birth_year
    against the year the Cinemorgue page itself states right after its
    embedded link ("[...Name] (1983 - )") -- the person-page analog of
    _title_year_compatible. A real, confirmed case this exists for:
    Cinemorgue's "Brian Sites" page (states "1983 - ") links
    nm1052414, which is actually Helen Eigenberg (born 1961) -- a wrong
    link, not a name variant, and it had already produced a real
    misattributed death_event before this check existed. "19??" or no
    year at all is nothing to compare against, so it can't conflict."""
    stated = STATED_BIRTH_YEAR_RE.search(raw_wikitext)
    if not stated:
        return True, "no stated birth year to compare"
    stated_year = int(stated.group(1))
    cur.execute("SELECT primary_name, birth_year FROM core.persons WHERE nconst = %s", (nconst,))
    primary_name, birth_year = cur.fetchone()
    description = f"{nconst} = \"{primary_name}\" (b. {birth_year})"
    if birth_year is None:
        return True, description   # nothing to compare against -- can't conflict
    return abs(birth_year - stated_year) <= 1, description


def resolve_person_page(cur, source_page_id: int, raw_wikitext: str) -> dict:
    """Resolves a Cinemorgue PERSON page against core.persons via its
    embedded IMDb link. Returns the match dict actually inserted."""
    nconst = extract_imdb_nconst(raw_wikitext)
    if nconst is None:
        match = {"nconst": None, "match_status": "no_match", "match_method": "embedded_imdb_link",
                 "confidence": None, "evidence": None}
    else:
        cur.execute("SELECT 1 FROM core.persons WHERE nconst = %s", (nconst,))
        exists = cur.fetchone() is not None
        if not exists:
            match = {"nconst": None, "match_status": "needs_review", "match_method": "embedded_imdb_link",
                      "confidence": None, "evidence": f"imdb.com/name/{nconst}"}
        else:
            compatible, found_desc = _person_birth_year_compatible(cur, nconst, raw_wikitext)
            if compatible:
                match = {
                    "nconst": nconst, "match_status": "matched", "match_method": "embedded_imdb_link",
                    "confidence": 1.0, "evidence": f"imdb.com/name/{nconst}",
                }
            else:
                match = {
                    "nconst": None, "match_status": "source_identity_conflict",
                    "match_method": "embedded_imdb_link", "confidence": None,
                    "evidence": f"imdb.com/name/{nconst} found {found_desc}, incompatible with the page's own stated birth year",
                }
    cur.execute(
        "INSERT INTO cinemorgue.person_matches (source_page_id, nconst, match_status, match_method, "
        "confidence, evidence) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (source_page_id, match["nconst"], match["match_status"], match["match_method"],
         match["confidence"], match["evidence"]),
    )
    match["id"] = cur.fetchone()[0]
    return match


def _find_title_by_normalized_title_year(cur, title: str, year: int | None) -> list[str]:
    if year is None:
        cur.execute(
            "SELECT tconst FROM core.titles WHERE lower(primary_title) = lower(%s) "
            "OR lower(original_title) = lower(%s)", (title, title),
        )
    else:
        cur.execute(
            "SELECT tconst FROM core.titles WHERE (lower(primary_title) = lower(%s) "
            "OR lower(original_title) = lower(%s)) AND start_year = %s", (title, title, year),
        )
    direct = [r[0] for r in cur.fetchall()]
    if direct:
        return direct
    if year is None:
        return []
    cur.execute(
        "SELECT DISTINCT a.tconst FROM core.title_akas a JOIN core.titles t ON t.tconst = a.tconst "
        "WHERE lower(a.title) = lower(%s) AND t.start_year = %s", (title, year),
    )
    return [r[0] for r in cur.fetchall()]


def _loose_title_key(title: str) -> str:
    """Punctuation-, accent-, and ampersand-insensitive comparison key
    -- "Dr. Strangelove: Or, How..." and "Dr. Strangelove or: How..."
    must compare equal (real Cinemorgue vs. IMDb formatting
    differences), and so must "Compañeros"/"Companeros" and "Harry &
    Son"/"Harry and Son" (found as systematic false positives in the
    full-catalog audit -- see cinemorgue_full_catalog_audit). Only an
    actually different title should not compare equal."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    ascii_title = ascii_title.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", ascii_title.lower()).strip()


def _title_year_compatible(cur, tconst: str, norm_title: str | None, norm_year: int | None) -> tuple[bool, str]:
    """Cross-checks a directly-linked tconst's OWN real title/year
    (core.titles, AKAs included) against the Cinemorgue page's own
    title/year -- a source-supplied id is strong evidence, but not
    infallible on a community-edited wiki. Returns (compatible,
    description-of-what-was-found) so a conflict can be recorded with
    real evidence, not just a bare flag."""
    cur.execute("SELECT primary_title, original_title, start_year FROM core.titles WHERE tconst = %s", (tconst,))
    primary_title, original_title, start_year = cur.fetchone()
    description = f"{tconst} = \"{primary_title}\" ({start_year})"
    if norm_title is None:
        return True, description   # nothing to compare against -- can't conflict
    norm_key = _loose_title_key(norm_title)
    title_ok = False
    for t in (primary_title, original_title):
        if not t:
            continue
        key = _loose_title_key(t)
        if key == norm_key or norm_key in key or key in norm_key:
            title_ok = True
            break
    if not title_ok:
        cur.execute("SELECT title FROM core.title_akas WHERE tconst = %s", (tconst,))
        title_ok = any(_loose_title_key(r[0]) == norm_key for r in cur.fetchall())
    year_ok = norm_year is None or start_year is None or abs(start_year - norm_year) <= 1
    return (title_ok and year_ok), description


def resolve_title_page(cur, source_page_id: int, page_title: str, raw_wikitext: str) -> dict:
    """Resolves a Cinemorgue TITLE page against core.titles: embedded
    IMDb link first, else exact normalized title+year (AKA-inclusive)."""
    embedded_tconst = extract_imdb_tconst(raw_wikitext)
    norm_title, norm_year = normalize_title_and_year(page_title)

    if embedded_tconst:
        cur.execute("SELECT 1 FROM core.titles WHERE tconst = %s", (embedded_tconst,))
        exists = cur.fetchone() is not None
        if exists:
            compatible, found_desc = _title_year_compatible(cur, embedded_tconst, norm_title, norm_year)
        else:
            compatible, found_desc = True, None
        if exists and not compatible:
            match = {
                "tconst": None, "match_status": "source_identity_conflict",
                "match_method": "imdb_link_direct", "confidence": None,
                "normalized_title": norm_title, "normalized_year": norm_year,
                "alternative_title_evidence": (
                    f"embedded link points to {found_desc}, but Cinemorgue's own page is titled "
                    f"\"{page_title}\" -- title/year mismatch, needs human review"
                ),
                "cast_overlap_evidence": None,
            }
        else:
            match = {
                "tconst": embedded_tconst if exists else None,
                "match_status": "matched" if exists else "needs_review",
                "match_method": "imdb_link_direct", "confidence": 1.0 if exists else None,
                "normalized_title": norm_title, "normalized_year": norm_year,
                "alternative_title_evidence": None, "cast_overlap_evidence": None,
            }
    else:
        candidates = _find_title_by_normalized_title_year(cur, norm_title, norm_year)
        if len(candidates) == 1:
            match = {
                "tconst": candidates[0], "match_status": "matched", "match_method": "title_year_exact",
                "confidence": 0.9, "normalized_title": norm_title, "normalized_year": norm_year,
                "alternative_title_evidence": None, "cast_overlap_evidence": None,
            }
        elif len(candidates) > 1:
            match = {
                "tconst": None, "match_status": "ambiguous", "match_method": "title_year_exact",
                "confidence": None, "normalized_title": norm_title, "normalized_year": norm_year,
                "alternative_title_evidence": f"{len(candidates)} candidates: {candidates}",
                "cast_overlap_evidence": None,
            }
        else:
            match = {
                "tconst": None, "match_status": "no_match", "match_method": "title_year_exact",
                "confidence": None, "normalized_title": norm_title, "normalized_year": norm_year,
                "alternative_title_evidence": None, "cast_overlap_evidence": None,
            }

    cur.execute(
        "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
        "normalized_year, match_method, confidence, alternative_title_evidence, cast_overlap_evidence) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (source_page_id, match["tconst"], match["match_status"], match["normalized_title"],
         match["normalized_year"], match["match_method"], match["confidence"],
         match["alternative_title_evidence"], match["cast_overlap_evidence"]),
    )
    match["id"] = match.get("id")
    return match


def resolve_actor_name(
    cur, actor_name: str, resolved_person_pages: dict[str, str], tconst: str | None = None,
) -> str | None:
    """actor_name is the (unresolved) actor string from a title-page
    claim. resolved_person_pages maps {cinemorgue page_title: nconst}
    from already-resolved person pages in this batch -- checked first
    so a title-page claim about 'Vincent Price' reuses the SAME
    identity as his own person page rather than a second independent
    lookup. Falls back to an exact core.persons.primary_name match
    only when no such Cinemorgue person page/match exists; if that
    name collides across MULTIPLE people (a real, if rare, case --
    e.g. two actors both named "Robert Russell"), narrows by cast
    overlap: exactly one of the colliding candidates is credited as
    actor/actress on tconst itself. This is structural evidence (this
    specific film's own known cast), never a guess from the name
    alone -- two or zero cast-overlap hits falls through to a check of
    this pair's own persisted resolution evidence (see
    cinemorgue_person_import), which is authoritative regardless of
    what core.persons.primary_name collisions exist -- a person
    resolved via title-specific name.basics knownForTitles evidence
    may not be a title_principals cast member at all, and importing
    them can itself make their name newly ambiguous for this same
    lookup going forward."""
    if actor_name in resolved_person_pages:
        return resolved_person_pages[actor_name]
    cur.execute("SELECT nconst FROM core.persons WHERE primary_name = %s", (actor_name,))
    rows = cur.fetchall()
    if len(rows) == 1:
        return rows[0][0]
    if len(rows) > 1 and tconst:
        candidate_nconsts = [r[0] for r in rows]
        cur.execute(
            "SELECT DISTINCT nconst FROM core.title_principals WHERE tconst = %s "
            "AND category IN ('actor', 'actress') AND nconst = ANY(%s)",
            (tconst, candidate_nconsts),
        )
        cast_matches = cur.fetchall()
        if len(cast_matches) == 1:
            return cast_matches[0][0]
    if tconst:
        # A person already resolved via title-specific name.basics
        # knownForTitles evidence (cinemorgue_person_import) may not be
        # a title_principals cast member at all -- that's exactly why
        # cast overlap above can't find them. Worse, IMPORTING them can
        # itself make primary_name collide with an unrelated person who
        # shares it, breaking the plain len(rows)==1 tier for this same
        # name going forward. Their own persisted resolution evidence
        # is authoritative for this specific pair regardless.
        cur.execute(
            "SELECT candidate_nconst FROM cinemorgue.person_identity_candidates "
            "WHERE mentioned_name = %s AND tconst = %s AND resolved = true", (actor_name, tconst),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    return None


_TRAILING_PAREN_RE = re.compile(r"^(?P<base>.*?)\s*\((?P<parenthetical>[^)]*)\)\s*$")


def resolve_claim_title(cur, title: str, year: int | None) -> str | None:
    """For a PERSON-page claim's unresolved 'Title|Year' string --
    same conservative rule as resolve_title_page's fallback path:
    exactly one candidate or nothing.

    Real case this fallback exists for: a Cinemorgue person-page bullet
    like "'''Diabolique''' (''Les Diaboliques; The Devils; The
    Friends'') '''(1955)'''" leaves an embedded AKA parenthetical in
    the title string once the trailing year is stripped --
    "Diabolique (Les Diaboliques; The Devils; The Friends)" -- which
    never exact-matches core.titles.primary_title on its own (found
    via Vera Clouzot's and Pamela Carme's person pages, both of which
    have this exact shape). If the direct lookup finds nothing AND the
    title string ends in a parenthetical, retry once with it stripped
    -- never a fuzzy/partial match, still the same exact-title-plus-
    year rule, just applied to the base title instead of the
    AKA-decorated one."""
    candidates = _find_title_by_normalized_title_year(cur, title, year)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        return None   # genuinely ambiguous -- never guess
    m = _TRAILING_PAREN_RE.match(title)
    if not m or not m.group("base"):
        return None
    candidates = _find_title_by_normalized_title_year(cur, m.group("base"), year)
    return candidates[0] if len(candidates) == 1 else None

"""Conservative IMDb entity resolution for Cinemorgue pages and claims.
IMDb stays canonical throughout -- every match records its method and
confidence, and an ambiguous or unverifiable case is left unresolved
(match_status='ambiguous'/'needs_review') rather than guessed at.

Resolution order, most to least reliable:
  1. An IMDb id embedded directly in the page's own wikitext
     (imdb.com/name/nmXXXXXXX or imdb.com/title/ttXXXXXXX) -- exact,
     not a string match at all.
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

from pipeline.postgres.cinemorgue_parse import (
    extract_imdb_nconst,
    extract_imdb_tconst,
    normalize_title_and_year,
)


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
        match = {
            "nconst": nconst if exists else None,
            "match_status": "matched" if exists else "needs_review",
            "match_method": "embedded_imdb_link",
            "confidence": 1.0 if exists else None,
            "evidence": f"imdb.com/name/{nconst}",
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


def resolve_title_page(cur, source_page_id: int, page_title: str, raw_wikitext: str) -> dict:
    """Resolves a Cinemorgue TITLE page against core.titles: embedded
    IMDb link first, else exact normalized title+year (AKA-inclusive)."""
    embedded_tconst = extract_imdb_tconst(raw_wikitext)
    norm_title, norm_year = normalize_title_and_year(page_title)

    if embedded_tconst:
        cur.execute("SELECT 1 FROM core.titles WHERE tconst = %s", (embedded_tconst,))
        exists = cur.fetchone() is not None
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
    alone -- two or zero cast-overlap hits stays unresolved."""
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
    return None


def resolve_claim_title(cur, title: str, year: int | None) -> str | None:
    """For a PERSON-page claim's unresolved 'Title|Year' string --
    same conservative rule as resolve_title_page's fallback path:
    exactly one candidate or nothing."""
    candidates = _find_title_by_normalized_title_year(cur, title, year)
    return candidates[0] if len(candidates) == 1 else None

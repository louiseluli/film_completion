"""Cinemorgue wikitext parsing: extracts IMDb identity evidence and
death/survival claims from person and title pages. Cinemorgue is
crowdsourced with no enforced page structure -- this is a best-effort,
regex-based extractor built directly against real dump content (see
the commit introducing this module for the actual sampled pages), not
a formal grammar. It will misparse some pages; every claim keeps its
`original_text_excerpt` and starts `manual_verification_status =
'unverified'` precisely so those cases can be found and reviewed
rather than silently trusted.

Source authority: IMDb URLs embedded directly in a page's wikitext
(`imdb.com/name/nmXXXXXXX` on person pages, `imdb.com/title/ttXXXXXXX`
on some title pages) are the highest-confidence identity evidence
available -- an exact id, not a name/title string to fuzzy-match. Used
whenever present; title pages without one fall back to normalized
title+year matching against core.titles.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

IMDB_NAME_RE = re.compile(r"imdb\.com/name/(nm\d+)", re.IGNORECASE)
IMDB_TITLE_RE = re.compile(r"imdb\.com/title/(tt\d+)", re.IGNORECASE)

SURVIVE_RE = re.compile(r"\bsurviv(e[sd]?|ing)\b", re.IGNORECASE)
NEGATED_SURVIVE_RE = re.compile(r"\b(does not|doesn'?t|never|fails to)\s+surviv", re.IGNORECASE)
UNCLEAR_RE = re.compile(r"\b(unclear|unknown fate|ambiguous)\b", re.IGNORECASE)
OFF_SCREEN_RE = re.compile(r"\boff[\s-]?screen\b", re.IGNORECASE)
ON_SCREEN_RE = re.compile(r"\bon[\s-]?screen\b", re.IGNORECASE)
MENTIONED_RE = re.compile(r"\b(mentioned|off-screen death is mentioned|it is mentioned)\b", re.IGNORECASE)
IMPLIED_CERTAINTY_RE = re.compile(r"\(presumably\)|\bpresumably\b|\bimplied\b", re.IGNORECASE)


def strip_wiki_markup(text: str) -> str:
    """[[target|display]] -> display; [[target]] -> target;
    [url display] -> display; strips bold/italic markers. Deliberately
    simple -- good enough for the bullet-list content this targets,
    not a general wikitext renderer."""
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\s+([^\]]+)\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\]", "", text)
    text = text.replace("'''", "").replace("''", "")
    return text


def extract_imdb_nconst(raw_wikitext: str) -> str | None:
    m = IMDB_NAME_RE.search(raw_wikitext)
    return m.group(1) if m else None


def extract_imdb_tconst(raw_wikitext: str) -> str | None:
    m = IMDB_TITLE_RE.search(raw_wikitext)
    return m.group(1) if m else None


def extract_categories(raw_wikitext: str) -> list[str]:
    return re.findall(r"\[\[Category:([^\]|]+)(?:\|[^\]]*)?\]\]", raw_wikitext)


def normalize_title_and_year(page_title: str) -> tuple[str, int | None]:
    """'House of Wax (1953)' -> ('House of Wax', 1953)."""
    m = re.search(r"^(.*?)\s*\((\d{4})\)\s*$", page_title.strip())
    if m:
        return m.group(1).strip(), int(m.group(2))
    return page_title.strip(), None


@dataclass
class RawClaim:
    character_name: str | None
    outcome_claimed: str      # 'dies' | 'survives' | 'unclear'
    original_text_excerpt: str
    visibility: str | None    # 'on_screen' | 'off_screen' | 'mentioned' | 'unclear' | None
    certainty: str            # 'stated' | 'implied' | 'disputed'
    counterpart_title_or_actor: str | None = None   # the OTHER side of the claim, unresolved here


def _classify_outcome(description: str) -> str:
    if description and SURVIVE_RE.search(description) and not NEGATED_SURVIVE_RE.search(description):
        return "survives"
    if description and UNCLEAR_RE.search(description):
        return "unclear"
    return "dies"


def _classify_visibility(description: str) -> str | None:
    if not description:
        return None
    if OFF_SCREEN_RE.search(description):
        return "off_screen"
    if ON_SCREEN_RE.search(description):
        return "on_screen"
    if MENTIONED_RE.search(description):
        return "mentioned"
    return None


def _classify_certainty(description: str) -> str:
    if description and IMPLIED_CERTAINTY_RE.search(description):
        return "implied"
    return "stated"


PERSON_DEATHS_SECTION_RE = re.compile(r"==\s*Film Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL)
PERSON_BULLET_RE = re.compile(
    r"^\*\s*(?P<title_year>.+?)\s*\[(?P<character>[^\]]*)\]:\s*(?P<description>.+)$",
)


def parse_person_page(raw_wikitext: str) -> list[RawClaim]:
    """Returns one RawClaim per '==Film Deaths==' bullet, with the
    (unresolved) title string + year kept in counterpart_title_or_actor
    for the caller to resolve against core.titles."""
    section_match = PERSON_DEATHS_SECTION_RE.search(raw_wikitext)
    if not section_match:
        return []
    claims = []
    for line in section_match.group(1).splitlines():
        line = line.strip()
        if not line.startswith("*"):
            continue
        cleaned = strip_wiki_markup(line)
        m = PERSON_BULLET_RE.match(cleaned)
        if not m:
            continue
        title_year = m.group("title_year")
        year_match = re.search(r"\((\d{4})\)\s*$", title_year)
        title = title_year[: year_match.start()].strip() if year_match else title_year.strip()
        year = int(year_match.group(1)) if year_match else None
        description = m.group("description").strip()
        claims.append(RawClaim(
            character_name=m.group("character").strip() or None,
            outcome_claimed=_classify_outcome(description),
            original_text_excerpt=line,
            visibility=_classify_visibility(description),
            certainty=_classify_certainty(description),
            counterpart_title_or_actor=f"{title}|{year}" if year else title,
        ))
    return claims


TITLE_DEATHS_SECTION_RE = re.compile(
    r"==\s*(Male|Female)\s+Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL,
)
TITLE_BULLET_RE = re.compile(
    r"^\*\s*\[\[(?P<actor>[^\]|]+)(?:\|[^\]]+)?\]\]\s*(?:\[(?P<character>[^\]]*)\])?\s*(?P<note>.*)$",
)


def parse_title_page(raw_wikitext: str) -> list[RawClaim]:
    """Returns one RawClaim per '==Male/Female Deaths==' bullet, with
    the (unresolved) actor name kept in counterpart_title_or_actor."""
    claims = []
    for _gender, section_text in TITLE_DEATHS_SECTION_RE.findall(raw_wikitext):
        for line in section_text.splitlines():
            line = line.strip()
            if not line.startswith("*"):
                continue
            cleaned = line.replace("'''", "").replace("''", "")
            m = TITLE_BULLET_RE.match(cleaned)
            if not m:
                continue
            note = (m.group("note") or "").lstrip(": ").strip()
            claims.append(RawClaim(
                character_name=(m.group("character") or "").strip() or None,
                outcome_claimed=_classify_outcome(note),
                original_text_excerpt=line,
                visibility=_classify_visibility(note),
                certainty=_classify_certainty(note),
                counterpart_title_or_actor=m.group("actor").strip(),
            ))
    return claims

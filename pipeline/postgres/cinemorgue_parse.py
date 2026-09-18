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

Only the page's own subject (a person page's IMDb-linked person, or
the actor named at the start of a title-page bullet) ever becomes a
claim's subject -- a [[linked name]] mentioned INSIDE a description
(the killer, a witness, a co-star) is never treated as a second death
subject. There is currently no structural way for this parser to do
otherwise: character/actor extraction only reads the bullet's own
leading position, never arbitrary wikilinks in the free-text tail.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

IMDB_NAME_RE = re.compile(r"imdb\.com/name/(nm\d+)", re.IGNORECASE)
IMDB_TITLE_RE = re.compile(r"imdb\.com/title/(tt\d+)", re.IGNORECASE)

SURVIVE_RE = re.compile(r"\bsurviv(e[sd]?|ing)\b", re.IGNORECASE)
NEGATED_SURVIVE_RE = re.compile(r"\b(does not|doesn'?t|never|fails to)\s+surviv", re.IGNORECASE)
UNCLEAR_RE = re.compile(
    r"\b(unclear|unknown fate|ambiguous|fate remains unknown|may die|possibly killed|it'?s arguable)\b",
    re.IGNORECASE,
)
OFF_SCREEN_RE = re.compile(r"\boff[\s-]?screen\b", re.IGNORECASE)
ON_SCREEN_RE = re.compile(r"\bon[\s-]?screen\b", re.IGNORECASE)
MENTIONED_RE = re.compile(r"\b(mentioned|off-screen death is mentioned|it is mentioned|is revealed that)\b", re.IGNORECASE)
ARCHIVAL_RE = re.compile(r"\barchival?\s+footage\b|\bstock footage\b", re.IGNORECASE)

PROBABLE_CERTAINTY_RE = re.compile(r"\(presumably\)|\bpresumably\b|\bprobably\b", re.IGNORECASE)
POSSIBLE_CERTAINTY_RE = re.compile(
    r"\bmay die\b|\bpossibly\b|\bfate remains unknown\b|\bit'?s arguable\b", re.IGNORECASE,
)

REFERENCED_ONLY_RE = re.compile(
    r"\b(does not|doesn'?t|didn'?t)\s+appear\s+in\s+this\s+(movie|film)\b", re.IGNORECASE,
)
VOICE_RE = re.compile(r"\bvoice(d|s)?\s+(role|only|of)?\b|\bvoice[\s-]?over\b", re.IGNORECASE)

FLASHBACK_RE = re.compile(r"\bflashback\b", re.IGNORECASE)
TIME_LOOP_RE = re.compile(r"\btime[\s-]?loop\b|\bloops?\b", re.IGNORECASE)
VISION_RE = re.compile(r"\b(vision|dream|daydream|hallucination)\b", re.IGNORECASE)
ALTERNATE_TIMELINE_RE = re.compile(r"\balternate\s+(timeline|universe|reality)\b", re.IGNORECASE)

REVERSED_FINALITY_RE = re.compile(
    r"\brestored\b|\bbrought back\b|\bundone\b|\bresurrect|\brevived\b|\bsuspended animation\b", re.IGNORECASE,
)
RETCONNED_FINALITY_RE = re.compile(r"\breveal(s|ed)?\b.{0,40}\b(actually|really)\b", re.IGNORECASE)

METHOD_KEYWORDS = [
    ("shooting", r"\bshot\b|\bshoots?\b|\bgunned down\b"),
    ("stabbing", r"\bstab(bed|s)?\b|\bknifed\b"),
    ("drowning", r"\bdrown(ed|s|ing)?\b"),
    ("burning", r"\bburn(ed|s|t|ing)?\b|\bfire\b|\bcrematorium\b"),
    ("strangulation", r"\bstrangl(ed|es|ing)\b|\bchoked\b"),
    ("hanging", r"\bhang(ed|s|ing)\b|\bneck snaps?\b"),
    ("poisoning", r"\bpoison(ed|s|ing)?\b"),
    ("crushing", r"\bcrush(ed|es|ing)?\b"),
    ("explosion", r"\bexplo(sion|des|ded)\b|\bblast\b|\bbomb(ed|s)?\b"),
    ("bludgeoning", r"\bbludgeon(ed|s|ing)?\b|\bhammer\b|\bbrick\b"),
    ("stone", r"\bturn(ed|s)?\s+(in)?to\s+stone\b"),
    ("illness", r"\bseptic(a)?emia\b|\bdisease\b|\billness\b|\brespiratory failure\b|\bmuscular dystrophy\b"),
    ("old_age", r"\bold age\b|\bpassage of time\b"),
    ("suicide", r"\bsuicide\b|\bkill(s|ed)? himself\b|\bkill(s|ed)? herself\b"),
    ("car_crash", r"\bcar crash\b|\brun over\b|\bvehicle\b"),
    ("falling", r"\bfalls?\b.{0,15}\b(off|from|into)\b|\bfell\b"),
]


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
    presentation: str | None    # 'on_screen' | 'off_screen' | 'mentioned' | 'archival' | None
    certainty: str            # 'confirmed' | 'probable' | 'possible' | 'disputed'
    medium: str               # 'film' | 'television_episode' | 'television_series' | 'video_game'
    finality: str             # 'permanent' | 'temporary' | 'reversed' | 'retconned' | 'unknown'
    appearance_status: str | None   # 'credited' | 'voice' | 'character_referenced_only' | None
    event_scope: str          # 'main_story' | 'flashback' | 'vision' | 'alternate_timeline' | 'time_loop'
    method_normalized: str | None
    counterpart_title_or_actor: str | None = None   # the OTHER side of the claim, unresolved here


def _classify_outcome(description: str) -> str:
    if description and SURVIVE_RE.search(description) and not NEGATED_SURVIVE_RE.search(description):
        return "survives"
    if description and UNCLEAR_RE.search(description):
        return "unclear"
    return "dies"


def _classify_presentation(description: str) -> str | None:
    if not description:
        return None
    if ARCHIVAL_RE.search(description):
        return "archival"
    if OFF_SCREEN_RE.search(description):
        return "off_screen"
    if ON_SCREEN_RE.search(description):
        return "on_screen"
    if MENTIONED_RE.search(description):
        return "mentioned"
    return None


def _classify_certainty(description: str) -> str:
    if not description:
        return "confirmed"
    if POSSIBLE_CERTAINTY_RE.search(description):
        return "possible"
    if PROBABLE_CERTAINTY_RE.search(description):
        return "probable"
    return "confirmed"


def _classify_appearance_status(description: str) -> str | None:
    if not description:
        return None
    if REFERENCED_ONLY_RE.search(description):
        return "character_referenced_only"
    if VOICE_RE.search(description):
        return "voice"
    return None


def _classify_event_scope(description: str) -> str:
    if not description:
        return "main_story"
    if TIME_LOOP_RE.search(description):
        return "time_loop"
    if FLASHBACK_RE.search(description):
        return "flashback"
    if ALTERNATE_TIMELINE_RE.search(description):
        return "alternate_timeline"
    if VISION_RE.search(description):
        return "vision"
    return "main_story"


def _classify_finality(description: str, outcome: str) -> str:
    if not description:
        return "unknown"
    if REVERSED_FINALITY_RE.search(description):
        return "reversed"
    if RETCONNED_FINALITY_RE.search(description):
        return "retconned"
    if outcome == "dies":
        return "permanent"
    return "unknown"


def _normalize_method(description: str) -> str | None:
    if not description:
        return None
    for method, pattern in METHOD_KEYWORDS:
        if re.search(pattern, description, re.IGNORECASE):
            return method
    return None


def _build_claim(character, description, excerpt, medium, counterpart) -> RawClaim:
    outcome = _classify_outcome(description)
    return RawClaim(
        character_name=character or None,
        outcome_claimed=outcome,
        original_text_excerpt=excerpt,
        presentation=_classify_presentation(description),
        certainty=_classify_certainty(description),
        medium=medium,
        finality=_classify_finality(description, outcome),
        appearance_status=_classify_appearance_status(description),
        event_scope=_classify_event_scope(description),
        method_normalized=_normalize_method(description),
        counterpart_title_or_actor=counterpart,
    )


# section header pattern -> medium. Order matters: more specific
# headers (Television/Video Game) are matched before the generic
# "Film Deaths" section they're distinguished from.
PERSON_SECTION_MEDIA = [
    (re.compile(r"==\s*Film Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL), "film"),
    (re.compile(r"==\s*Television Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL), "television_episode"),
    (re.compile(r"==\s*Video Game Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL), "video_game"),
]
PERSON_BULLET_RE = re.compile(
    r"^\*\s*(?P<title_year>.+?)\s*\[(?P<character>[^\]]*)\]:\s*(?P<description>.+)$",
)


def parse_person_page(raw_wikitext: str) -> list[RawClaim]:
    """Returns one RawClaim per bullet under Film/Television/Video Game
    Deaths, tagged with the medium its own section implies. The
    (unresolved) title string + year is kept in
    counterpart_title_or_actor for the caller to resolve against
    core.titles -- television episodes and video games won't resolve
    against core.titles (movie-scoped) and are correctly left
    unmatched rather than forced into a false movie match."""
    claims = []
    for section_re, medium in PERSON_SECTION_MEDIA:
        section_match = section_re.search(raw_wikitext)
        if not section_match:
            continue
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
            claims.append(_build_claim(
                m.group("character").strip(), description, line, medium,
                f"{title}|{year}" if year else title,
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
    the (unresolved) actor name kept in counterpart_title_or_actor.
    Always medium='film' -- title pages here are only ever created for
    films (see cinemorgue_ingest.classify_page)."""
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
            claims.append(_build_claim(
                (m.group("character") or "").strip(), note, line, "film", m.group("actor").strip(),
            ))
    return claims

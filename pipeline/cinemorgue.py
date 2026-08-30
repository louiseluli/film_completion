#!/usr/bin/env python3
"""cinemorgue.py – Enrich titles and persons with character-death data
from the Cinemorgue Fandom wiki.

Usage:
    python pipeline/cinemorgue.py                 # enrich all enriched titles
    python pipeline/cinemorgue.py --title tt0120338   # enrich single title
    python pipeline/cinemorgue.py --person nm0000138  # enrich single person
    python pipeline/cinemorgue.py --limit 50          # enrich first N un-scraped titles
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sqlite3
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH

log = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)

# ── Constants ────────────────────────────────────────────

CINEMORGUE_API = "https://cinemorgue.fandom.com/api.php"
_REQUEST_DELAY = 0.5          # seconds between API calls (be polite)
_last_request: float = 0.0
_backoff: float = 0.0         # extra delay after a 429, mirrors pipeline.enrich's per-service backoff
_JITTER_FRACTION = 0.35       # +0-35% random jitter, so request timing isn't perfectly periodic

# Cinemorgue's own convention for an empty section is a literal placeholder
# bullet line ('* None'), not an omitted/empty section — e.g. Life Is
# Beautiful (1997)'s Female Deaths section is literally "* None" verbatim.
# Without filtering these, they parse as a real entry with actor_name/
# film_title == "None".
_PLACEHOLDER_VALUES = {"none", "n/a", "tbd", "unknown", "-"}


def _is_placeholder(value: str | None) -> bool:
    if value is None:
        return False
    # Strip trailing punctuation ("None." with a period) before matching —
    # confirmed live on The Artist (tt1655442): Cinemorgue's own "empty
    # section" convention sometimes ends with a period, which a bare
    # set-membership check misses entirely.
    return value.strip().rstrip(".!?;:").strip().lower() in _PLACEHOLDER_VALUES

# ── Schema ───────────────────────────────────────────────

CINEMORGUE_SCHEMA = """
-- Character deaths scraped from Cinemorgue wiki
CREATE TABLE IF NOT EXISTS cinemorgue_deaths (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst          TEXT,               -- IMDb title ID (may be NULL if unmatched)
    nconst          TEXT,               -- IMDb person ID (may be NULL if unmatched)
    actor_name      TEXT NOT NULL,
    character_name  TEXT,
    film_title      TEXT,
    film_year       INTEGER,
    death_description TEXT,
    death_sex       TEXT,               -- 'male' | 'female' (from movie page section)
    qualifiers      TEXT,               -- 'mentioned', 'possible', 'not confirmed', etc.
    source_page     TEXT,               -- wiki page name
    source_type     TEXT,               -- 'film' or 'artist'
    scraped_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(actor_name, film_title, film_year, character_name)
);
CREATE INDEX IF NOT EXISTS idx_cm_deaths_tconst ON cinemorgue_deaths(tconst);
CREATE INDEX IF NOT EXISTS idx_cm_deaths_nconst ON cinemorgue_deaths(nconst);
CREATE INDEX IF NOT EXISTS idx_cm_deaths_film   ON cinemorgue_deaths(film_title, film_year);

-- Death-scene categories per actor (from wiki categories)
CREATE TABLE IF NOT EXISTS cinemorgue_death_categories (
    actor_name  TEXT NOT NULL,
    nconst      TEXT,
    category    TEXT NOT NULL,
    PRIMARY KEY (actor_name, category)
);
CREATE INDEX IF NOT EXISTS idx_cm_cat_nconst ON cinemorgue_death_categories(nconst);

-- Track which pages have been scraped (avoid re-scraping)
CREATE TABLE IF NOT EXISTS cinemorgue_scraped (
    page_name   TEXT PRIMARY KEY,
    page_type   TEXT NOT NULL,       -- 'film' or 'artist'
    scraped_at  TEXT DEFAULT (datetime('now'))
);
"""


def ensure_schema(conn: sqlite3.Connection):
    """Create Cinemorgue tables if they don't exist."""
    # Use individual execute() calls instead of executescript() so that
    # PRAGMA busy_timeout / WAL mode are respected (executescript ignores them).
    for stmt in CINEMORGUE_SCHEMA.split(";"):
        stmt = stmt.strip()
        if stmt:
            conn.execute(stmt)
    conn.commit()
    log.info("Cinemorgue schema ready.")


# ── MediaWiki API helpers ────────────────────────────────

def _throttle():
    """Polite rate-limiting. Batch 9 canary lockout finding: a perfectly
    fixed 0.5s cadence with no jitter and no backoff escalation on 429
    (unlike every other source's `_throttle(service)` in
    pipeline/enrich.py) made Cinemorgue traffic both more mechanical-
    looking and slower to back off once actually rate-limited. Mirrors
    that existing, already-proven contract: jittered base delay, plus
    honoring an elevated `_backoff` set by `_handle_cinemorgue_rate_limit`
    until a genuine 2xx response clears it."""
    global _last_request
    delay = max(_REQUEST_DELAY, _backoff) * (1 + random.random() * _JITTER_FRACTION)
    elapsed = time.time() - _last_request
    if elapsed < delay:
        time.sleep(delay - elapsed)
    _last_request = time.time()


def _handle_cinemorgue_rate_limit(response: requests.Response) -> bool:
    """If `response` is HTTP 429, honor Retry-After (or a 5s default),
    elevate `_backoff` so subsequent `_throttle()` calls back off harder,
    and return True (caller should retry). A genuine 2xx response clears
    the elevated backoff to 0. Mirrors `pipeline.enrich._handle_rate_limit`
    exactly, including the Batch 5.1.1 fix (only 2xx clears backoff, not
    "any non-429" -- a 4xx/5xx that isn't 429 must never be misread as
    recovery)."""
    global _backoff
    if response.status_code == 429:
        try:
            retry_after = int(response.headers.get("Retry-After", 5))
        except (TypeError, ValueError):
            retry_after = 5
        _backoff = max(_backoff, retry_after + 1)
        log.warning("  Cinemorgue rate-limited (429). Backing off %ds…", _backoff)
        time.sleep(_backoff)
        return True
    if 200 <= response.status_code < 300:
        _backoff = 0.0
    return False


class CinemorgueSourceFailure(Exception):
    """Raised by `_api_get(..., raise_on_failure=True)` when the API
    fails after all retries — distinct from a genuine successful
    response that simply has no `parse`/search-result data (a real
    "page does not exist," which MediaWiki reports as 200 OK with an
    `error` key, not a transport error). Only raised by the
    `raise_on_failure=True` callers (`get_wikitext_or_raise`/
    `search_pages_or_raise`, used only by
    `find_cinemorgue_film_page_structured`) — the original `get_wikitext`/
    `search_pages`/`_find_cinemorgue_film_page`/`enrich_title_deaths`/
    `enrich_person_deaths` call path is completely unchanged and never
    raises this, zero regression risk to their existing tested
    behavior."""


def _api_get(params: dict, *, raise_on_failure: bool = False) -> dict | None:
    """Call the Cinemorgue MediaWiki API with throttling and retry.

    Batch 2: previously a single transient network blip immediately gave
    up (no retry at all, unlike every other source's `_tmdb_get`/
    `_ddd_get`/`_wikidata_get`, all of which retry 3x with backoff) —
    at 892k-title scale that meant ordinary network hiccups looked
    identical to "genuinely no page," wasting the full multi-request
    search-fallback chain for no reason.

    `raise_on_failure=False` (default, unchanged): returns None after
    exhausting retries — the original, still-used-by-`get_wikitext`/
    `search_pages` contract. `raise_on_failure=True`: raises
    `CinemorgueSourceFailure` instead, so a caller built to distinguish
    "genuinely no page" from "source failed" (see
    `find_cinemorgue_film_page_structured`) can tell the two apart —
    both cases still ultimately trace back through this one retry loop,
    just reported differently.

    Batch 9: a 429 is now handled explicitly (honoring Retry-After,
    elevating `_backoff`) before falling through to the generic
    exception path, mirroring `_tmdb_get`/`_ddd_get`/`_wikidata_get`'s
    existing contract exactly — a 429 still counts as one of the 3
    attempts, matching those callers."""
    params["format"] = "json"
    for attempt in range(3):
        _throttle()
        try:
            resp = requests.get(CINEMORGUE_API, params=params, timeout=15)
        except requests.RequestException as e:
            log.warning("Cinemorgue API request failed (attempt %d/3): %s", attempt + 1, e)
            if attempt < 2:
                time.sleep(2 ** attempt)
            continue
        if _handle_cinemorgue_rate_limit(resp):
            continue  # retry after backoff
        try:
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:
            log.warning("Cinemorgue API request failed (attempt %d/3): %s", attempt + 1, e)
            if attempt < 2:
                time.sleep(2 ** attempt)
    log.warning("Cinemorgue API request failed after 3 attempts.")
    if raise_on_failure:
        raise CinemorgueSourceFailure(f"Cinemorgue API failed after 3 attempts: {params}")
    return None


def get_wikitext(page_name: str) -> str | None:
    """Fetch raw wikitext for a Cinemorgue page."""
    data = _api_get({
        "action": "parse",
        "page": page_name,
        "prop": "wikitext",
    })
    if not data or "parse" not in data:
        return None
    return data["parse"]["wikitext"]["*"]


def get_wikitext_or_raise(page_name: str) -> str | None:
    """Same as `get_wikitext`, but raises `CinemorgueSourceFailure`
    instead of returning None on an exhausted-retry API failure — a
    returned None here always means a genuine successful response with
    no wikitext (page doesn't exist), never a failure. Used only by
    `find_cinemorgue_film_page_structured`."""
    data = _api_get({
        "action": "parse",
        "page": page_name,
        "prop": "wikitext",
    }, raise_on_failure=True)
    if not data or "parse" not in data:
        return None
    return data["parse"]["wikitext"]["*"]


def search_pages_or_raise(query: str, limit: int = 5) -> list[str]:
    """Same as `search_pages`, but raises `CinemorgueSourceFailure`
    instead of returning [] on an exhausted-retry API failure."""
    data = _api_get({
        "action": "opensearch",
        "search": query,
        "limit": limit,
        "namespace": "0",
    }, raise_on_failure=True)
    if not data or len(data) < 2:
        return []
    return data[1]


def search_pages(query: str, limit: int = 5) -> list[str]:
    """Search for pages on Cinemorgue wiki."""
    data = _api_get({
        "action": "opensearch",
        "search": query,
        "limit": limit,
        "namespace": "0",
    })
    if not data or len(data) < 2:
        return []
    return data[1]  # list of page titles


# ── Wikitext Parsers ────────────────────────────────────

def _find_section_body(wikitext: str, required_words: tuple[str, ...]) -> str | None:
    """Find a wikitext '==Header==' section whose header contains every
    word in required_words, and return the text between it and the next
    header (or end of page). Returns None if no matching header exists.

    Real Cinemorgue pages format the same conceptual section wildly
    differently across articles — confirmed directly against the site:
    '==Male Deaths==', '==Male Deaths:==', '== Male Deaths ==', and even
    '==Female Death:==' (singular) all appear on real, IMDb-verified
    pages. Matching by header *meaning* (do "male" and "death" both
    appear, regardless of case/punctuation/pluralization/spacing) rather
    than an exact text/regex pattern avoids having to enumerate every
    formatting variant by hand — and still missing the next one.
    """
    # Split into alternating [preamble, header, body, header, body, ...]
    # on any '==...==' header line.
    parts = re.split(r'\n==([^=\n]+)==[ \t]*\n', "\n" + wikitext)
    for i in range(1, len(parts) - 1, 2):
        header_lower = parts[i].lower()
        if all(word in header_lower for word in required_words):
            return parts[i + 1]
    return None


def _strip_wiki_markup(text: str) -> str:
    """Remove wiki markup from text, preserving readable content."""
    # Remove [[File:...]] and [[Image:...]]
    text = re.sub(r'\[\[(?:File|Image):[^\]]*\]\]', '', text)
    # Convert [[Page|Label]] → Label
    text = re.sub(r'\[\[(?:[^|\]]*\|)?([^\]]*)\]\]', r'\1', text)
    # Convert [http://... Label] → Label
    text = re.sub(r'\[https?://[^\s\]]+ ([^\]]*)\]', r'\1', text)
    # Remove [http://...]
    text = re.sub(r'\[https?://[^\]]*\]', '', text)
    # Remove bold/italic markers
    text = text.replace("'''''", "").replace("'''", "").replace("''", "")
    # Clean up whitespace
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def _extract_qualifiers(text: str) -> tuple[str, str | None]:
    """Extract qualifiers like (mentioned), (possible), (not confirmed) from text."""
    qualifiers = []
    for qual in ("mentioned", "possible", "not confirmed", "off-screen",
                 "dream sequence", "flashback", "hallucination"):
        pattern = rf'\(({qual})\)'
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            qualifiers.append(match.group(1).lower())
            text = text[:match.start()] + text[match.end():]
    text = text.strip()
    return text, ", ".join(qualifiers) if qualifiers else None


def parse_artist_page(wikitext: str) -> list[dict]:
    """Parse an artist's Cinemorgue page for film death entries.

    Expected wikitext format:
      ==Film Deaths==
      *'''''Film Title''''' '''(Year)''' [''Character'']: Death description.
    """
    deaths = []
    section_text = None
    for required_words in (
        ("film", "death"), ("tv", "death"), ("video", "game", "death"),
        ("anime", "death"), ("music", "video", "death"),
    ):
        section_text = _find_section_body(wikitext, required_words)
        if section_text is not None:
            break
    if section_text is None:
        return deaths

    for line in section_text.split("\n"):
        line = line.strip()
        if not line.startswith("*"):
            continue

        entry = _parse_death_entry(line)
        if entry:
            deaths.append(entry)

    return deaths


def _parse_film_title_year(text: str) -> tuple[str | None, int | None, str]:
    """Extract film title and year from the beginning of a death entry line.

    Handles patterns like:
      '''''Film Title''''' '''(Year)'''
      '''''[[Page|Film Title]]''''' '''[[Page|(Year)]]'''
      '''[[Page|''Film Title'' (Year)]]'''
    """
    # Pattern 1: '''''[[Link|Title]]''''' '''[[Link|(Year)]]'''
    m = re.match(
        r"\*\s*'*\[\[([^|]*)\|([^\]]*)\]\]'*\s*'*\[\[(?:[^|]*)\|\((\d{4})\)\]\]'*",
        text
    )
    if m:
        title = _strip_wiki_markup(m.group(2))
        year = int(m.group(3))
        remainder = text[m.end():].strip()
        return title, year, remainder

    # Pattern 2: '''''Title''''' '''(Year)'''
    m = re.match(
        r"\*\s*'{2,5}(.*?)'{2,5}\s*'{2,3}\(?(\d{4})\)?'{2,3}",
        text
    )
    if m:
        title = _strip_wiki_markup(m.group(1))
        year = int(m.group(2))
        remainder = text[m.end():].strip()
        return title, year, remainder

    # Pattern 3: '''[[Link|''Title'' (Year)]]'''
    m = re.match(
        r"\*\s*'{2,3}\[\[([^|]*)\|''([^']*)'' \((\d{4})\)\]\]'{2,3}",
        text
    )
    if m:
        title = _strip_wiki_markup(m.group(2))
        year = int(m.group(3))
        remainder = text[m.end():].strip()
        return title, year, remainder

    # Pattern 4: Link with year in parens
    m = re.match(
        r"\*\s*'{0,5}\[\[([^\]]*)\]\]'{0,5}\s*'{0,3}\(?(\d{4})\)?'{0,3}",
        text
    )
    if m:
        link_text = m.group(1)
        title = link_text.split("|")[-1] if "|" in link_text else link_text
        title = _strip_wiki_markup(title)
        year = int(m.group(2))
        remainder = text[m.end():].strip()
        return title, year, remainder

    # Fallback: look for any bold/italic title followed by a year
    m = re.match(
        r"\*\s*'{0,5}([\w][\w\s:',\-–—\.!?&]+?)'{0,5}\s*'*\(?(\d{4})\)?'*",
        text
    )
    if m:
        title = _strip_wiki_markup(m.group(1))
        year = int(m.group(2))
        remainder = text[m.end():].strip()
        return title, year, remainder

    return None, None, text


def _extract_bracketed_character(text: str) -> tuple[str, str] | None:
    """Extract character name from bracket-enclosed pattern in remainder text.

    Handles nested brackets like [''[https://.../ Name]''] by finding the
    matching outer bracket pair and stripping all wiki markup inside.

    Returns (character_name, remaining_text) or None.
    """
    text = text.lstrip()
    if not text.startswith("["):
        return None

    # Find matching closing bracket — handle nesting
    depth = 0
    end = -1
    for i, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                end = i
                break

    if end < 0:
        return None

    inner = text[1:end]  # content between outermost [ ]
    remainder = text[end + 1:].strip()

    # Strip wiki markup (bold/italic markers, links) from the character name
    character = _strip_wiki_markup(inner).strip()
    if not character:
        return None

    return character, remainder


def _parse_death_entry(line: str) -> dict | None:
    """Parse a single death entry line from an artist page."""
    film_title, film_year, remainder = _parse_film_title_year(line)
    if not film_title or _is_placeholder(film_title):
        return None

    # Extract character name: [''Character Name''] or [Character Name]
    # Handle nested brackets (e.g. [''[https://en.wikipedia.org/wiki/X Name]''])
    character = None
    description = ""
    # Strip stray bold/italic markers before the character bracket
    clean_remainder = remainder.lstrip("' ")
    char_match = _extract_bracketed_character(clean_remainder)
    if char_match:
        character, description = char_match
    else:
        description = remainder

    # Clean up description
    if description.startswith(":"):
        description = description[1:].strip()
    description = _strip_wiki_markup(description)

    # Extract qualifiers
    if description:
        description, qualifiers = _extract_qualifiers(description)
    else:
        qualifiers = None

    # Clean character name
    if character:
        character = _strip_wiki_markup(character)

    return {
        "film_title": film_title.strip(),
        "film_year": film_year,
        "character_name": character,
        "death_description": description or None,
        "qualifiers": qualifiers,
    }


def parse_film_page(wikitext: str) -> list[dict]:
    """Parse a film's Cinemorgue page for death entries.

    Expected format:
      ==Male Deaths==
      *[[Actor Name]] [''Character Name'']
      ==Female Deaths==
      *[[Actor Name]] [''Character Name''] (qualifier)
    """
    deaths = []

    for required_words, sex in [(("male", "death"), "male"), (("female", "death"), "female")]:
        section_text = _find_section_body(wikitext, required_words)
        if section_text is None:
            continue

        for line in section_text.split("\n"):
            line = line.strip()
            if not line.startswith("*"):
                continue

            entry = _parse_film_death_line(line)
            if entry:
                entry["death_sex"] = sex
                deaths.append(entry)

    return deaths


def _parse_film_death_line(line: str) -> dict | None:
    """Parse a single death line from a film page.

    Format: *[[Actor Name]] [''Character Name''] (qualifier)
    Or:     * Actor Name [Character Name]
    """
    # Remove leading *
    text = line.lstrip("* ")

    # Extract actor name — can be [[Actor Name]] or plain text
    actor_match = re.match(r'\[\[([^\]]+)\]\]', text)
    if actor_match:
        actor_name = actor_match.group(1)
        if "|" in actor_name:
            actor_name = actor_name.split("|")[-1]
        actor_name = actor_name.strip()
        remainder = text[actor_match.end():].strip()
    else:
        # Plain text actor: take everything before the first [
        bracket_pos = text.find("[")
        if bracket_pos > 0:
            actor_name = text[:bracket_pos].strip()
            remainder = text[bracket_pos:].strip()
        else:
            # No character bracket at all
            actor_name = _strip_wiki_markup(text).strip()
            remainder = ""

    if not actor_name or _is_placeholder(actor_name):
        return None

    # Extract character name from [''Character''] or [Character]
    character = None
    rest = remainder
    char_result = _extract_bracketed_character(remainder)
    if char_result:
        character, rest = char_result

    # Extract qualifiers from remainder
    rest, qualifiers = _extract_qualifiers(rest)

    return {
        "actor_name": actor_name,
        "character_name": character,
        "qualifiers": qualifiers,
    }


def extract_death_categories(wikitext: str) -> list[str]:
    """Extract death-scene category names from wiki categories.

    Categories like: [[Category:Death scenes by shooting]]
    """
    categories = []
    for match in re.finditer(r'\[\[Category:(Death scenes[^\]]+)\]\]', wikitext):
        categories.append(match.group(1))
    return categories


def extract_imdb_link(wikitext: str) -> str | None:
    """Extract IMDb ID from the top of a wiki page.

    Looks for patterns like: [http://www.imdb.com/title/tt0120338/ Title]
    or [http://www.imdb.com/name/nm0000138/ Name]
    """
    m = re.search(r'imdb\.com/title/(tt\d+)', wikitext)
    if m:
        return m.group(1)
    m = re.search(r'imdb\.com/name/(nm\d+)', wikitext)
    if m:
        return m.group(1)
    return None


# ── Title/Person Matching ────────────────────────────────

def _film_page_matches(wikitext: str, tconst: str) -> bool:
    """True unless the page's own embedded IMDb link contradicts tconst.

    Cinemorgue's page search is keyword-based, not identity-based — e.g.
    searching "Bicycle Thieves 1948" can return "The Man from Colorado
    (1948)" as a top result simply because both are 1948 films with a
    Deaths section. Verified against the real site: this matched "Life Is
    Beautiful" (tt0118799) to "Paradise Road"'s page (embedded IMDb link
    tt0119859) and "The Matrix" (tt0133093) to "The Matrix Revolutions"
    (tt0242653) — actively attaching a completely different film's deaths
    to the wrong title. A page missing an IMDb link entirely is treated as
    unverifiable-but-not-contradicted (title+year match alone still applies).
    """
    linked_id = extract_imdb_link(wikitext)
    return linked_id is None or linked_id == tconst


def _has_death_section(wikitext: str) -> bool:
    """True if the page has a Male or Female Deaths section, tolerant of
    the same real-world header formatting variation as _find_section_body
    (a naive literal '==Male Deaths==' substring check misses pages using
    '==Male Deaths:==', '== Male Deaths ==', or singular 'Death')."""
    return (
        _find_section_body(wikitext, ("male", "death")) is not None
        or _find_section_body(wikitext, ("female", "death")) is not None
    )


def _find_cinemorgue_film_page(conn: sqlite3.Connection, tconst: str) -> str | None:
    """Try to find a Cinemorgue page for a given title.

    Strategy:
    1. Construct likely page name from title + year
    2. Try the MediaWiki API
    3. Fall back to search

    Every candidate is cross-checked against its own embedded IMDb link
    (see _film_page_matches) before being accepted — a title+year name
    match alone is not enough to trust the page belongs to this tconst,
    and a search-fallback match by itself is not trustworthy at all.
    """
    row = conn.execute(
        "SELECT primaryTitle, originalTitle, startYear FROM titles WHERE tconst = ?",
        (tconst,)
    ).fetchone()
    if not row:
        return None

    title = row["primaryTitle"]
    year = row["startYear"]

    if not title or not year:
        return None

    # Try exact page name: "Title (Year)"
    page_name = f"{title} ({year})"
    wikitext = get_wikitext(page_name)
    if wikitext and _has_death_section(wikitext):
        if _film_page_matches(wikitext, tconst):
            return page_name
        log.warning("  Cinemorgue page '%s' has a mismatched IMDb link — skipping.", page_name)

    # Try original title if different
    orig = row["originalTitle"]
    if orig and orig != title:
        page_name2 = f"{orig} ({year})"
        wikitext2 = get_wikitext(page_name2)
        if wikitext2 and _has_death_section(wikitext2):
            if _film_page_matches(wikitext2, tconst):
                return page_name2
            log.warning("  Cinemorgue page '%s' has a mismatched IMDb link — skipping.", page_name2)

    # Fall back to search — reject TV series pages (contain 'series' in parens).
    # Search relevance alone is not trustworthy (see _film_page_matches); an
    # IMDb link match is required, not just optional, for a search result.
    results = search_pages(f"{title} {year}", limit=3)
    for r in results:
        # Cinemorgue names TV show pages like "Title (YYYY series)"
        if "series)" in r.lower():
            continue
        wt = get_wikitext(r)
        if wt and _has_death_section(wt) and extract_imdb_link(wt) == tconst:
            return r

    return None


# ── Structured page lookup (Batch 2 finalization: bulk-safe path) ─────

CINEMORGUE_LOOKUP_FOUND = "found"
CINEMORGUE_LOOKUP_NO_MATCH = "no_match"
CINEMORGUE_LOOKUP_SOURCE_FAILURE = "source_failure"


@dataclass(frozen=True)
class CinemorguePageLookupResult:
    status: str
    page_name: str | None


def find_cinemorgue_film_page_by_title(
    tconst: str, title: str | None, original_title: str | None, year: int | None,
) -> CinemorguePageLookupResult:
    """Network-only variant of `find_cinemorgue_film_page_structured`
    that takes title metadata directly instead of reading it from a
    live `conn` — every acquisition-wave manifest already carries
    primaryTitle/originalTitle/startYear per title, so this needs no
    DB connection at all and is safe to call from a worker thread
    (Batch 8.1, mirrors `pipeline.enrich.fetch_title_ddd`'s network-
    only, no-shared-connection contract). Identical matching strategy
    and FOUND/NO_MATCH/SOURCE_FAILURE outcome semantics as the
    `conn`-based function, which is now a thin wrapper around this
    one — see it below for the DB-read step this skips."""
    if not title or not year:
        return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)

    try:
        page_name = f"{title} ({year})"
        wikitext = get_wikitext_or_raise(page_name)
        if wikitext and _has_death_section(wikitext):
            if _film_page_matches(wikitext, tconst):
                return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, page_name)
            log.warning("  Cinemorgue page '%s' has a mismatched IMDb link — skipping.", page_name)

        if original_title and original_title != title:
            page_name2 = f"{original_title} ({year})"
            wikitext2 = get_wikitext_or_raise(page_name2)
            if wikitext2 and _has_death_section(wikitext2):
                if _film_page_matches(wikitext2, tconst):
                    return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, page_name2)
                log.warning("  Cinemorgue page '%s' has a mismatched IMDb link — skipping.", page_name2)

        results = search_pages_or_raise(f"{title} {year}", limit=3)
        for r in results:
            if "series)" in r.lower():
                continue
            wt = get_wikitext_or_raise(r)
            if wt and _has_death_section(wt) and extract_imdb_link(wt) == tconst:
                return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, r)

        return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)
    except CinemorgueSourceFailure:
        return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_SOURCE_FAILURE, None)


def find_cinemorgue_film_page_structured(conn: sqlite3.Connection, tconst: str) -> CinemorguePageLookupResult:
    """Same matching strategy as `_find_cinemorgue_film_page` (exact
    page name, then original title, then IMDb-link-verified search
    fallback — that function is left completely unchanged and still
    backs `enrich_title_deaths`/the existing tests), but with an
    unambiguous FOUND/NO_MATCH/SOURCE_FAILURE result: any
    `CinemorgueSourceFailure` raised by the underlying `_or_raise` API
    calls short-circuits immediately to SOURCE_FAILURE — a search that
    completes (successfully, even if every individual lookup came back
    empty) without ever hitting that exception is a genuine NO_MATCH,
    never confused with a failure the way a bare `None` return would be.

    Batch 8.1: now a thin `conn`-reading wrapper around
    `find_cinemorgue_film_page_by_title`, which holds the actual
    matching logic — unchanged behavior for this function's existing
    callers."""
    row = conn.execute(
        "SELECT primaryTitle, originalTitle, startYear FROM titles WHERE tconst = ?",
        (tconst,),
    ).fetchone()
    if not row:
        return CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None)
    return find_cinemorgue_film_page_by_title(
        tconst, row["primaryTitle"], row["originalTitle"], row["startYear"],
    )


def fetch_cinemorgue_page_lookups_batch(
    titles: list[tuple[str, str | None, str | None, int | None]], *, max_workers: int = 1,
) -> dict[str, CinemorguePageLookupResult]:
    """Bounded, network-only batch lookup for multiple titles at once
    (Batch 8.1). `titles` is a list of
    (tconst, primary_title, original_title, year) tuples — the same
    metadata every acquisition-wave manifest already carries per
    title. No SQLite connection is created or shared across workers;
    persistence (`enrich_title_deaths` for the FOUND subset) stays
    entirely the caller's responsibility and stays serial, mirroring
    `pipeline.enrich.fetch_title_ddd_batch`'s contract exactly.

    max_workers is hard-capped at 2, matching the DDD-accepted
    concurrency ceiling (Batch 4.1A/4.1B) — Cinemorgue's own
    `_throttle()` is the same lock-free, per-process politeness delay
    DDD's already is, so the same accepted concurrency risk profile
    applies here, not a new one."""
    if max_workers < 1 or max_workers > 2:
        raise ValueError(f"max_workers must be 1 or 2, got {max_workers}")
    from concurrent.futures import ThreadPoolExecutor

    results: dict[str, CinemorguePageLookupResult] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_tconst = {
            executor.submit(find_cinemorgue_film_page_by_title, tconst, title, original_title, year): tconst
            for tconst, title, original_title, year in titles
        }
        for future, tconst in future_to_tconst.items():
            results[tconst] = future.result()
    return results


def _find_cinemorgue_artist_page(
    conn: sqlite3.Connection, nconst: str
) -> str | None:
    """Try to find a Cinemorgue page for a given person.

    Same IMDb-link verification as _find_cinemorgue_film_page — a name
    match alone (especially via search) isn't enough to trust the page
    belongs to this nconst.
    """
    row = conn.execute(
        "SELECT primaryName FROM persons WHERE nconst = ?", (nconst,)
    ).fetchone()
    if not row or not row["primaryName"]:
        return None

    name = row["primaryName"]
    category_word_sets = (
        ("film", "death"), ("tv", "death"), ("video", "game", "death"),
        ("anime", "death"), ("music", "video", "death"),
    )

    def _has_any_death_category(wt: str) -> bool:
        return any(_find_section_body(wt, words) is not None for words in category_word_sets)

    # Try exact page name
    wikitext = get_wikitext(name)
    if wikitext and _has_any_death_category(wikitext):
        linked_id = extract_imdb_link(wikitext)
        if linked_id is None or linked_id == nconst:
            return name
        log.warning("  Cinemorgue page '%s' has a mismatched IMDb link — skipping.", name)

    # Try search — require IMDb link confirmation, same reasoning as the
    # film-page search fallback.
    results = search_pages(name, limit=3)
    for r in results:
        wt = get_wikitext(r)
        if wt and _has_any_death_category(wt) and extract_imdb_link(wt) == nconst:
            return r

    return None


def _match_tconst(
    conn: sqlite3.Connection, film_title: str, film_year: int | None
) -> str | None:
    """Try to match a film title + year to a tconst in our database."""
    if not film_title:
        return None

    # Exact match on primaryTitle + year
    params: list[Any] = [film_title]
    query = "SELECT tconst FROM titles WHERE primaryTitle = ?"
    if film_year:
        query += " AND startYear = ?"
        params.append(film_year)
    query += " AND titleType IN ('movie','tvMovie') LIMIT 1"
    row = conn.execute(query, params).fetchone()
    if row:
        return row["tconst"]

    # Try originalTitle
    params2: list[Any] = [film_title]
    query2 = "SELECT tconst FROM titles WHERE originalTitle = ?"
    if film_year:
        query2 += " AND startYear = ?"
        params2.append(film_year)
    query2 += " AND titleType IN ('movie','tvMovie') LIMIT 1"
    row2 = conn.execute(query2, params2).fetchone()
    if row2:
        return row2["tconst"]

    return None


def _match_nconst(conn: sqlite3.Connection, actor_name: str) -> str | None:
    """Try to match an actor name to an nconst in our database."""
    if not actor_name:
        return None

    row = conn.execute(
        "SELECT nconst FROM persons WHERE primaryName = ? LIMIT 1",
        (actor_name,)
    ).fetchone()
    return row["nconst"] if row else None


# ── Enrichment Functions ─────────────────────────────────

def enrich_title_deaths(conn: sqlite3.Connection, tconst: str, *, force: bool = False) -> int:
    """Scrape Cinemorgue for a given title and store character deaths.

    Returns the number of death entries stored.
    """
    page_name = _find_cinemorgue_film_page(conn, tconst)
    if not page_name:
        log.debug("No Cinemorgue page found for %s", tconst)
        return 0

    # Check if already scraped. Skipped under force=True, e.g. for a
    # user-triggered "Refresh" button — the wiki page may have been edited
    # since our last scrape (new cast deaths added, etc). Without this,
    # the button was a silent no-op for any already-scraped page: it
    # always hit this early return regardless of what the caller wanted.
    if not force and conn.execute(
        "SELECT 1 FROM cinemorgue_scraped WHERE page_name = ?", (page_name,)
    ).fetchone():
        log.debug("Already scraped: %s", page_name)
        return 0

    wikitext = get_wikitext(page_name)
    if not wikitext:
        return 0

    deaths = parse_film_page(wikitext)
    if not deaths:
        log.debug("No deaths found on page: %s", page_name)
        # Still mark as scraped (page exists but no deaths section)
        conn.execute(
            "INSERT OR IGNORE INTO cinemorgue_scraped(page_name, page_type) VALUES (?, 'film')",
            (page_name,)
        )
        conn.commit()
        return 0

    count = 0
    title_row = conn.execute(
        "SELECT primaryTitle, startYear FROM titles WHERE tconst = ?", (tconst,)
    ).fetchone()
    film_title = title_row["primaryTitle"] if title_row else page_name
    film_year = title_row["startYear"] if title_row else None

    for d in deaths:
        nconst = _match_nconst(conn, d["actor_name"])
        # Upsert rather than INSERT OR IGNORE: film pages never carry a death
        # description (just actor+character), while the artist-page pass
        # (enrich_person_deaths, below) does. Whichever pass runs first
        # claims the row under the UNIQUE(actor_name, film_title, film_year,
        # character_name) key; IGNORE would then silently drop the other
        # pass's description forever. COALESCE keeps whichever fields are
        # already non-null and only fills in genuine gaps.
        conn.execute("""
            INSERT INTO cinemorgue_deaths
                (tconst, nconst, actor_name, character_name, film_title,
                 film_year, death_description, death_sex, qualifiers,
                 source_page, source_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'film')
            ON CONFLICT(actor_name, film_title, film_year, character_name) DO UPDATE SET
                tconst = COALESCE(cinemorgue_deaths.tconst, excluded.tconst),
                nconst = COALESCE(cinemorgue_deaths.nconst, excluded.nconst),
                death_description = COALESCE(cinemorgue_deaths.death_description, excluded.death_description),
                death_sex = COALESCE(cinemorgue_deaths.death_sex, excluded.death_sex),
                qualifiers = COALESCE(cinemorgue_deaths.qualifiers, excluded.qualifiers)
        """, (
            tconst, nconst, d["actor_name"], d.get("character_name"),
            film_title, film_year, d.get("death_description"),
            d.get("death_sex"), d.get("qualifiers"),
            page_name,
        ))
        count += 1

    # Mark as scraped
    conn.execute(
        "INSERT OR IGNORE INTO cinemorgue_scraped(page_name, page_type) VALUES (?, 'film')",
        (page_name,)
    )
    conn.commit()
    log.info("Stored %d deaths for %s (%s)", count, tconst, page_name)
    return count


# ── Durable title-level state wrapper (Batch 2) ────────────────────────

CINEMORGUE_TITLE_MATCHED = "matched"
CINEMORGUE_TITLE_NO_MATCH = "no_match"
CINEMORGUE_TITLE_SOURCE_FAILURE = "source_failure"


def persist_cinemorgue_lookup_result(
    conn: sqlite3.Connection, tconst: str, lookup: CinemorguePageLookupResult, *, force: bool = False,
) -> str:
    """DB-only Cinemorgue persistence layer (Batch 8.1A fetch/persist
    split, mirrors `pipeline.enrich.persist_title_ddd_result` exactly).
    `lookup` must already be a completed FOUND/NO_MATCH result from
    `find_cinemorgue_film_page_structured` / `find_cinemorgue_film_page_by_title`
    / `fetch_cinemorgue_page_lookups_batch` — SOURCE_FAILURE must never
    reach here (its "stays retryable, nothing recorded" contract is
    enforced the same way DDD's is: this function raises rather than
    silently accepting it, so a batch runner can never accidentally
    persist a failed lookup as a durable no-match).

    Returns CINEMORGUE_TITLE_MATCHED / CINEMORGUE_TITLE_NO_MATCH,
    identical outcome semantics to `enrich_title_cinemorgue`, which
    (below) now composes a fresh lookup with this function."""
    if lookup.status not in (CINEMORGUE_LOOKUP_FOUND, CINEMORGUE_LOOKUP_NO_MATCH):
        raise ValueError(
            f"persist_cinemorgue_lookup_result requires a FOUND or NO_MATCH lookup, "
            f"got {lookup.status!r} (SOURCE_FAILURE must never be persisted)"
        )

    from pipeline.cinemorgue_attempts import (
        CINEMORGUE_MATCHED as _CM_CACHE_MATCHED,
        CINEMORGUE_NO_MATCH as _CM_CACHE_NO_MATCH,
        record_attempt as record_cinemorgue_attempt,
        table_exists as cinemorgue_attempts_table_exists,
    )

    cache_installed = cinemorgue_attempts_table_exists(conn)

    if lookup.status == CINEMORGUE_LOOKUP_NO_MATCH:
        if cache_installed:
            record_cinemorgue_attempt(conn, tconst, _CM_CACHE_NO_MATCH)
            conn.commit()
        return CINEMORGUE_TITLE_NO_MATCH

    # FOUND — same rollback guard enrich_title_cinemorgue always had.
    try:
        enrich_title_deaths(conn, tconst, force=force)
        if cache_installed:
            record_cinemorgue_attempt(conn, tconst, _CM_CACHE_MATCHED)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return CINEMORGUE_TITLE_MATCHED


def enrich_title_cinemorgue(conn: sqlite3.Connection, tconst: str, *, force: bool = False) -> str:
    """Durable-state wrapper around `enrich_title_deaths` (left
    unchanged) via `pipeline.cinemorgue_attempts`. `cinemorgue_scraped`
    is keyed by page_name and cannot represent "this title was searched
    and no page exists" at all (a no-match title has no page_name) —
    this closes that gap so an 892k-title resume doesn't re-run the same
    multi-request FILM-PAGE search on every pass for every title whose
    film page previously came back NO_MATCH. Returns
    CINEMORGUE_TITLE_MATCHED / _NO_MATCH / _SOURCE_FAILURE.

    Batch 4.1A terminology note: NO_MATCH here means only that
    `enrich_title_deaths`'s film-page search found nothing — it is NOT
    a claim that `cinemorgue_deaths` has zero rows for this title. A
    separate, independently-run pathway (`enrich_person_deaths`,
    `source_type='artist'`) writes into the same `cinemorgue_deaths`
    table keyed by person, and Batch 4's 1000-title validation found
    real titles (~1-4% per chunk) with person-sourced death rows
    despite a NO_MATCH film-page state. Treat NO_MATCH as "no film page
    found," never as "no Cinemorgue data exists," in any future
    coverage reporting or UI. No schema change; this is a terminology
    fix only — see project-batch4-1000-validation-findings memory.

    Batch 2 finalization: classification now uses
    `find_cinemorgue_film_page_structured` (unambiguous FOUND/NO_MATCH/
    SOURCE_FAILURE) instead of the original `_find_cinemorgue_film_page`
    (bare None for both no-match and failure) — a SOURCE_FAILURE is never
    durably cached as NO_MATCH here, closing the exact risk of caching a
    transient outage as "this movie does not exist." `enrich_title_deaths`
    itself (and `_find_cinemorgue_film_page`) remain completely unchanged
    and still back the pre-existing tests.

    A confirmed page is MATCHED regardless of death count: page
    existence, not death-entry count, is what "matched" means here. Not
    durably recorded (and therefore safely retryable on the next pass)
    when the underlying page search cannot conclusively resolve — same
    "absence == retryable" convention as every other Batch 2 attempt
    table."""
    from pipeline.cinemorgue_attempts import (
        CINEMORGUE_MATCHED as _CM_CACHE_MATCHED,
        CINEMORGUE_NO_MATCH as _CM_CACHE_NO_MATCH,
        attempt_state as cinemorgue_attempt_state,
        table_exists as cinemorgue_attempts_table_exists,
    )

    cache_installed = cinemorgue_attempts_table_exists(conn)

    if not force and cache_installed:
        state = cinemorgue_attempt_state(conn, tconst)
        if state == _CM_CACHE_MATCHED:
            return CINEMORGUE_TITLE_MATCHED
        if state == _CM_CACHE_NO_MATCH:
            return CINEMORGUE_TITLE_NO_MATCH

    lookup = find_cinemorgue_film_page_structured(conn, tconst)

    if lookup.status == CINEMORGUE_LOOKUP_SOURCE_FAILURE:
        # Never durably cached, never treated as no-match — stays retryable.
        return CINEMORGUE_TITLE_SOURCE_FAILURE

    # Batch 8.1A: FOUND/NO_MATCH persistence now lives in
    # persist_cinemorgue_lookup_result, so a batch runner can reuse the
    # exact same helper for a pre-fetched lookup — unchanged behavior here.
    return persist_cinemorgue_lookup_result(conn, tconst, lookup, force=force)


def enrich_person_deaths(conn: sqlite3.Connection, nconst: str, *, force: bool = False) -> int:
    """Scrape Cinemorgue for a person's death filmography.

    Returns the number of death entries stored.
    """
    page_name = _find_cinemorgue_artist_page(conn, nconst)
    if not page_name:
        log.debug("No Cinemorgue page found for %s", nconst)
        return 0

    # See the matching comment in enrich_title_deaths: force=True bypasses
    # this skip so a "Refresh" button actually does something on an
    # already-scraped page, instead of being a permanent no-op.
    if not force and conn.execute(
        "SELECT 1 FROM cinemorgue_scraped WHERE page_name = ?", (page_name,)
    ).fetchone():
        log.debug("Already scraped: %s", page_name)
        return 0

    wikitext = get_wikitext(page_name)
    if not wikitext:
        return 0

    deaths = parse_artist_page(wikitext)
    categories = extract_death_categories(wikitext)
    imdb_id = extract_imdb_link(wikitext)

    person_row = conn.execute(
        "SELECT primaryName FROM persons WHERE nconst = ?", (nconst,)
    ).fetchone()
    actor_name = person_row["primaryName"] if person_row else page_name

    count = 0
    for d in deaths:
        tconst = _match_tconst(conn, d["film_title"], d.get("film_year"))
        # See the matching comment in enrich_film_deaths: upsert so a film
        # page's bare row (no description) doesn't permanently block this
        # richer artist-page version from filling in death_description.
        conn.execute("""
            INSERT INTO cinemorgue_deaths
                (tconst, nconst, actor_name, character_name, film_title,
                 film_year, death_description, death_sex, qualifiers,
                 source_page, source_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'artist')
            ON CONFLICT(actor_name, film_title, film_year, character_name) DO UPDATE SET
                tconst = COALESCE(cinemorgue_deaths.tconst, excluded.tconst),
                nconst = COALESCE(cinemorgue_deaths.nconst, excluded.nconst),
                death_description = COALESCE(cinemorgue_deaths.death_description, excluded.death_description),
                qualifiers = COALESCE(cinemorgue_deaths.qualifiers, excluded.qualifiers)
        """, (
            tconst, nconst, actor_name, d.get("character_name"),
            d["film_title"], d.get("film_year"), d.get("death_description"),
            None,  # death_sex not available from artist pages
            d.get("qualifiers"),
            page_name,
        ))
        count += 1

    # Store death categories
    for cat in categories:
        conn.execute("""
            INSERT OR IGNORE INTO cinemorgue_death_categories
                (actor_name, nconst, category)
            VALUES (?, ?, ?)
        """, (actor_name, nconst, cat))

    # Mark as scraped
    conn.execute(
        "INSERT OR IGNORE INTO cinemorgue_scraped(page_name, page_type) VALUES (?, 'artist')",
        (page_name,)
    )
    conn.commit()
    log.info("Stored %d deaths + %d categories for %s (%s)",
             count, len(categories), nconst, page_name)
    return count


# ── Batch Enrichment ─────────────────────────────────────

def _run_with_lock_retry(fn, *args, attempts: int = 4, base_delay: float = 1.0):
    """Retry `fn(*args)` on 'database is locked', with exponential backoff.

    enrich_title_deaths/enrich_person_deaths do a real HTTP scrape + parse
    and then commit everything in one transaction. If the commit hits a
    lock (confirmed live during heavy concurrent write load — dozens of
    consecutive "database is locked" errors on real, already-scraped
    death data), the whole transaction is discarded and the scrape work
    is wasted; the old code just logged and moved to the next item, so
    that data was silently lost for the rest of this run (only picked up
    again on a future full invocation). A short retry recovers from
    exactly the transient-contention case without re-scraping.
    """
    for attempt in range(attempts):
        try:
            return fn(*args)
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or attempt == attempts - 1:
                raise
            time.sleep(base_delay * (2 ** attempt))
    return None  # unreachable


def enrich_all_titles(
    conn: sqlite3.Connection, limit: int | None = None
) -> dict[str, int]:
    """Enrich all enriched titles with Cinemorgue death data.

    Processes titles that have been TMDB-enriched but not yet Cinemorgue-scraped.
    """
    # Get enriched titles that haven't been attempted yet
    query = """
        SELECT te.tconst
        FROM title_enrichment te
        JOIN titles t ON t.tconst = te.tconst
        WHERE t.titleType IN ('movie', 'tvMovie')
          AND t.startYear IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM cinemorgue_scraped cs
              WHERE cs.page_name = t.primaryTitle || ' (' || t.startYear || ')'
          )
          AND NOT EXISTS (
              SELECT 1 FROM cinemorgue_deaths cd WHERE cd.tconst = te.tconst
          )
        ORDER BY te.tconst
    """
    if limit:
        query += f" LIMIT {limit}"

    rows = conn.execute(query).fetchall()
    log.info("Found %d enriched titles to check on Cinemorgue", len(rows))

    stats = {"checked": 0, "found": 0, "deaths": 0}
    for i, row in enumerate(rows, 1):
        tconst = row["tconst"]
        try:
            n = _run_with_lock_retry(enrich_title_deaths, conn, tconst)
            stats["checked"] += 1
            if n > 0:
                stats["found"] += 1
                stats["deaths"] += n
        except Exception as e:
            log.error("Error enriching %s: %s", tconst, e)

        if i % 25 == 0:
            log.info("Progress: %d/%d titles checked (%d found, %d deaths)",
                     i, len(rows), stats["found"], stats["deaths"])

    return stats


def enrich_all_persons(
    conn: sqlite3.Connection, limit: int | None = None
) -> dict[str, int]:
    """Enrich cast members of enriched titles with Cinemorgue death data.

    Processes persons who appear in enriched titles and haven't been scraped.
    """
    query = """
        SELECT DISTINCT p.nconst
        FROM principals p
        JOIN title_enrichment te ON te.tconst = p.tconst
        JOIN persons n ON n.nconst = p.nconst
        WHERE p.category IN ('actor', 'actress')
          AND NOT EXISTS (
              SELECT 1 FROM cinemorgue_scraped cs
              WHERE cs.page_name = n.primaryName
          )
          AND NOT EXISTS (
              SELECT 1 FROM cinemorgue_deaths cd WHERE cd.nconst = p.nconst
          )
        ORDER BY p.nconst
    """
    if limit:
        query += f" LIMIT {limit}"

    rows = conn.execute(query).fetchall()
    log.info("Found %d persons to check on Cinemorgue", len(rows))

    stats = {"checked": 0, "found": 0, "deaths": 0, "categories": 0}
    for i, row in enumerate(rows, 1):
        nconst = row["nconst"]
        try:
            n = _run_with_lock_retry(enrich_person_deaths, conn, nconst)
            stats["checked"] += 1
            if n > 0:
                stats["found"] += 1
                stats["deaths"] += n
        except Exception as e:
            log.error("Error enriching %s: %s", nconst, e)

        if i % 25 == 0:
            log.info("Progress: %d/%d persons checked (%d found, %d deaths)",
                     i, len(rows), stats["found"], stats["deaths"])

    return stats


# ── CLI ──────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Enrich with Cinemorgue data")
    parser.add_argument("--title", help="Enrich a single title by tconst")
    parser.add_argument("--person", help="Enrich a single person by nconst")
    parser.add_argument("--limit", "--batch", type=int, help="Limit batch processing (max items)")
    parser.add_argument("--titles-only", action="store_true",
                        help="Only process titles (skip persons)")
    parser.add_argument("--persons-only", action="store_true",
                        help="Only process persons (skip titles)")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)

    if args.title:
        n = enrich_title_deaths(conn, args.title)
        print(f"Stored {n} death entries for {args.title}")
    elif args.person:
        n = enrich_person_deaths(conn, args.person)
        print(f"Stored {n} death entries for {args.person}")
    else:
        if not args.persons_only:
            log.info("=== Enriching titles ===")
            title_stats = enrich_all_titles(conn, limit=args.limit)
            log.info("Title enrichment complete: %s", title_stats)

        if not args.titles_only:
            log.info("=== Enriching persons ===")
            person_stats = enrich_all_persons(conn, limit=args.limit)
            log.info("Person enrichment complete: %s", person_stats)

    # Summary
    total_deaths = conn.execute("SELECT COUNT(*) FROM cinemorgue_deaths").fetchone()[0]
    total_pages = conn.execute("SELECT COUNT(*) FROM cinemorgue_scraped").fetchone()[0]
    log.info("Total: %d death entries from %d scraped pages", total_deaths, total_pages)

    conn.close()


if __name__ == "__main__":
    from db_lifecycle import DatabaseBusyError, shared_database_access

    try:
        with shared_database_access(DB_PATH):
            main()
    except DatabaseBusyError as e:
        log.error(str(e))
        sys.exit(1)

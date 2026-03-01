#!/usr/bin/env python3
"""07_cinemorgue.py – Enrich titles and persons with character-death data
from the Cinemorgue Fandom wiki.

Usage:
    python 07_cinemorgue.py                 # enrich all enriched titles
    python 07_cinemorgue.py --title tt0120338   # enrich single title
    python 07_cinemorgue.py --person nm0000138  # enrich single person
    python 07_cinemorgue.py --limit 50          # enrich first N un-scraped titles
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
import urllib.parse
from typing import Any

import requests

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
    """Polite rate-limiting."""
    global _last_request
    elapsed = time.time() - _last_request
    if elapsed < _REQUEST_DELAY:
        time.sleep(_REQUEST_DELAY - elapsed)
    _last_request = time.time()


def _api_get(params: dict) -> dict | None:
    """Call the Cinemorgue MediaWiki API with throttling."""
    _throttle()
    params["format"] = "json"
    try:
        resp = requests.get(CINEMORGUE_API, params=params, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        log.warning("API request failed: %s", e)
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
    # Find the Film Deaths section
    section_match = re.search(
        r'==\s*Film Deaths\s*==\s*\n((?:\*.*\n?)+)',
        wikitext, re.IGNORECASE
    )
    if not section_match:
        # Try TV Deaths too
        for section_name in ("Film Deaths", "TV Deaths", "Video Game Deaths",
                             "Anime Deaths", "Music Video Deaths"):
            section_match = re.search(
                rf'==\s*{re.escape(section_name)}\s*==\s*\n((?:\*.*\n?)+)',
                wikitext, re.IGNORECASE
            )
            if section_match:
                break
    if not section_match:
        return deaths

    section_text = section_match.group(1)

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
    if not film_title:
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

    for section_name, sex in [("Male Deaths", "male"), ("Female Deaths", "female")]:
        # Find section
        section_match = re.search(
            rf'==\s*{re.escape(section_name)}\s*==\s*\n((?:\*.*\n?)+)',
            wikitext, re.IGNORECASE
        )
        if not section_match:
            continue

        for line in section_match.group(1).split("\n"):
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

    if not actor_name:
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

def _find_cinemorgue_film_page(conn: sqlite3.Connection, tconst: str) -> str | None:
    """Try to find a Cinemorgue page for a given title.

    Strategy:
    1. Construct likely page name from title + year
    2. Try the MediaWiki API
    3. Fall back to search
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
    if wikitext and ("==Male Deaths==" in wikitext or "==Female Deaths==" in wikitext):
        return page_name

    # Try original title if different
    orig = row["originalTitle"]
    if orig and orig != title:
        page_name2 = f"{orig} ({year})"
        wikitext2 = get_wikitext(page_name2)
        if wikitext2 and ("==Male Deaths==" in wikitext2 or "==Female Deaths==" in wikitext2):
            return page_name2

    # Fall back to search — reject TV series pages (contain 'series' in parens)
    results = search_pages(f"{title} {year}", limit=3)
    for r in results:
        # Cinemorgue names TV show pages like "Title (YYYY series)"
        if "series)" in r.lower():
            continue
        wt = get_wikitext(r)
        if wt and ("==Male Deaths==" in wt or "==Female Deaths==" in wt):
            return r

    return None


def _find_cinemorgue_artist_page(
    conn: sqlite3.Connection, nconst: str
) -> str | None:
    """Try to find a Cinemorgue page for a given person."""
    row = conn.execute(
        "SELECT primaryName FROM persons WHERE nconst = ?", (nconst,)
    ).fetchone()
    if not row or not row["primaryName"]:
        return None

    name = row["primaryName"]

    # Try exact page name
    wikitext = get_wikitext(name)
    if wikitext and "==Film Deaths==" in wikitext:
        return name

    # Try search
    results = search_pages(name, limit=3)
    for r in results:
        wt = get_wikitext(r)
        if wt and "==Film Deaths==" in wt:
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

def enrich_title_deaths(conn: sqlite3.Connection, tconst: str) -> int:
    """Scrape Cinemorgue for a given title and store character deaths.

    Returns the number of death entries stored.
    """
    page_name = _find_cinemorgue_film_page(conn, tconst)
    if not page_name:
        log.debug("No Cinemorgue page found for %s", tconst)
        return 0

    # Check if already scraped
    if conn.execute(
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
        try:
            conn.execute("""
                INSERT OR IGNORE INTO cinemorgue_deaths
                    (tconst, nconst, actor_name, character_name, film_title,
                     film_year, death_description, death_sex, qualifiers,
                     source_page, source_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'film')
            """, (
                tconst, nconst, d["actor_name"], d.get("character_name"),
                film_title, film_year, d.get("death_description"),
                d.get("death_sex"), d.get("qualifiers"),
                page_name,
            ))
            count += 1
        except sqlite3.IntegrityError:
            pass

    # Mark as scraped
    conn.execute(
        "INSERT OR IGNORE INTO cinemorgue_scraped(page_name, page_type) VALUES (?, 'film')",
        (page_name,)
    )
    conn.commit()
    log.info("Stored %d deaths for %s (%s)", count, tconst, page_name)
    return count


def enrich_person_deaths(conn: sqlite3.Connection, nconst: str) -> int:
    """Scrape Cinemorgue for a person's death filmography.

    Returns the number of death entries stored.
    """
    page_name = _find_cinemorgue_artist_page(conn, nconst)
    if not page_name:
        log.debug("No Cinemorgue page found for %s", nconst)
        return 0

    if conn.execute(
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
        try:
            conn.execute("""
                INSERT OR IGNORE INTO cinemorgue_deaths
                    (tconst, nconst, actor_name, character_name, film_title,
                     film_year, death_description, death_sex, qualifiers,
                     source_page, source_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'artist')
            """, (
                tconst, nconst, actor_name, d.get("character_name"),
                d["film_title"], d.get("film_year"), d.get("death_description"),
                None,  # death_sex not available from artist pages
                d.get("qualifiers"),
                page_name,
            ))
            count += 1
        except sqlite3.IntegrityError:
            pass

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
            n = enrich_title_deaths(conn, tconst)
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
            n = enrich_person_deaths(conn, nconst)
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
    main()

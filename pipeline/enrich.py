#!/usr/bin/env python3
"""
Enrich film_completion.db with data from TMDB and Does the Dog Die.

Creates enrichment tables if they don't exist, then fetches metadata
for given titles/persons.  Can be run as a CLI for batch enrichment or
imported as a library by the server for on-demand (lazy) enrichment.

Usage:
    python pipeline/enrich.py --titles tt0120338 tt0093773
    python pipeline/enrich.py --persons nm0000138
    python pipeline/enrich.py --all-watched          # enrich every watched title
"""

import argparse
import json
import logging
import random
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import (
    DB_PATH,
    DDD_API_KEY,
    ENRICHMENT_STALE_DAYS,
    GENRE_ALIAS,
    IMDB_GENRES,
    TMDB_API_KEY,
    TMDB_IMAGE_BASE,
    TMDB_READ_TOKEN,
)
from pipeline.genre_facets import normalize_genre, sync_title_genres_for_title

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Rate-limit helpers ──────────────────────────────────────

_BASE_DELAY = {
    "tmdb": 0.26,       # ~4 req/s (TMDB allows 40/10s)
    "ddd": 0.50,        # conservative
    "wikidata": 1.0,    # conservative
}
_last_request: dict[str, float] = dict.fromkeys(_BASE_DELAY, 0.0)
_backoff: dict[str, float] = dict.fromkeys(_BASE_DELAY, 0.0)   # extra delay after 429
_JITTER_FRACTION = 0.35    # +0-35% random jitter on top of the base delay,
                           # so request timing isn't a perfectly periodic signal


def _throttle(service: str) -> None:
    delay = max(_BASE_DELAY[service], _backoff[service]) * (1 + random.random() * _JITTER_FRACTION)
    elapsed = time.time() - _last_request[service]
    if elapsed < delay:
        time.sleep(delay - elapsed)
    _last_request[service] = time.time()


def _handle_rate_limit(response, *, service: str = "tmdb") -> bool:
    """If we got HTTP 429, back off and return True (caller should retry).

    Batch 5.1: a genuinely successful (2xx) response clears this
    service's elevated backoff immediately, rather than decaying it by
    a fixed 0.05s per call. The old decay meant a single 429 with a
    large Retry-After (e.g. 49s) stayed at a materially elevated
    backoff for roughly `backoff / 0.05` subsequent calls — live-
    observed keeping a Wikidata run pinned near its post-429 backoff
    for ~19 hours despite every request after the first succeeding.
    The provider's requested cooldown is still fully honored (Retry-
    After is slept exactly as before, and a second consecutive 429
    still grows/holds backoff) — only recovery changed.

    Batch 5.1.1: every caller (_tmdb_get/_ddd_get/_wikidata_get) calls
    this BEFORE its own `status_code != 200` check, so `response` here
    is not guaranteed to be a success — it can be any non-429 status,
    including a 4xx/5xx server error. Clearing backoff on those would
    misread "the provider is still failing, just not rate-limiting us
    this instant" as full recovery. Only an actual 2xx response proves
    recovery; any other non-429 status leaves backoff untouched (the
    caller's own status/retry handling deals with the error itself)."""
    if response.status_code == 429:
        try:
            retry_after = int(response.headers.get("Retry-After", 5))
        except (TypeError, ValueError):
            # Retry-After may legitimately be an HTTP-date per RFC 9110,
            # not delay-seconds; a malformed/unparseable value must not
            # crash enrichment — fall back to the existing default.
            retry_after = 5
        _backoff[service] = max(_backoff[service], retry_after + 1)
        log.warning("⚠  %s rate-limited (429). Backing off %ds…", service.upper(), _backoff[service])
        time.sleep(_backoff[service])
        return True
    if 200 <= response.status_code < 300:
        # Proven recovery -> clear elevated backoff entirely. _BASE_DELAY
        # still paces every request regardless.
        _backoff[service] = 0.0
    # Any other non-429 status (4xx/5xx) leaves backoff exactly as it was.
    return False


# ── TMDB helpers ────────────────────────────────────────────

TMDB_HEADERS = {
    "Authorization": f"Bearer {TMDB_READ_TOKEN}",
    "Accept": "application/json",
}


def _tmdb_get(url: str, label: str = "") -> dict | None:
    """GET a TMDB URL with throttle, retry on 429, and error handling."""
    for attempt in range(3):
        _throttle("tmdb")
        try:
            r = requests.get(url, headers=TMDB_HEADERS, timeout=15)
        except requests.RequestException as exc:
            log.warning("TMDB %s network error: %s", label, exc)
            time.sleep(2 ** attempt)
            continue
        if _handle_rate_limit(r):
            continue  # retry after backoff
        if r.status_code != 200:
            log.warning("TMDB %s → %s", label, r.status_code)
            return None
        return r.json()
    log.warning("TMDB %s failed after 3 attempts.", label)
    return None


def tmdb_find_by_imdb(imdb_id: str) -> dict | None:
    """Use TMDB /find to look up a title or person by their IMDb ID."""
    url = f"https://api.themoviedb.org/3/find/{imdb_id}?external_source=imdb_id"
    return _tmdb_get(url, f"/find/{imdb_id}")


def tmdb_movie_detail(tmdb_id: int) -> dict | None:
    """Full movie details with credits, keywords, images, videos, external IDs,
    recommendations, and release-date certifications."""
    url = (
        f"https://api.themoviedb.org/3/movie/{tmdb_id}"
        "?append_to_response=credits,keywords,images,videos,external_ids,recommendations,release_dates"
        "&include_image_language=en,null"
    )
    return _tmdb_get(url, f"/movie/{tmdb_id}")


def tmdb_movie_detail_semantic(tmdb_id: int) -> dict | None:
    """Semantic-only movie details for the R4-2C.3A.3B bulk
    coverage job: base detail fields (overview, tagline, genres,
    origin_country, original_language — none of these require
    `append_to_response`) plus `keywords` and `external_ids` (the
    latter only for `wikidata_id`). Deliberately excludes
    credits/images/videos/recommendations/release_dates —
    `tmdb_movie_detail` (above) is unchanged and remains the request
    the existing manual "Fetch metadata" title-detail action uses."""
    url = f"https://api.themoviedb.org/3/movie/{tmdb_id}?append_to_response=keywords,external_ids"
    return _tmdb_get(url, f"/movie/{tmdb_id} (semantic)")


def tmdb_person_detail(tmdb_id: int) -> dict | None:
    """Person biography, photo, place of birth, images, movie credits, and external IDs."""
    url = (
        f"https://api.themoviedb.org/3/person/{tmdb_id}"
        "?append_to_response=images,movie_credits,external_ids"
    )
    return _tmdb_get(url, f"/person/{tmdb_id}")


def tmdb_movie_external_ids(tmdb_id: int) -> dict | None:
    """Get external IDs (including IMDb) for a TMDB movie."""
    url = f"https://api.themoviedb.org/3/movie/{tmdb_id}/external_ids"
    return _tmdb_get(url, f"/movie/{tmdb_id}/external_ids")


def tmdb_tv_detail(tmdb_id: int) -> dict | None:
    """TV-show equivalent of tmdb_movie_detail -- a TMDB tv id is a
    DIFFERENT id space from a movie id (id 550 as a tv id names a
    different show entirely from id 550 as a movie), so this must
    never be called with a movie-sourced id or vice versa. Callers
    should route on TmdbIdentityResult.media_type."""
    url = (
        f"https://api.themoviedb.org/3/tv/{tmdb_id}"
        "?append_to_response=credits,keywords,images,videos,external_ids,recommendations,content_ratings"
        "&include_image_language=en,null"
    )
    return _tmdb_get(url, f"/tv/{tmdb_id}")


def tmdb_tv_external_ids(tmdb_id: int) -> dict | None:
    """Get external IDs (including IMDb) for a TMDB tv show."""
    url = f"https://api.themoviedb.org/3/tv/{tmdb_id}/external_ids"
    return _tmdb_get(url, f"/tv/{tmdb_id}/external_ids")


def tmdb_tv_detail_semantic(tmdb_id: int) -> dict | None:
    """TV equivalent of tmdb_movie_detail_semantic -- base detail
    fields (overview, tagline, genres, origin_country,
    original_language: identical field names/shapes on a TMDB /tv/
    response to /movie/) plus keywords and external_ids. TMDB's /tv/
    keywords endpoint nests under "results" rather than movie's
    "keywords" key -- callers must read detail["keywords"]["results"],
    not ["keywords"]["keywords"]."""
    url = f"https://api.themoviedb.org/3/tv/{tmdb_id}?append_to_response=keywords,external_ids"
    return _tmdb_get(url, f"/tv/{tmdb_id} (semantic)")


def tmdb_detail_for_media_type(tmdb_id: int, media_type: str) -> dict | None:
    """Routes to the correct detail endpoint for a resolved TMDB
    identity -- the single place every caller should go through
    instead of each deciding movie-vs-tv itself, so a routing mistake
    can't be made in more than one place. tv_episode isn't routed here
    (it needs the parent show id + season/episode number, not just the
    episode's own id) -- see TmdbIdentityResult.media_type's docstring."""
    if media_type == "movie":
        return tmdb_movie_detail(tmdb_id)
    if media_type == "tv":
        return tmdb_tv_detail(tmdb_id)
    raise ValueError(f"no detail route for media_type={media_type!r} (tv_episode needs parent-show context)")


# ── DDD helpers ─────────────────────────────────────────────

DDD_HEADERS = {"X-API-KEY": DDD_API_KEY, "Accept": "application/json"}


def _ddd_get(url: str, label: str = "") -> dict | None:
    """GET a DDD URL with throttle, retry on network errors/429, and error handling.

    Mirrors _tmdb_get — without this, a transient network blip on DDD would
    raise uncaught mid-enrich_title, discarding an otherwise-successful
    TMDB fetch for that title (rolled back, not corrupted, but wastefully
    lost and needing a full re-attempt later).
    """
    for attempt in range(3):
        _throttle("ddd")
        try:
            r = requests.get(url, headers=DDD_HEADERS, timeout=15)
        except requests.RequestException as exc:
            log.warning("DDD %s network error: %s", label, exc)
            time.sleep(2 ** attempt)
            continue
        if _handle_rate_limit(r, service="ddd"):
            continue  # retry after backoff
        if r.status_code != 200:
            log.warning("DDD %s → %s", label, r.status_code)
            return None
        return r.json()
    log.warning("DDD %s failed after 3 attempts.", label)
    return None


def ddd_search(name: str) -> dict | None:
    """Search Does the Dog Die by title name."""
    url = f"https://www.doesthedogdie.com/dddsearch?q={requests.utils.quote(name)}"
    return _ddd_get(url, label=f"search '{name}'")


def ddd_media(media_id: int) -> dict | None:
    """Full trigger data for a DDD media entry."""
    url = f"https://www.doesthedogdie.com/media/{media_id}"
    return _ddd_get(url, label=f"/media/{media_id}")


def ddd_find_by_imdb(imdb_id: str, title_name: str, release_year: int | None = None) -> dict | None:
    """Find the DDD media entry matching an IMDb tconst.

    Searches by name, then cross-references the imdbId field. Without an
    exact imdbId match, falls back to the first "Movie" result whose
    releaseYear matches ours — an unqualified "first Movie result" fallback
    risks attaching trigger-warning data to the wrong film for any
    title/remake collision (e.g. multiple films named "It").
    """
    search_data = ddd_search(title_name)
    if not search_data:
        return None
    items = search_data.get("items", [])
    # Try exact IMDb match first
    for item in items:
        if item.get("imdbId") == imdb_id:
            return ddd_media(item["id"])
    # Fallback: first movie result matching our release year (if known)
    for item in items:
        if item.get("itemType", {}).get("name") != "Movie":
            continue
        if release_year is None:
            return ddd_media(item["id"])
        ddd_year = item.get("releaseYear")
        try:
            if ddd_year is not None and int(ddd_year) == int(release_year):
                return ddd_media(item["id"])
        except (TypeError, ValueError):
            continue
    return None


# ── DDD structured lookup (Batch 2: bulk-safe path) ────────────────────
#
# ddd_find_by_imdb (above) returns None for BOTH a genuine search/fetch
# failure AND a genuine no-match — indistinguishable to its caller. That
# is fine for the existing manual "🔄 Fetch metadata" single-title UX
# (enrich_title(), left completely unchanged here), but unsafe for bulk
# use: enrich_title() unconditionally deletes existing title_triggers
# BEFORE calling ddd_find_by_imdb, so a transient DDD outage during any
# bulk re-attempt would silently erase previously-good trigger data.
# ddd_lookup_by_imdb below is a new, separate, structured-result function
# — ddd_find_by_imdb's signature/behavior is untouched, zero regression
# risk to its existing callers/tests.

DDD_LOOKUP_MATCHED = "matched"
DDD_LOOKUP_NO_MATCH = "no_match"
DDD_LOOKUP_SOURCE_FAILURE = "source_failure"


@dataclass(frozen=True)
class DDDLookupResult:
    status: str
    media_id: int | None
    data: dict | None


def ddd_lookup_by_imdb(
    imdb_id: str, title_name: str, release_year: int | None = None,
) -> DDDLookupResult:
    """Same matching strategy as `ddd_find_by_imdb`, but with a
    structured, unambiguous result: a search-request failure OR a
    subsequent media-fetch failure is SOURCE_FAILURE (never silently
    conflated with a genuine no-match); a completed search with no
    qualifying item is NO_MATCH; a confirmed item is MATCHED with its
    full topic data attached."""
    search_data = ddd_search(title_name)
    if search_data is None:
        return DDDLookupResult(DDD_LOOKUP_SOURCE_FAILURE, None, None)

    items = search_data.get("items", [])

    def _fetch(media_id: int) -> DDDLookupResult:
        media = ddd_media(media_id)
        if media is None:
            return DDDLookupResult(DDD_LOOKUP_SOURCE_FAILURE, media_id, None)
        return DDDLookupResult(DDD_LOOKUP_MATCHED, media_id, media)

    for item in items:
        if item.get("imdbId") == imdb_id:
            return _fetch(item["id"])
    for item in items:
        if item.get("itemType", {}).get("name") != "Movie":
            continue
        if release_year is None:
            return _fetch(item["id"])
        ddd_year = item.get("releaseYear")
        try:
            if ddd_year is not None and int(ddd_year) == int(release_year):
                return _fetch(item["id"])
        except (TypeError, ValueError):
            continue
    return DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None)


def ddd_topic_has_signal(yes_votes: int, no_votes: int, comment: str | None) -> bool:
    """True iff a DDD topic carries real title-specific signal — positive
    evidence, explicit negative evidence, a genuine tie, or a comment —
    rather than DDD's own "nobody has assessed this" default (0 yes, 0
    no, no comment). Shared, single source of truth for the sparse
    writer (`persist_title_ddd_result`, operates on raw API
    `yesSum`/`noSum`/`comment` fields) AND the title-detail reader
    (`server.py::_get_title_triggers`, operates on stored
    `yes_votes`/`no_votes`/`top_comment` columns via
    `DDD_SIGNAL_SQL_PREDICATE` below) — both apply the exact same rule
    regardless of whether a row was written densely (legacy, pre-Batch
    4.1A) or sparsely (this batch onward). `DDD_SIGNAL_SQL_PREDICATE`
    is proven to agree with this function for every (yes, no, comment)
    combination in
    tests/test_enrich_ddd.py::TestSharedSignalPredicateNoSemanticDrift."""
    return not (yes_votes == 0 and no_votes == 0 and not comment)


# SQL twin of `ddd_topic_has_signal` — used by server.py's title-detail
# reader so filtering can happen in SQL rather than fetching every row
# and filtering in Python. COALESCE is defensive: the schema's
# `DEFAULT 0` means yes_votes/no_votes are never actually NULL for any
# row either writer has ever produced, but a stored row is never
# trusted to be non-NULL just because the current writer guarantees it.
DDD_SIGNAL_SQL_PREDICATE = (
    "(COALESCE(yes_votes, 0) != 0 OR COALESCE(no_votes, 0) != 0 "
    "OR (top_comment IS NOT NULL AND top_comment != ''))"
)


def fetch_title_ddd(
    imdb_id: str, title_name: str, release_year: int | None = None,
) -> DDDLookupResult:
    """Network-only DDD fetch layer (Batch 4.1A fetch/persist split).
    Zero SQLite access — takes no connection, can be called from a
    worker with no DB handle at all. `ddd_lookup_by_imdb` already
    satisfied this contract by construction (HTTP only, typed result
    carrying every field `persist_title_ddd_result` needs); this is a
    named wrapper so call sites read as fetch-then-persist rather than
    reaching for the lower-level name directly."""
    return ddd_lookup_by_imdb(imdb_id, title_name, release_year)


def persist_title_ddd_result(
    conn: sqlite3.Connection, tconst: str, result: DDDLookupResult,
) -> int:
    """DB-only DDD persistence layer (Batch 4.1A fetch/persist split).
    Zero HTTP — `result` must already be a completed MATCHED/NO_MATCH
    fetch; SOURCE_FAILURE must never reach here (its "preserve existing
    rows, stay retryable" contract is enforced by callers never calling
    this function for it, not by a branch inside it).

    Sparse writer: a MATCHED topic row is stored only if it carries
    real information — yes_votes>0, no_votes>0, or a non-empty comment.
    votes==0-with-no-comment is DDD's own "nobody has voted on this"
    default and is safe to omit. An explicit no vote (yes=0, no>0) is
    real negative evidence and is NOT a zero-signal row — it is always
    stored (see scratchpad/full_catalog_enrichment/batch_4_1a/
    distribution_analysis.py: 230,219 of 562,573 production rows are
    exactly yes=0/no>0, proving a naive "yes_votes==0" prune rule would
    have destroyed genuine negative evidence).

    Atomic per title: replaces this tconst's title_triggers rows and
    records the new title_ddd_attempts state as one transaction; any
    failure rolls back and re-raises, so a title's attempt state is
    never partially advanced.

    Returns the number of title_triggers rows actually written (0 for
    NO_MATCH, or for a MATCHED title whose real response happened to
    carry no signal-bearing topics at all — distinguishable from
    NO_MATCH via the returned/recorded status, not via this count)."""
    if result.status not in (DDD_LOOKUP_MATCHED, DDD_LOOKUP_NO_MATCH):
        raise ValueError(
            f"persist_title_ddd_result requires a MATCHED or NO_MATCH result, "
            f"got {result.status!r} (SOURCE_FAILURE must never be persisted)"
        )

    from pipeline.ddd_attempts import (
        DDD_MATCHED as _DDD_CACHE_MATCHED,
        DDD_NO_MATCH as _DDD_CACHE_NO_MATCH,
        record_attempt as record_ddd_attempt,
        table_exists as ddd_attempts_table_exists,
    )

    ddd_cache_installed = ddd_attempts_table_exists(conn)
    stored = 0
    try:
        conn.execute("DELETE FROM title_triggers WHERE tconst = ?", (tconst,))
        if result.status == DDD_LOOKUP_MATCHED:
            stats = result.data.get("topicItemStats", [])
            for item in stats:
                yes = item.get("yesSum", 0)
                no = item.get("noSum", 0)
                comment = item.get("comment", "")
                if not ddd_topic_has_signal(yes, no, comment):
                    continue  # zero-signal default -- safe to omit under sparse storage
                topic_id = item.get("TopicId")
                if yes > no:
                    outcome = "yes"
                elif no > yes:
                    outcome = "no"
                else:
                    outcome = "unknown"
                conn.execute(
                    """INSERT OR REPLACE INTO title_triggers
                       (tconst, topic_id, category, topic_name, slug,
                        yes_votes, no_votes, result, top_comment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tconst, topic_id,
                        (item.get("TopicCategory") or {}).get("name", ""),
                        item.get("doesName", ""),
                        item.get("slug", ""),
                        yes, no, outcome,
                        comment if comment else None,
                    ),
                )
                stored += 1
            if ddd_cache_installed:
                record_ddd_attempt(conn, tconst, _DDD_CACHE_MATCHED)
            log.info(
                "  DDD: %d signal-bearing trigger topics stored for %s (of %d total).",
                stored, tconst, len(stats),
            )
        else:  # DDD_LOOKUP_NO_MATCH — a genuine successful empty result
            if ddd_cache_installed:
                record_ddd_attempt(conn, tconst, _DDD_CACHE_NO_MATCH)
            log.info("  DDD: no match for %s.", tconst)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stored


def fetch_title_ddd_batch(
    titles: list[tuple[str, str, int | None]], *, max_workers: int = 1,
) -> dict[str, DDDLookupResult]:
    """Bounded, network-only batch-fetch helper (Batch 4.1A concurrency
    FOUNDATION only — not itself a concurrency authorization and not
    called from any production path in this batch). `titles` is a list
    of (tconst, title_name, release_year) tuples; runs `fetch_title_ddd`
    for each across a small thread pool and returns results keyed by
    tconst. Network I/O only — no SQLite connection is created or
    shared across workers, so persistence stays entirely the caller's
    responsibility and stays serial (call `persist_title_ddd_result`
    once per title, in whatever deterministic order the caller chooses,
    e.g. iterating `titles` in its original order and looking up each
    tconst's result from the returned dict).

    max_workers is hard-capped at 2: DDD is a single third-party server
    that Batch 4 measured running ~57x slower than its earlier canary
    under real degraded conditions, and a wider pool here would be
    exactly the "unbounded worker pool" this batch is required not to
    build. Whether even 2 is safe in practice is a question for the
    next canary (Batch 4.1B) to answer from live evidence — this batch
    does not contact DDD at all."""
    if max_workers < 1 or max_workers > 2:
        raise ValueError(f"max_workers must be 1 or 2, got {max_workers}")
    from concurrent.futures import ThreadPoolExecutor

    results: dict[str, DDDLookupResult] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_tconst = {
            executor.submit(fetch_title_ddd, tconst, title_name, release_year): tconst
            for tconst, title_name, release_year in titles
        }
        for future, tconst in future_to_tconst.items():
            results[tconst] = future.result()
    return results


# ── Wikidata helpers ────────────────────────────────────────

_WD_API = "https://www.wikidata.org/w/api.php"
_WD_HEADERS = {"User-Agent": "FilmCompletionBot/1.0"}

# Known reviewer QIDs for score normalization
_REVIEWER_QIDS = {
    "Q105584": "Rotten Tomatoes",
    "Q37312": "IMDb",
    "Q150248": "Metacritic",
    "Q2638147": "AllMovie",
}


def _wikidata_get(params: dict, label: str = "") -> dict | None:
    """GET the Wikidata API with throttle, retry on network errors/429.

    Mirrors _tmdb_get/_ddd_get. Previously wikidata_get_entity had no
    retry at all — a single 429 (which showed up within the first ~7
    requests when Wikidata enrichment was first run against a real batch
    of titles) permanently gave up on that title for the run, silently
    leaving award/genre/review-score data missing with no error surfaced
    beyond a log line.
    """
    for attempt in range(3):
        _throttle("wikidata")
        try:
            r = requests.get(_WD_API, params=params, headers=_WD_HEADERS, timeout=15)
        except requests.RequestException as exc:
            log.warning("Wikidata %s network error: %s", label, exc)
            time.sleep(2 ** attempt)
            continue
        if _handle_rate_limit(r, service="wikidata"):
            continue  # retry after backoff
        if r.status_code != 200:
            log.warning("Wikidata %s → %s", label, r.status_code)
            return None
        return r.json()
    log.warning("Wikidata %s failed after 3 attempts.", label)
    return None


def wikidata_get_entity(qid: str) -> dict | None:
    """Fetch a single Wikidata entity by QID."""
    data = _wikidata_get({"action": "wbgetentities", "ids": qid, "format": "json"}, qid)
    if data is None:
        return None
    return data.get("entities", {}).get(qid)


def wikidata_get_entities_batch(qids: list[str]) -> tuple[dict[str, dict | None], set[str]]:
    """Batch-fetch full entities (all claims, not just labels) for up to
    50 QIDs per underlying request — the same `action=wbgetentities`
    multi-`ids` batching `wikidata_get_labels` already uses below, just
    without the `props=labels` restriction, so each returned entity has
    the identical shape `wikidata_get_entity` returns for one QID
    (`data["entities"][qid]`). Batch 8.1: proven byte-for-byte
    equivalent to N one-QID-per-request calls across every claim this
    module parses (P136/P166/P1411/P444 including P447/P459
    qualifiers) on 40 real production QIDs, 0 mismatches — see
    `scratchpad/full_catalog_enrichment/batch_8_1/wikidata_equivalence.json`.

    Batch 8.1A: returns `(entities, failed_qids)`, NOT a single dict —
    a whole underlying HTTP request failing (`_wikidata_get` returns
    None after exhausting retries) must never be silently indistinguishable
    from a QID Wikidata's own response genuinely omits. `failed_qids` is
    every QID whose batch request failed; those QIDs are NOT present in
    `entities` at all — a caller must check `qid in failed_qids` (or
    equivalently `qid not in entities`) and treat that as SOURCE_FAILURE,
    retryable, never a durable success/empty/not-applicable state, exactly
    like `wikidata_get_entity` returning None for a single QID. A QID
    present in `entities` with value None means the request succeeded but
    Wikidata's own response omitted that QID (not currently expected in
    practice — `wbgetentities` normally echoes every requested id, marking
    a genuinely nonexistent one with its own `missing` stub rather than
    omitting it — but the contract supports it for completeness)."""
    entities: dict[str, dict | None] = {}
    failed_qids: set[str] = set()
    for i in range(0, len(qids), 50):
        batch = qids[i : i + 50]
        data = _wikidata_get({
            "action": "wbgetentities", "ids": "|".join(batch), "format": "json",
        }, f"batch entities ({len(batch)} qids)")
        if data is None:
            failed_qids.update(batch)
            continue
        returned = data.get("entities", {})
        for qid in batch:
            entities[qid] = returned.get(qid)
    return entities, failed_qids


def wikidata_get_labels(qids: list[str]) -> dict[str, str]:
    """Batch-fetch English labels for a list of QIDs.

    Returns {qid: label} mapping. Fetches up to 50 at a time
    (Wikidata API limit).
    """
    labels = {}
    for i in range(0, len(qids), 50):
        batch = qids[i : i + 50]
        data = _wikidata_get({
            "action": "wbgetentities",
            "ids": "|".join(batch),
            "props": "labels",
            "languages": "en",
            "format": "json",
        }, f"batch labels ({len(batch)} qids)")
        if data is None:
            continue
        for qid_key, ent in data.get("entities", {}).items():
            lbl = ent.get("labels", {}).get("en", {}).get("value")
            if lbl:
                labels[qid_key] = lbl
    return labels


def _wd_get_claim_qids(entity: dict, prop: str) -> list[str]:
    """Extract QID values from a Wikidata property's claims."""
    qids = []
    for claim in entity.get("claims", {}).get(prop, []):
        snak = claim.get("mainsnak", {})
        if snak.get("datatype") == "wikibase-item":
            val = snak.get("datavalue", {}).get("value", {})
            qid = val.get("id")
            if qid:
                qids.append(qid)
    return qids


def _wd_parse_qualifier(claim: dict, prop: str) -> str | None:
    """Extract a single qualifier value (QID or string) from a claim."""
    for q in claim.get("qualifiers", {}).get(prop, []):
        dv = q.get("datavalue", {})
        if dv.get("type") == "wikibase-entityid":
            return dv["value"].get("id")
        if dv.get("type") == "string":
            return dv.get("value")
        if dv.get("type") == "time":
            # Extract year from +YYYY-MM-DDT00:00:00Z
            time_val = dv.get("value", {}).get("time", "")
            if time_val:
                try:
                    return time_val[1:5]  # "+2024-01-01..." → "2024"
                except (IndexError, ValueError):
                    pass
    return None


def _normalize_score(raw: str) -> float | None:
    """Normalize review score strings to a 0-100 scale.

    Examples:
        "80%" → 80.0
        "7.1/10" → 71.0
        "47/100" → 47.0
        "3.5/5" → 70.0
    """
    if not raw:
        return None
    raw = raw.strip()
    # Percentage: "80%"
    if raw.endswith("%"):
        try:
            return float(raw[:-1])
        except ValueError:
            return None
    # Fraction: "7.1/10", "47/100", "3.5/5"
    if "/" in raw:
        parts = raw.split("/", 1)
        try:
            num = float(parts[0])
            denom = float(parts[1])
            if denom > 0:
                return round(num / denom * 100, 1)
        except ValueError:
            return None
    # Plain number — assume out of 10
    try:
        val = float(raw)
        if val <= 10:
            return val * 10
        return val
    except ValueError:
        return None


# ── Schema ──────────────────────────────────────────────────

ENRICHMENT_SCHEMA = """
-- One-to-one: enrichment data per title
CREATE TABLE IF NOT EXISTS title_enrichment (
    tconst          TEXT PRIMARY KEY,
    tmdb_id         INTEGER,
    overview        TEXT,
    tagline         TEXT,
    poster_path     TEXT,
    backdrop_path   TEXT,
    collection_id   INTEGER,
    collection_name TEXT,
    budget          INTEGER,
    revenue         INTEGER,
    spoken_languages TEXT,      -- JSON array of {iso, name}
    tmdb_genres     TEXT,       -- JSON array of genre names (TMDB)
    origin_country  TEXT,       -- JSON array of ISO country codes
    original_language TEXT,     -- ISO 639-1 code
    tmdb_vote_average REAL,    -- TMDB community rating (0-10)
    tmdb_vote_count INTEGER,   -- TMDB number of votes
    tmdb_popularity REAL,      -- TMDB popularity score
    wikidata_id     TEXT,       -- Wikidata QID (e.g. Q200804)
    composite_rating REAL,     -- Weighted IMDb+TMDB rating (0-10)
    enriched_at     TEXT
);

-- TMDB keywords (many-to-many, normalized)
CREATE TABLE IF NOT EXISTS title_keywords (
    tconst      TEXT NOT NULL,
    keyword_id  INTEGER NOT NULL,
    keyword     TEXT NOT NULL,
    PRIMARY KEY (tconst, keyword_id)
);
CREATE INDEX IF NOT EXISTS idx_title_keywords_keyword_id ON title_keywords(keyword_id);

-- TMDB images: backdrops, posters, logos
CREATE TABLE IF NOT EXISTS title_images (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst      TEXT NOT NULL,
    type        TEXT NOT NULL,       -- 'backdrop' | 'poster' | 'logo'
    file_path   TEXT NOT NULL,
    width       INTEGER,
    height      INTEGER,
    vote_average REAL,
    vote_count  INTEGER,
    iso_639_1   TEXT
);
CREATE INDEX IF NOT EXISTS idx_title_images_tconst ON title_images(tconst);

-- TMDB videos (trailers, teasers, clips). Fetched via the same
-- append_to_response call as everything else above but previously
-- discarded entirely — this is free data, no extra API cost.
CREATE TABLE IF NOT EXISTS title_videos (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst      TEXT NOT NULL,
    video_key   TEXT NOT NULL,       -- e.g. YouTube video id
    site        TEXT,                -- 'YouTube', 'Vimeo'
    video_type  TEXT,                -- 'Trailer', 'Teaser', 'Clip', ...
    name        TEXT,
    official    INTEGER,             -- 0/1
    size        INTEGER              -- resolution, e.g. 1080
);
CREATE INDEX IF NOT EXISTS idx_title_videos_tconst ON title_videos(tconst);

-- TMDB release-date certifications (MPAA/BBFC/etc content ratings per
-- country). Not present anywhere in the IMDb dataset we treat as
-- canonical, so this is genuinely new data, not a duplicate of anything.
CREATE TABLE IF NOT EXISTS title_certifications (
    tconst        TEXT NOT NULL,
    country       TEXT NOT NULL,      -- ISO 3166-1, e.g. 'US'
    certification TEXT NOT NULL,      -- e.g. 'PG-13', '15'
    PRIMARY KEY (tconst, country, certification)
);
CREATE INDEX IF NOT EXISTS idx_title_certs_tconst ON title_certifications(tconst);

-- DDD content triggers (many-to-many)
CREATE TABLE IF NOT EXISTS title_triggers (
    tconst      TEXT NOT NULL,
    topic_id    INTEGER NOT NULL,
    category    TEXT,
    topic_name  TEXT,
    slug        TEXT,
    yes_votes   INTEGER DEFAULT 0,
    no_votes    INTEGER DEFAULT 0,
    result      TEXT,               -- 'yes' | 'no' | 'unknown'
    top_comment TEXT,
    PRIMARY KEY (tconst, topic_id)
);
CREATE INDEX IF NOT EXISTS idx_title_triggers_tconst ON title_triggers(tconst);
CREATE INDEX IF NOT EXISTS idx_title_triggers_slug ON title_triggers(slug);

-- One-to-one: enrichment data per person
CREATE TABLE IF NOT EXISTS person_enrichment (
    nconst          TEXT PRIMARY KEY,
    tmdb_id         INTEGER,
    profile_path    TEXT,
    biography       TEXT,
    birthday        TEXT,
    deathday        TEXT,
    gender          INTEGER,          -- 0=not set, 1=female, 2=male, 3=non-binary
    also_known_as   TEXT,             -- JSON array of alternate names
    place_of_birth  TEXT,
    homepage        TEXT,
    wikidata_id     TEXT,             -- Wikidata QID (e.g. Q2263), from external_ids
    known_for_department TEXT,        -- e.g. "Acting", "Directing"
    popularity      REAL,             -- TMDB popularity score
    wd_gender       TEXT,             -- P21 label, e.g. "female" (richer than TMDB's 0-3 int)
    native_name     TEXT,             -- P1559
    native_name_lang TEXT,
    birth_name      TEXT,             -- P1477
    nickname        TEXT,             -- P1449
    pseudonym       TEXT,             -- P742
    name_in_kana    TEXT,             -- P1814
    wd_image_filename TEXT,           -- P18, Wikimedia Commons filename
    signature_filename TEXT,          -- P109, Wikimedia Commons filename
    plaque_image_filename TEXT,       -- P1801
    grave_image_filename TEXT,        -- P1442
    handedness      TEXT,             -- P552 label
    enriched_at     TEXT
);

-- Country of citizenship (P27) — many-to-many, dual citizenship is common
CREATE TABLE IF NOT EXISTS person_citizenship (
    nconst        TEXT NOT NULL,
    country_qid   TEXT NOT NULL,
    country_label TEXT,
    PRIMARY KEY (nconst, country_qid)
);

-- Death details (P570/P1196/P509) — supplements Cinemorgue's death_description
-- with structured, typed data rather than free text.
CREATE TABLE IF NOT EXISTS person_death_details (
    nconst              TEXT PRIMARY KEY,
    death_date          TEXT,          -- P570, ISO date
    manner_of_death_qid TEXT,          -- P1196, e.g. Q3739104 (natural causes)
    manner_of_death_label TEXT,
    cause_of_death_qid  TEXT,          -- P509, e.g. Q12192 (pneumonia)
    cause_of_death_label TEXT
);

-- Family/personal relations (P22 father, P25 mother, P3373 sibling,
-- P451 unmarried partner, P26 spouse, P40 child, P3342 significant person).
-- related_nconst is best-effort: resolved via name matching against our own
-- persons table (many relatives never have their own IMDb entry).
CREATE TABLE IF NOT EXISTS person_relations (
    nconst        TEXT NOT NULL,
    relation_type TEXT NOT NULL,      -- 'father'|'mother'|'sibling'|'unmarried_partner'|'spouse'|'child'|'significant_person'
    related_qid   TEXT NOT NULL,
    related_label TEXT,
    related_nconst TEXT,
    PRIMARY KEY (nconst, relation_type, related_qid)
);
CREATE INDEX IF NOT EXISTS idx_person_relations_nconst ON person_relations(nconst);

-- Occupations (P106) — many-to-many, e.g. "film actor", "singer", "director"
CREATE TABLE IF NOT EXISTS person_occupations (
    nconst           TEXT NOT NULL,
    occupation_qid   TEXT NOT NULL,
    occupation_label TEXT,
    PRIMARY KEY (nconst, occupation_qid)
);

-- Awards received / nominated for the PERSON (as opposed to title_awards,
-- which is per-film). Same P166/P1411 pattern, same shape.
CREATE TABLE IF NOT EXISTS person_awards (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    nconst         TEXT NOT NULL,
    award_qid      TEXT NOT NULL,
    award_label    TEXT,
    result         TEXT NOT NULL,     -- 'won' or 'nominated'
    ceremony_qid   TEXT,
    ceremony_label TEXT,
    year           TEXT,
    UNIQUE(nconst, award_qid, result, year)
);
CREATE INDEX IF NOT EXISTS idx_person_awards_nconst ON person_awards(nconst);

-- Niche multi-valued QID facts (P800 notable work, P1050 medical condition,
-- P1303 instrument) merged into one table with a type discriminator, same
-- pattern as title_wikidata_themes.
CREATE TABLE IF NOT EXISTS person_wikidata_facts (
    nconst      TEXT NOT NULL,
    fact_type   TEXT NOT NULL,        -- 'notable_work'|'medical_condition'|'instrument'
    value_qid   TEXT NOT NULL,
    value_label TEXT,
    PRIMARY KEY (nconst, fact_type, value_qid)
);
CREATE INDEX IF NOT EXISTS idx_person_wd_facts_nconst ON person_wikidata_facts(nconst);

-- TMDB profile images for a person
CREATE TABLE IF NOT EXISTS person_images (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    nconst      TEXT NOT NULL,
    file_path   TEXT NOT NULL,
    width       INTEGER,
    height      INTEGER,
    vote_average REAL,
    vote_count  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_person_images_nconst ON person_images(nconst);

-- TMDB recommendations (pre-computed similar movies)
CREATE TABLE IF NOT EXISTS title_recommendations (
    tconst              TEXT NOT NULL,
    recommended_tconst  TEXT,           -- IMDb ID if resolvable, else NULL
    recommended_tmdb_id INTEGER NOT NULL,
    title               TEXT,
    vote_average        REAL,
    vote_count          INTEGER,
    poster_path         TEXT,
    PRIMARY KEY (tconst, recommended_tmdb_id)
);
CREATE INDEX IF NOT EXISTS idx_title_recs_tconst ON title_recommendations(tconst);
CREATE INDEX IF NOT EXISTS idx_title_recs_recommended ON title_recommendations(recommended_tconst);

-- Wikidata genres (many-to-many, granular sub-genres)
CREATE TABLE IF NOT EXISTS title_wikidata_genres (
    tconst      TEXT NOT NULL,
    genre_qid   TEXT NOT NULL,          -- e.g. Q188473
    genre_label TEXT,                   -- e.g. "action film"
    PRIMARY KEY (tconst, genre_qid)
);
CREATE INDEX IF NOT EXISTS idx_wd_genres_tconst ON title_wikidata_genres(tconst);
CREATE INDEX IF NOT EXISTS idx_wd_genres_qid ON title_wikidata_genres(genre_qid);

-- Awards received and nominations (from Wikidata P166 + P1411)
CREATE TABLE IF NOT EXISTS title_awards (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst      TEXT NOT NULL,
    award_qid   TEXT NOT NULL,          -- e.g. Q393686
    award_label TEXT,                   -- e.g. "Academy Award for Best Visual Effects"
    result      TEXT NOT NULL,          -- 'won' or 'nominated'
    ceremony_qid TEXT,                  -- e.g. Q257443 (60th Academy Awards)
    ceremony_label TEXT,
    year        TEXT,                   -- from P585 qualifier
    UNIQUE(tconst, award_qid, result)
);
CREATE INDEX IF NOT EXISTS idx_title_awards_tconst ON title_awards(tconst);

-- External review scores (from Wikidata P444)
CREATE TABLE IF NOT EXISTS title_review_scores (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst      TEXT NOT NULL,
    source_qid  TEXT NOT NULL,          -- e.g. Q105584 (Rotten Tomatoes)
    source_name TEXT,                   -- resolved label
    score       TEXT NOT NULL,          -- raw string e.g. "80%" or "7.1/10"
    score_normalized REAL,             -- normalized to 0-100 scale
    review_count INTEGER,              -- number of reviews if available
    determination_qid TEXT,             -- e.g. Tomatometer vs average rating
    retrieved_at TEXT,                  -- P585 qualifier date
    UNIQUE(tconst, source_qid, determination_qid)
);
CREATE INDEX IF NOT EXISTS idx_title_scores_tconst ON title_review_scores(tconst);

-- Representation/assessment tests (from Wikidata P5021), e.g. Bechdel test,
-- Vito Russo test, Mako Mori test. mainsnak = which test; qualifiers give
-- the pass/fail result (P9259) and an optional methodology note (P1013).
CREATE TABLE IF NOT EXISTS title_wikidata_assessments (
    tconst          TEXT NOT NULL,
    test_qid        TEXT NOT NULL,       -- e.g. Q4165246 (Bechdel test)
    test_label      TEXT,                -- e.g. "Bechdel test"
    result_qid      TEXT,                -- e.g. Q105773168 (passes) / fails
    result_label    TEXT,                -- e.g. "passes" / "fails"
    criterion_qid   TEXT,                -- P1013 qualifier, optional
    criterion_label TEXT,
    PRIMARY KEY (tconst, test_qid)
);
CREATE INDEX IF NOT EXISTS idx_wd_assessments_tconst ON title_wikidata_assessments(tconst);

-- Thematic tags (from Wikidata P921 main subject + P180 depicts). Both
-- properties are flat QID lists describing what a film is about/shows;
-- merged into one table with a source column since they overlap heavily.
CREATE TABLE IF NOT EXISTS title_wikidata_themes (
    tconst      TEXT NOT NULL,
    theme_qid   TEXT NOT NULL,
    theme_label TEXT,
    source      TEXT NOT NULL,          -- 'main_subject' (P921) or 'depicts' (P180)
    PRIMARY KEY (tconst, theme_qid, source)
);
CREATE INDEX IF NOT EXISTS idx_wd_themes_tconst ON title_wikidata_themes(tconst);

-- Unified genre mapping across IMDb, TMDB, and Wikidata. One source label
-- can map to more than one canonical genre (e.g. Wikidata's "biographical
-- drama film" -> Biography AND Drama), so canonical_name is part of the
-- key rather than a single-valued column. Keyed on source_id (not
-- source_label) because source_label is frequently just set equal to the
-- canonical name itself and is NOT reliably distinct per source entry —
-- many different Wikidata QIDs share the literal label "Horror", so a
-- source_label-based key would silently collapse them into one row and
-- drop the rest. source_id (QID / TMDB numeric id / the IMDb genre string
-- itself) is what's actually unique per source.
CREATE TABLE IF NOT EXISTS genre_mapping (
    canonical_name TEXT NOT NULL,       -- e.g. "Action"
    source         TEXT NOT NULL,       -- 'imdb' | 'tmdb' | 'wikidata'
    source_id      TEXT NOT NULL,       -- TMDB genre id, Wikidata QID, or the IMDb genre string
    source_label   TEXT NOT NULL,       -- human-readable label from source
    PRIMARY KEY (source, source_id, canonical_name)
);

-- Pre-computed ML feature vectors for recommendation engine
CREATE TABLE IF NOT EXISTS title_features (
    tconst          TEXT PRIMARY KEY,
    genre_vector    BLOB,               -- numpy float32 array
    keyword_vector  BLOB,               -- TF-IDF sparse → dense float32 array
    text_embedding  BLOB,               -- sentence-transformer 384-dim float32 array
    metadata_vector BLOB,               -- decade/runtime/language/country buckets float32
    person_set      TEXT,               -- JSON array of top-5 nconsts
    built_at        TEXT
);

-- Cinemorgue character deaths
CREATE TABLE IF NOT EXISTS cinemorgue_deaths (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst          TEXT,
    nconst          TEXT,
    actor_name      TEXT NOT NULL,
    character_name  TEXT,
    film_title      TEXT,
    film_year       INTEGER,
    death_description TEXT,
    death_sex       TEXT,               -- 'male' | 'female'
    qualifiers      TEXT,
    source_page     TEXT,
    source_type     TEXT,               -- 'film' or 'artist'
    scraped_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(actor_name, film_title, film_year, character_name)
);
CREATE INDEX IF NOT EXISTS idx_cm_deaths_tconst ON cinemorgue_deaths(tconst);
CREATE INDEX IF NOT EXISTS idx_cm_deaths_nconst ON cinemorgue_deaths(nconst);
CREATE INDEX IF NOT EXISTS idx_cm_deaths_film   ON cinemorgue_deaths(film_title, film_year);

CREATE TABLE IF NOT EXISTS cinemorgue_death_categories (
    actor_name  TEXT NOT NULL,
    nconst      TEXT,
    category    TEXT NOT NULL,
    PRIMARY KEY (actor_name, category)
);
CREATE INDEX IF NOT EXISTS idx_cm_cat_nconst ON cinemorgue_death_categories(nconst);

CREATE TABLE IF NOT EXISTS cinemorgue_scraped (
    page_name   TEXT PRIMARY KEY,
    page_type   TEXT NOT NULL,
    scraped_at  TEXT DEFAULT (datetime('now'))
);
"""


def _migrate_add_columns(conn: sqlite3.Connection, table: str, columns: list[tuple[str, str]]) -> None:
    """Add columns to `table` if missing. CREATE TABLE IF NOT EXISTS is a
    no-op on a table that already exists in a deployed database, so any
    column added to ENRICHMENT_SCHEMA after that table first shipped needs
    an explicit ALTER TABLE here too — confirmed live: person_enrichment
    already existed, so its new Wikidata columns silently never appeared
    until this migration path was added."""
    existing_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, col_type in columns:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
            log.info("Migrated: added column %s.%s", table, col_name)


def ensure_schema(conn: sqlite3.Connection):
    """Create enrichment tables if they don't exist, and migrate existing schema."""
    conn.executescript(ENRICHMENT_SCHEMA)

    _migrate_add_columns(conn, "title_enrichment", [
        ("origin_country", "TEXT"),
        ("original_language", "TEXT"),
        ("tmdb_vote_average", "REAL"),
        ("tmdb_vote_count", "INTEGER"),
        ("tmdb_popularity", "REAL"),
        ("wikidata_id", "TEXT"),
        ("composite_rating", "REAL"),
    ])

    _migrate_add_columns(conn, "person_enrichment", [
        ("filmography_completed", "INTEGER DEFAULT 0"),
        ("wikidata_id", "TEXT"),
        ("known_for_department", "TEXT"),
        ("popularity", "REAL"),
        ("wd_gender", "TEXT"),
        ("native_name", "TEXT"),
        ("native_name_lang", "TEXT"),
        ("birth_name", "TEXT"),
        ("nickname", "TEXT"),
        ("pseudonym", "TEXT"),
        ("name_in_kana", "TEXT"),
        ("wd_image_filename", "TEXT"),
        ("signature_filename", "TEXT"),
        ("plaque_image_filename", "TEXT"),
        ("grave_image_filename", "TEXT"),
        ("handedness", "TEXT"),
    ])

    _migrate_add_columns(conn, "title_recommendations", [
        ("poster_path", "TEXT"),
    ])

    conn.commit()
    log.info("Enrichment schema ready.")


# ── Enrichment logic ────────────────────────────────────────

def _merge_languages(tmdb_languages: list[dict]) -> str:
    """Format TMDB's spoken_languages into a JSON array.

    This used to also merge in title_akas.language codes, but that column
    records what language an *alternate title variant* is registered
    under (e.g. a Hindi-market title listing for an English-dialogue
    film) — not what language is actually spoken in the film. Confirmed
    on real data: this made The Godfather (English/Italian/Latin dialogue)
    show ~29 "spoken languages" including Hindi, Croatian, Uzbek, and
    Kazakh, sourced entirely from its international title-variant AKAs.
    TMDB's spoken_languages field is already correctly curated for this.
    """
    seen = set()
    result = []
    for lang in tmdb_languages:
        iso = lang.get("iso_639_1", "")
        name = lang.get("english_name", lang.get("name", iso))
        if iso and iso.lower() not in seen:
            seen.add(iso.lower())
            result.append({"iso": iso, "name": name})
    return json.dumps(result, ensure_ascii=False)


def _is_stale(enriched_at: str | None) -> bool:
    """True if enriched_at is missing/unparseable or older than the TTL.

    Without this, "enrich once, never touch again" means TMDB rating,
    popularity, and vote-count data stay frozen at whatever they were on
    the first enrichment, forever — even on a routine incremental re-run.
    """
    if not enriched_at:
        return True
    try:
        dt = datetime.fromisoformat(enriched_at)
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt) > timedelta(days=ENRICHMENT_STALE_DAYS)


def enrich_title(conn: sqlite3.Connection, tconst: str, *, force: bool = False) -> dict | None:
    """Enrich a single title. Returns the enrichment dict, or None on
    failure (title not found, or TMDB unavailable — see below).

    `enriched_at` contract (Batch 3B-F1/F1.1 fix): `enriched_at IS NOT
    NULL` means a real, successful TMDB *full-detail* response was
    stored — never merely "an enrichment attempt was made". The
    historical version of this function violated that: any non-good
    outcome (a /find or detail-fetch source failure, or a genuine
    no-match found on a refresh of previously-good data) still stamped
    `enriched_at = now` on whatever placeholder/preserved row it wrote,
    which is exactly the shape `pipeline.data_hygiene.find_tmdb_contradictions`
    now correctly flags as DIRTY (`enriched_at` set, `tmdb_id` NULL) —
    18 production rows from before this fix carry that state; see
    `scratchpad/full_catalog_enrichment/batch_3b/stop_evidence_tmdb_contradiction.json`
    for the incident that caught it. This function's write behavior is
    corrected below; the 18 legacy rows themselves are a separate,
    explicitly-authorized repair batch, not touched here.

    Four distinguishable existing-row states (F1.1 closure — the first
    F1 pass fixed the writer but left the *reader* still treating a
    durable no-match as stale, which would have re-queried TMDB /find on
    every ordinary call, defeating the whole point of a "durable" cache):
      A. FULL SUCCESS       — tmdb_id NOT NULL, enriched_at NOT NULL.
         Normal `_is_stale(enriched_at)` freshness applies.
      B. SEMANTIC/IDENTITY MATCH — tmdb_id NOT NULL, enriched_at NULL.
         Not fully enriched yet; stays eligible for full-detail refetch
         every ordinary call (this is what `_is_stale(None) == True`
         correctly captures).
      C. DURABLE TMDB NO-MATCH — tmdb_id NULL, enriched_at NULL. A
         successfully-resolved "TMDB has no match" identity state — an
         ordinary `force=False` call must make ZERO `/find` calls for
         this title. Only `force=True` bypasses it.
      D. INVALID LEGACY CONTRADICTION — tmdb_id NULL, enriched_at NOT
         NULL. Still DIRTY; never produced by this function anymore and
         never normalized here — F2 repairs the 18 historical rows.

    TMDB outcome handling:
      - SOURCE FAILURE (`/find` or detail fetch returns None — transport
        error, exhausted retries, non-200 status): no title_enrichment
        write of any kind, existing row (if any) left byte-for-byte
        untouched, `enriched_at` never touched, DDD/title_genres-sync
        skipped entirely (a TMDB outage says nothing about DDD or
        genres), returns None.
      - GENUINE NO-MATCH (`/find` succeeds, `movie_results == []`): if
        an existing row already has ANY data (a real `tmdb_id` to avoid
        downgrading, or an existing no-match row's other independently-
        owned columns like `composite_rating` to avoid clobbering), that
        existing row is preserved exactly — no rewrite, no genre-sync,
        no DDD refresh. Only a genuinely first-ever no-match (no
        existing row at all) writes a new, minimal identity-cache row:
        `tmdb_id = NULL`, `enriched_at = NULL`, every other TMDB-owned
        column real SQL NULL — never fabricated `""`/`"[]"` metadata
        implying TMDB returned empty data for a movie that doesn't
        exist there.
      - SUCCESS (`/find` matches and detail fetch succeeds): unchanged
        from historical behavior — full row written, `enriched_at = now`.
    """
    # Check cache
    existing = conn.execute(
        "SELECT * FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()

    if existing is not None and not force and existing["tmdb_id"] is None and existing["enriched_at"] is None:
        # State C: durable TMDB no-match. _is_stale(None) would say this
        # is stale (correct for state B, wrong here) — that ambiguity is
        # exactly why this needs its own check before the generic
        # freshness logic below, not folded into it.
        log.debug("Title %s has a durable TMDB no-match cached, skipping.", tconst)
        return dict(existing)

    refetch = force or (existing is not None and _is_stale(existing["enriched_at"]))
    if existing and not refetch:
        log.debug("Title %s already enriched, skipping.", tconst)
        return dict(existing)

    # Get title info from our DB
    title_row = conn.execute(
        "SELECT primaryTitle, genres, startYear FROM titles WHERE tconst = ?", (tconst,)
    ).fetchone()
    if not title_row:
        log.warning("Title %s not found in DB.", tconst)
        return None

    title_name = title_row["primaryTitle"]
    title_year = title_row["startYear"]
    log.info("Enriching title: %s (%s)", title_name, tconst)

    # ── TMDB ──
    find_result = tmdb_find_by_imdb(tconst)
    if find_result is None:
        # /find SOURCE FAILURE: never create/replace title_enrichment,
        # never touch enriched_at, never fabricate a durable no-match.
        log.warning("  TMDB /find failed (source failure) for %s.", tconst)
        return None

    movies = find_result.get("movie_results", [])
    tv_matches = find_result.get("tv_results", []) if not movies else []
    tv_episode_matches = find_result.get("tv_episode_results", []) if not movies and not tv_matches else []
    detail = None
    if movies:
        tmdb_id = movies[0]["id"]
        detail = tmdb_movie_detail(tmdb_id)
        if detail is None:
            # Matched an identity but the detail fetch failed: not full
            # enrichment, and per this batch's instructions the dedicated
            # bulk identity resolver (resolve_title_tmdb_identity) owns
            # identity-cache writes, not this legacy path — preserve
            # whatever existed (if anything) and make no write at all.
            log.warning("  TMDB detail fetch failed (source failure) for %s.", tconst)
            return None
    elif tv_matches or tv_episode_matches:
        # A real match exists under tv_results/tv_episode_results, not
        # just a bare absence from movie_results (the bug fixed in
        # resolve_title_tmdb_identity this batch) -- but everything
        # below this point (collection/budget/revenue/release_dates
        # certifications) is movie-shaped TMDB response extraction, so
        # writing it from a /tv/ response would mis-map fields that
        # don't mean the same thing or don't exist at all. Explicitly
        # refuses rather than silently calling tmdb_movie_detail on a
        # TV id (a different id namespace entirely -- it could by
        # coincidence return real, wrong movie data) or mis-extracting
        # TV-shaped fields through movie-shaped code. No write is made;
        # this is a real, scoped future addition (its own TV extraction
        # path), not attempted here.
        log.warning(
            "  Title %s matched TMDB as %s (id %s), not a movie -- this path doesn't "
            "support TV detail extraction yet; no write made.", tconst,
            "tv" if tv_matches else "tv_episode", (tv_matches or tv_episode_matches)[0]["id"],
        )
        return None
    elif existing is not None:
        # GENUINE NO-MATCH but a row already exists — whether it holds a
        # real tmdb_id (a later disagreement is never authority to
        # downgrade good cached data) or is itself an existing no-match
        # cache being force-reconfirmed (which may carry independently-
        # owned columns like composite_rating that a wholesale
        # INSERT OR REPLACE would silently null out). Either way:
        # preserve exactly — no write, no genre-sync, no DDD refresh.
        log.info(
            "  TMDB /find reports no match for %s; preserving existing "
            "title_enrichment row unchanged.", tconst,
        )
        return dict(existing)

    # ── Build enrichment record ──
    now = datetime.now(timezone.utc).isoformat()

    if detail:
        collection = detail.get("belongs_to_collection") or {}
        tmdb_genres_list = detail.get("genres", [])
        spoken_langs = _merge_languages(detail.get("spoken_languages", []))
        wikidata_id = (detail.get("external_ids") or {}).get("wikidata_id")

        enrichment = {
            "tconst": tconst,
            "tmdb_id": tmdb_id,
            "overview": detail.get("overview", ""),
            "tagline": detail.get("tagline", ""),
            "poster_path": detail.get("poster_path", ""),
            "backdrop_path": detail.get("backdrop_path", ""),
            "collection_id": collection.get("id"),
            "collection_name": collection.get("name"),
            "budget": detail.get("budget"),
            "revenue": detail.get("revenue"),
            "spoken_languages": spoken_langs,
            "tmdb_genres": json.dumps([g["name"] for g in tmdb_genres_list]),
            "origin_country": json.dumps(detail.get("origin_country", [])),
            "original_language": detail.get("original_language", ""),
            "tmdb_vote_average": detail.get("vote_average"),
            "tmdb_vote_count": detail.get("vote_count"),
            "tmdb_popularity": detail.get("popularity"),
            "wikidata_id": wikidata_id,
            "enriched_at": now,
        }

        # titles.genres is IMDb-canonical storage and is never rewritten
        # here (Part 2 Repair R3-2B) — tmdb_genres above already preserves
        # TMDB's raw genre list source-natively; title_genres is refreshed
        # from the effective-facet helper below, after title_enrichment is
        # written, so the effective computation can see it.

        # Keywords
        for kw in detail.get("keywords", {}).get("keywords", []):
            conn.execute(
                "INSERT OR REPLACE INTO title_keywords (tconst, keyword_id, keyword) VALUES (?, ?, ?)",
                (tconst, kw["id"], kw["name"]),
            )

        # Images
        conn.execute("DELETE FROM title_images WHERE tconst = ?", (tconst,))
        for img_type in ("backdrops", "posters", "logos"):
            for img in detail.get("images", {}).get(img_type, []):
                conn.execute(
                    """INSERT INTO title_images (tconst, type, file_path, width, height,
                       vote_average, vote_count, iso_639_1)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tconst,
                        img_type.rstrip("s"),  # 'backdrops' → 'backdrop'
                        img["file_path"],
                        img.get("width"),
                        img.get("height"),
                        img.get("vote_average"),
                        img.get("vote_count"),
                        img.get("iso_639_1"),
                    ),
                )
        # Videos (trailers, teasers, clips)
        videos = detail.get("videos", {}).get("results", [])
        conn.execute("DELETE FROM title_videos WHERE tconst = ?", (tconst,))
        for vid in videos:
            key = vid.get("key")
            if not key:
                continue
            conn.execute(
                """INSERT INTO title_videos
                   (tconst, video_key, site, video_type, name, official, size)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tconst, key, vid.get("site"), vid.get("type"), vid.get("name"),
                 1 if vid.get("official") else 0, vid.get("size")),
            )

        # Certifications (release_dates: per-country content ratings)
        cert_countries = detail.get("release_dates", {}).get("results", [])
        certs_stored = 0
        conn.execute("DELETE FROM title_certifications WHERE tconst = ?", (tconst,))
        for entry in cert_countries:
            country = entry.get("iso_3166_1")
            if not country:
                continue
            for rd in entry.get("release_dates", []):
                cert = (rd.get("certification") or "").strip()
                if not cert:
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO title_certifications (tconst, country, certification)
                       VALUES (?, ?, ?)""",
                    (tconst, country, cert),
                )
                certs_stored += 1
                break  # one certification per country is enough

        log.info("  TMDB: %d keywords, %d images, %d videos, %d certifications stored.",
                 len(detail.get("keywords", {}).get("keywords", [])),
                 sum(len(detail.get("images", {}).get(t, [])) for t in ("backdrops", "posters", "logos")),
                 len(videos), certs_stored)
    else:
        # GENUINE NO-MATCH, no existing row at all: a legitimate, minimal
        # durable identity/no-match cache — NOT full enrichment, so
        # enriched_at stays NULL, never `now`. Every TMDB-owned column is
        # real SQL NULL, not fabricated ""/"[]" — those would imply TMDB
        # returned empty metadata for a movie that, per this response,
        # doesn't exist there at all.
        log.warning("  No TMDB match found for %s.", tconst)
        enrichment = {
            "tconst": tconst,
            "tmdb_id": None,
            "overview": None,
            "tagline": None,
            "poster_path": None,
            "backdrop_path": None,
            "collection_id": None,
            "collection_name": None,
            "budget": None,
            "revenue": None,
            "spoken_languages": None,
            "tmdb_genres": None,
            "origin_country": None,
            "original_language": None,
            "tmdb_vote_average": None,
            "tmdb_vote_count": None,
            "tmdb_popularity": None,
            "wikidata_id": None,
            "enriched_at": None,
        }

    # ── Store TMDB recommendations ──
    if detail:
        recs = detail.get("recommendations", {}).get("results", [])
        if recs:
            conn.execute("DELETE FROM title_recommendations WHERE tconst = ?", (tconst,))
            for rec in recs:
                # Resolve the recommended film's own IMDb ID for free by
                # checking whether it's already in our own enriched catalog
                # (no extra TMDB call needed). Stays NULL if it isn't.
                match = conn.execute(
                    "SELECT tconst FROM title_enrichment WHERE tmdb_id = ?",
                    (rec["id"],),
                ).fetchone()
                rec_imdb = match[0] if match else None
                conn.execute(
                    """INSERT OR IGNORE INTO title_recommendations
                       (tconst, recommended_tconst, recommended_tmdb_id, title,
                        vote_average, vote_count, poster_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (tconst, rec_imdb, rec["id"], rec.get("title", ""),
                     rec.get("vote_average"), rec.get("vote_count"), rec.get("poster_path")),
                )
            log.info("  TMDB: %d recommendations stored.", len(recs))

    # ── Insert enrichment ──
    conn.execute(
        """INSERT OR REPLACE INTO title_enrichment
           (tconst, tmdb_id, overview, tagline, poster_path, backdrop_path,
            collection_id, collection_name, budget, revenue,
            spoken_languages, tmdb_genres, origin_country, original_language,
            tmdb_vote_average, tmdb_vote_count, tmdb_popularity, wikidata_id,
            enriched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            enrichment["tconst"], enrichment["tmdb_id"],
            enrichment["overview"], enrichment["tagline"],
            enrichment["poster_path"], enrichment["backdrop_path"],
            enrichment["collection_id"], enrichment["collection_name"],
            enrichment["budget"], enrichment["revenue"],
            enrichment["spoken_languages"], enrichment["tmdb_genres"],
            enrichment["origin_country"], enrichment["original_language"],
            enrichment["tmdb_vote_average"], enrichment["tmdb_vote_count"],
            enrichment["tmdb_popularity"], enrichment["wikidata_id"],
            enrichment["enriched_at"],
        ),
    )

    if detail:
        # Refresh the derived effective-facet layer now that
        # title_enrichment.tmdb_genres reflects this enrichment —
        # titles.genres itself was never touched above (Part 2 Repair
        # R3-2B). Only meaningful on genuine success: a no-match cache
        # row contributes no TMDB genre data, so re-syncing merely to
        # establish/read that cache would be a pointless title_genres
        # write (Batch 3B-F1.1).
        sync_title_genres_for_title(conn, tconst)

    # ── DDD triggers ──
    conn.execute("DELETE FROM title_triggers WHERE tconst = ?", (tconst,))
    ddd_data = ddd_find_by_imdb(tconst, title_name, title_year)
    if ddd_data:
        stats = ddd_data.get("topicItemStats", [])
        inserted = 0
        for item in stats:
            topic_id = item.get("TopicId")
            yes = item.get("yesSum", 0)
            no = item.get("noSum", 0)
            if yes > no:
                result = "yes"
            elif no > yes:
                result = "no"
            else:
                result = "unknown"

            comment = item.get("comment", "")
            conn.execute(
                """INSERT OR REPLACE INTO title_triggers
                   (tconst, topic_id, category, topic_name, slug,
                    yes_votes, no_votes, result, top_comment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tconst, topic_id,
                    (item.get("TopicCategory") or {}).get("name", ""),
                    item.get("doesName", ""),
                    item.get("slug", ""),
                    yes, no, result,
                    comment if comment else None,
                ),
            )
            inserted += 1
        log.info("  DDD: %d trigger topics stored (%d yes, %d no).",
                 inserted,
                 sum(1 for s in stats if s.get("yesSum", 0) > s.get("noSum", 0)),
                 sum(1 for s in stats if s.get("noSum", 0) > s.get("yesSum", 0)))
    else:
        log.warning("  No DDD data found for %s.", tconst)

    conn.commit()
    return enrichment


def enrich_title_semantic(
    conn: sqlite3.Connection, tconst: str, *, force: bool = False, sync_effective_genres: bool = True,
) -> dict | None:
    """R4-2C.3A.3B: semantic-only enrichment for the bulk coverage job.

    Separate, explicit write path from `enrich_title` above — that
    function (and the manual "🔄 Fetch metadata" UX it backs) is
    completely unchanged. This one writes ONLY the fields a
    recommendation-semantic signal needs: `title_enrichment`'s
    overview/tagline/tmdb_genres/origin_country/original_language/
    wikidata_id/tmdb_id, `title_keywords`, and the derived effective-
    genre facets via `sync_title_genres_for_title`. It never touches
    `title_images`/`title_videos`/`title_certifications`/
    `title_recommendations`/`title_triggers` (DDD) — those stay exactly
    whatever `enrich_title` last left them as.

    Column-specific UPSERT, not a full-row REPLACE: a title that
    already has full-detail data (budget, revenue, poster_path, ...)
    from a prior `enrich_title` call must not have those fields
    silently NULLed out just because this narrower payload doesn't
    carry them.

    Keyword ownership: only touched on a genuinely successful TMDB
    response (`detail is not None`) — a network/lookup failure must
    never delete previously-known keywords. A successful response with
    a genuinely empty keyword list DOES clear stale keyword rows (the
    response is the source of truth once it succeeds).

    `enriched_at` ownership (R4-2C.3A.3B correction): `enriched_at` is
    `enrich_title`'s full-detail-enrichment freshness timestamp — a
    semantic-only write must never set or refresh it, or a stale full
    enrichment would wrongly read as fresh and a legitimate future
    `enrich_title(force=False)` call would wrongly be skipped. A
    brand-new semantic-only row gets `enriched_at = NULL`; an existing
    row (from a prior `enrich_title` OR a prior semantic call) keeps
    its exact existing value untouched — the UPSERT's `DO UPDATE SET`
    deliberately never lists `enriched_at`.

    Idempotence therefore cannot use `_is_stale(enriched_at)` the way
    `enrich_title` does (it would always read NULL -> always stale for
    a purely-semantic row). Instead: any existing `title_enrichment`
    row — matched or attempted-no-match — means an attempt already
    happened, and is skipped unless `force=True`, mirroring
    `pipeline.semantic_enrich.plan_title`'s own default retry policy
    exactly rather than introducing a second, inconsistent skip rule.

    `sync_effective_genres` (R4-2C.3A.3C.2B, default True — unchanged
    for every existing caller): the pilot executor is the only caller
    that ever passes `False`. `discover_semantic_target`'s per-anchor
    candidate ranking reads `title_genres` (the effective-facet
    projection this flag controls, not `titles.genres`, IMDb-canonical
    and never touched here) — an existing target member gaining a new
    effective genre can, in a saturated per-anchor window, displace a
    *different*, unrelated member out of the frozen target, changing
    its SHA (proven in
    `tests/test_semantic_enrich.py::TestPilotMemberCrossAnchorTargetMutation`).
    A pilot run must stay target-stable across every interrupt/resume
    while its own writes are still landing, so it defers this
    projection; TMDB/Wikidata source data, attempt-state, and keywords
    are written exactly as normal either way. The deferred titles get a
    separate, explicitly-authorized facet-sync pass after the pilot is
    reviewed — never silently, and never by widening this flag into a
    CLI switch.

    TMDB failure vs. no-match (R4-2C.3A.3C.2A correction): `tmdb_find_by_imdb`
    returns `None` ONLY on a transport/API failure (`_tmdb_get` exhausts
    its retries or gets a non-200 status) — TMDB's /find endpoint always
    returns 200 with empty result lists for a genuinely unmatched IMDb
    ID, so a *successful* no-match is a truthy dict with `movie_results:
    []`, never `None`. A durable ATTEMPTED_NO_MATCH row must only ever
    be written for that genuine, successful empty result — never for a
    transport/API failure, which would otherwise poison a merely
    transient failure into a permanent skip (the planner's default
    policy treats ATTEMPTED_NO_MATCH as done unless
    `--retry-tmdb-no-match`). On any failure (find or detail fetch): if
    a row already exists, it is returned unchanged (whether it was
    previously matched or a genuine no-match — failure never
    invalidates prior good state, the same principle already applied to
    Wikidata's FAILED status); if no row exists yet, none is created —
    the title stays TMDB_UNATTEMPTED so the very next run retries it
    automatically, with no `--retry-tmdb-no-match` needed.
    """
    existing = conn.execute(
        "SELECT * FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if existing is not None and not force:
        log.debug("Title %s already has a semantic TMDB attempt, skipping.", tconst)
        return dict(existing)

    title_row = conn.execute(
        "SELECT primaryTitle FROM titles WHERE tconst = ?", (tconst,)
    ).fetchone()
    if not title_row:
        log.warning("Title %s not found in DB.", tconst)
        return None

    log.info("Semantic-enriching title: %s (%s)", title_row["primaryTitle"], tconst)

    find_result = tmdb_find_by_imdb(tconst)
    find_failed = find_result is None
    tmdb_id = None
    detail = None
    detail_failed = False
    media_type = None
    if find_result:
        movies = find_result.get("movie_results", [])
        tv_matches = find_result.get("tv_results", []) if not movies else []
        if movies:
            tmdb_id = movies[0]["id"]
            media_type = "movie"
            detail = tmdb_movie_detail_semantic(tmdb_id)
            detail_failed = detail is None
        elif tv_matches:
            # Same movie_results-only bug class as resolve_title_tmdb_
            # identity/enrich_title/enrich_title_full_detail, fixed the
            # same way -- unlike those, this function's extracted
            # fields (overview/tagline/genres/origin_country/original_
            # language/external_ids) are identical in shape on a /tv/
            # response, so full semantic TV support is real here, not
            # a refusal. Only the keywords key differs (movie nests
            # under "keywords", tv under "results").
            tmdb_id = tv_matches[0]["id"]
            media_type = "tv"
            detail = tmdb_tv_detail_semantic(tmdb_id)
            detail_failed = detail is None

    if detail:
        wikidata_id = (detail.get("external_ids") or {}).get("wikidata_id")
        overview = detail.get("overview", "")
        tagline = detail.get("tagline", "")
        origin_country = json.dumps(detail.get("origin_country", []))
        original_language = detail.get("original_language", "") or ""
        tmdb_genres_json = json.dumps([g["name"] for g in detail.get("genres", [])])
        keywords_key = "results" if media_type == "tv" else "keywords"
        keywords = detail.get("keywords", {}).get(keywords_key, [])
        log.info("  TMDB (semantic): %d keywords stored.", len(keywords))
    elif find_failed or detail_failed:
        # Transport/API failure, not a genuine no-match — never durably
        # recorded. Preserve any existing state as-is; create nothing new.
        if existing is not None:
            log.warning("  TMDB fetch failed for %s (semantic); keeping existing state.", tconst)
            return dict(existing)
        log.warning("  TMDB fetch failed for %s (semantic); leaving unattempted for retry.", tconst)
        return None
    else:
        # find_result was a genuine, successful response with zero
        # movie_results — a real, durable no-match.
        log.warning("  No TMDB match found for %s (semantic).", tconst)
        overview = tagline = original_language = ""
        origin_country = "[]"
        tmdb_genres_json = "[]"
        wikidata_id = None
        keywords = []

    try:
        conn.execute("ALTER TABLE title_enrichment ADD COLUMN tmdb_media_type TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists

    conn.execute(
        """INSERT INTO title_enrichment
               (tconst, tmdb_id, overview, tagline, tmdb_genres,
                origin_country, original_language, wikidata_id, enriched_at, tmdb_media_type)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
           ON CONFLICT(tconst) DO UPDATE SET
               tmdb_id=excluded.tmdb_id,
               overview=excluded.overview,
               tagline=excluded.tagline,
               tmdb_genres=excluded.tmdb_genres,
               origin_country=excluded.origin_country,
               original_language=excluded.original_language,
               wikidata_id=excluded.wikidata_id,
               tmdb_media_type=excluded.tmdb_media_type
        """,
        (tconst, tmdb_id, overview, tagline, tmdb_genres_json,
         origin_country, original_language, wikidata_id, media_type),
    )

    if detail is not None:
        conn.execute("DELETE FROM title_keywords WHERE tconst = ?", (tconst,))
        for kw in keywords:
            conn.execute(
                "INSERT OR REPLACE INTO title_keywords (tconst, keyword_id, keyword) VALUES (?, ?, ?)",
                (tconst, kw["id"], kw["name"]),
            )

    # Refresh the derived effective-facet layer, same as enrich_title —
    # titles.genres (IMDb canonical) is never touched here either. The
    # pilot executor defers this (sync_effective_genres=False) to keep
    # the frozen semantic target stable across interrupt/resume — see
    # this function's docstring.
    if sync_effective_genres:
        sync_title_genres_for_title(conn, tconst)

    conn.commit()
    return {
        "tconst": tconst,
        "tmdb_id": tmdb_id,
        "matched": detail is not None,
        "overview": overview,
        "tagline": tagline,
        "wikidata_id": wikidata_id,
    }


FULL_DETAIL_SUCCESS = "success"
FULL_DETAIL_ALREADY_FULL = "already_full"
FULL_DETAIL_SOURCE_FAILURE = "source_failure"
FULL_DETAIL_NO_TMDB_ID = "no_tmdb_id"
FULL_DETAIL_UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"


@dataclass(frozen=True)
class FullDetailResult:
    """Structured outcome for `enrich_title_full_detail` — the caller
    never needs to parse a log string to know what happened.

    `outcome` is one of the FULL_DETAIL_* constants above:
      FULL_DETAIL_SUCCESS       — a genuine TMDB detail response was
          received and written; `enriched_at` is now set.
      FULL_DETAIL_ALREADY_FULL  — `title_enrichment.enriched_at` was
          already non-NULL and `force` was not set; nothing was touched.
      FULL_DETAIL_SOURCE_FAILURE — the TMDB detail request failed
          (transport error, non-200, exhausted retries); nothing was
          written, the existing row (semantic or full) is untouched.
      FULL_DETAIL_NO_TMDB_ID    — there is no existing `title_enrichment`
          row, or its `tmdb_id` is NULL (the title was never TMDB-matched
          by the semantic pass); nothing was touched, no network call
          was made. Not a failure — a caller precondition this function
          refuses to guess its way around.
      FULL_DETAIL_UNSUPPORTED_MEDIA_TYPE — tmdb_media_type is 'tv' or
          'tv_episode'. This function's field extraction (collection,
          budget, revenue, release_dates, spoken_languages) is shaped
          for TMDB's /movie/ response; a /tv/ response has different
          fields entirely (seasons, networks, no budget/revenue). No
          network call was made rather than risk silently mis-mapping
          TV-shaped data through movie-shaped extraction code -- TV
          full-detail support needs its own extraction path, not
          attempted here. A NULL tmdb_media_type (every row matched
          before this field existed) is treated as 'movie', matching
          this function's only possible behavior before now.
    """

    tconst: str
    outcome: str
    tmdb_id: int | None
    keyword_count: int = 0
    image_count: int = 0
    video_count: int = 0
    certification_count: int = 0
    recommendation_count: int = 0


def enrich_title_full_detail(
    conn: sqlite3.Connection, tconst: str, *, force: bool = False, sync_effective_genres: bool = False,
) -> FullDetailResult:
    """Full TMDB movie detail enrichment using an ALREADY-KNOWN `tmdb_id`
    (from a prior `enrich_title_semantic` match) — never calls
    `tmdb_find_by_imdb`. One `tmdb_movie_detail(tmdb_id)` request (already
    bundles credits/keywords/images/videos/external_ids/recommendations/
    release_dates via `append_to_response` — no extra requests needed)
    fills the fields the semantic-only pass deliberately omits: poster,
    backdrop, collection, budget, revenue, spoken_languages, TMDB
    vote_average/vote_count/popularity, plus the `title_images`/
    `title_videos`/`title_certifications`/`title_recommendations` child
    tables. Never calls DoesTheDogDie or Wikidata — those are separate,
    deliberately excluded from this path.

    Distinct from `enrich_title()`: that function re-resolves the TMDB ID
    via `/find` every time, unconditionally syncs effective genres, and
    unconditionally calls DDD — none of which this bulk-detail path wants
    (see R4 "Full TMDB Detail" batch rationale). `enrich_title()` itself
    is unchanged and still backs the manual "🔄 Fetch metadata" UX.

    Atomicity: all writes for one title (the `title_enrichment` UPDATE
    plus every child-table DELETE+INSERT) happen inside one transaction,
    committed together. Any exception during writes triggers an explicit
    `conn.rollback()` before re-raising — a partial per-title write can
    never leak into a later title's `commit()`. Unexpected DB/programming
    exceptions are never swallowed (no bare `except Exception: pass`);
    only a `None` TMDB response (the source itself failing) is a
    structured, non-raising outcome.

    `enriched_at` is set ONLY on a genuine successful detail response —
    this is what actually marks a row "fully enriched" going forward
    (unlike `enrich_title_semantic`, which always leaves it NULL)."""
    existing = conn.execute(
        "SELECT * FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if existing is None or existing["tmdb_id"] is None:
        return FullDetailResult(tconst=tconst, outcome=FULL_DETAIL_NO_TMDB_ID, tmdb_id=None)

    tmdb_id = existing["tmdb_id"]
    media_type = existing["tmdb_media_type"] if "tmdb_media_type" in existing.keys() else None
    if media_type in ("tv", "tv_episode"):
        return FullDetailResult(tconst=tconst, outcome=FULL_DETAIL_UNSUPPORTED_MEDIA_TYPE, tmdb_id=tmdb_id)
    if existing["enriched_at"] is not None and not force:
        return FullDetailResult(tconst=tconst, outcome=FULL_DETAIL_ALREADY_FULL, tmdb_id=tmdb_id)

    log.info("Full-detail enriching title: %s (tmdb_id=%s)", tconst, tmdb_id)
    detail = tmdb_movie_detail(tmdb_id)
    if detail is None:
        log.warning("  TMDB full-detail fetch failed for %s; existing state preserved.", tconst)
        return FullDetailResult(tconst=tconst, outcome=FULL_DETAIL_SOURCE_FAILURE, tmdb_id=tmdb_id)

    collection = detail.get("belongs_to_collection") or {}
    tmdb_genres_list = detail.get("genres", [])
    spoken_langs = _merge_languages(detail.get("spoken_languages", []))
    wikidata_id = (detail.get("external_ids") or {}).get("wikidata_id")
    now = datetime.now(timezone.utc).isoformat()

    keywords = detail.get("keywords", {}).get("keywords", [])
    images_by_type = detail.get("images") or {}
    videos = detail.get("videos", {}).get("results", [])
    cert_countries = detail.get("release_dates", {}).get("results", [])
    recs = detail.get("recommendations", {}).get("results", [])

    try:
        conn.execute(
            """UPDATE title_enrichment SET
                   overview=?, tagline=?, poster_path=?, backdrop_path=?,
                   collection_id=?, collection_name=?, budget=?, revenue=?,
                   spoken_languages=?, tmdb_genres=?, origin_country=?, original_language=?,
                   tmdb_vote_average=?, tmdb_vote_count=?, tmdb_popularity=?, wikidata_id=?,
                   enriched_at=?
               WHERE tconst=?""",
            (
                detail.get("overview", ""), detail.get("tagline", ""),
                detail.get("poster_path", ""), detail.get("backdrop_path", ""),
                collection.get("id"), collection.get("name"),
                detail.get("budget"), detail.get("revenue"),
                spoken_langs, json.dumps([g["name"] for g in tmdb_genres_list]),
                json.dumps(detail.get("origin_country", [])), detail.get("original_language", ""),
                detail.get("vote_average"), detail.get("vote_count"), detail.get("popularity"),
                wikidata_id, now, tconst,
            ),
        )

        conn.execute("DELETE FROM title_keywords WHERE tconst = ?", (tconst,))
        for kw in keywords:
            conn.execute(
                "INSERT OR REPLACE INTO title_keywords (tconst, keyword_id, keyword) VALUES (?, ?, ?)",
                (tconst, kw["id"], kw["name"]),
            )

        conn.execute("DELETE FROM title_images WHERE tconst = ?", (tconst,))
        image_count = 0
        seen_images: set[tuple[str, str]] = set()
        for img_type in ("backdrops", "posters", "logos"):
            for img in images_by_type.get(img_type, []):
                # Batch 9: title_images has no UNIQUE constraint on
                # (tconst, type, file_path) -- TMDB's own response can
                # (rarely, observed live: 5/162,352 rows in production
                # before this fix) list the exact same image twice
                # within one images.<type> array, which a bare INSERT
                # would durably duplicate. Dedup here rather than add a
                # schema constraint -- this is the actual point where
                # the duplicate is created.
                image_key = (img_type.rstrip("s"), img["file_path"])
                if image_key in seen_images:
                    continue
                seen_images.add(image_key)
                conn.execute(
                    """INSERT INTO title_images (tconst, type, file_path, width, height,
                       vote_average, vote_count, iso_639_1)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tconst, img_type.rstrip("s"), img["file_path"],
                        img.get("width"), img.get("height"),
                        img.get("vote_average"), img.get("vote_count"), img.get("iso_639_1"),
                    ),
                )
                image_count += 1

        conn.execute("DELETE FROM title_videos WHERE tconst = ?", (tconst,))
        video_count = 0
        seen_video_keys: set[str] = set()
        for vid in videos:
            key = vid.get("key")
            if not key or key in seen_video_keys:
                continue
            seen_video_keys.add(key)
            conn.execute(
                """INSERT INTO title_videos
                   (tconst, video_key, site, video_type, name, official, size)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tconst, key, vid.get("site"), vid.get("type"), vid.get("name"),
                 1 if vid.get("official") else 0, vid.get("size")),
            )
            video_count += 1

        conn.execute("DELETE FROM title_certifications WHERE tconst = ?", (tconst,))
        certification_count = 0
        for entry in cert_countries:
            country = entry.get("iso_3166_1")
            if not country:
                continue
            for rd in entry.get("release_dates", []):
                cert = (rd.get("certification") or "").strip()
                if not cert:
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO title_certifications (tconst, country, certification)
                       VALUES (?, ?, ?)""",
                    (tconst, country, cert),
                )
                certification_count += 1
                break  # one certification per country is enough

        conn.execute("DELETE FROM title_recommendations WHERE tconst = ?", (tconst,))
        recommendation_count = 0
        for rec in recs:
            match = conn.execute(
                "SELECT tconst FROM title_enrichment WHERE tmdb_id = ?", (rec["id"],)
            ).fetchone()
            rec_imdb = match[0] if match else None
            conn.execute(
                """INSERT OR IGNORE INTO title_recommendations
                   (tconst, recommended_tconst, recommended_tmdb_id, title,
                    vote_average, vote_count, poster_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tconst, rec_imdb, rec["id"], rec.get("title", ""),
                 rec.get("vote_average"), rec.get("vote_count"), rec.get("poster_path")),
            )
            recommendation_count += 1

        if sync_effective_genres:
            sync_title_genres_for_title(conn, tconst)

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    log.info(
        "  TMDB (full detail): %d keywords, %d images, %d videos, %d certifications, %d recommendations stored.",
        len(keywords), image_count, video_count, certification_count, recommendation_count,
    )
    return FullDetailResult(
        tconst=tconst, outcome=FULL_DETAIL_SUCCESS, tmdb_id=tmdb_id,
        keyword_count=len(keywords), image_count=image_count, video_count=video_count,
        certification_count=certification_count, recommendation_count=recommendation_count,
    )


# ── TMDB identity resolution (Batch 2: full-catalog foundation) ───────
#
# Separate operation from both enrich_title_semantic (find + detail
# together) and enrich_title_full_detail (detail only, requires an
# existing tmdb_id). For the ~845k catalog titles outside the current
# semantic-pilot-covered priority slice, identity must be resolved on
# its own first — this function does /find ONLY, never calls
# tmdb_movie_detail, so a bulk identity-resolution pass and a bulk
# full-detail pass can run as two independent, independently-resumable
# stages. Reuses the EXISTING title_enrichment.tmdb_id nullity +
# pipeline.semantic_enrich.tmdb_attempt_state() as the durable cache —
# already proven correct across the 47k-title production pilot — rather
# than introducing a second, parallel identity table.

TMDB_IDENTITY_CACHED_MATCH = "cached_match"
TMDB_IDENTITY_CACHED_NO_MATCH = "cached_no_match"
TMDB_IDENTITY_MATCHED = "matched"
TMDB_IDENTITY_NO_MATCH = "no_match"
TMDB_IDENTITY_SOURCE_FAILURE = "source_failure"


@dataclass(frozen=True)
class TmdbIdentityResult:
    tconst: str
    outcome: str
    tmdb_id: int | None
    media_type: str | None = None   # 'movie' | 'tv' | 'tv_episode' -- which TMDB id namespace
    # tmdb_id belongs to. Movie and TV ids are separate spaces (a movie
    # id 550 and a tv id 550 are unrelated) -- every downstream detail/
    # credits/external-ids call MUST route on this, never assume /movie/.
    episode_parent: dict | None = None   # {"show_id", "season_number", "episode_number"}
    # when media_type == "tv_episode" -- /find's own tv_episode_results
    # entries carry these directly, no extra request needed. None for
    # every other media_type.


def resolve_title_tmdb_identity(
    conn: sqlite3.Connection, tconst: str, *, force: bool = False,
) -> TmdbIdentityResult:
    """Resolve (and durably cache) a title's TMDB id via /find only —
    never calls tmdb_movie_detail. Safe to call for any title regardless
    of whether it was ever part of the semantic pilot.

    Cache: an existing `title_enrichment` row with a non-NULL `tmdb_id`
    is CACHED_MATCH (zero HTTP calls); an existing row with NULL
    `tmdb_id` is CACHED_NO_MATCH (zero HTTP calls) — both use the exact
    same `pipeline.semantic_enrich.tmdb_attempt_state()` already proven
    across the production pilot. `force=True` bypasses the cache short-
    circuit and re-calls /find, but a fresh NO_MATCH result never
    overwrites an existing real (non-NULL) tmdb_id — a later transient
    re-verification failure must never regress previously-good identity.

    Source failure (transport/429-exhaustion/5xx): writes nothing at
    all, returns SOURCE_FAILURE — absence from title_enrichment (or an
    unchanged existing row) is automatically retryable on the next pass,
    matching every other source's failure convention in this module.

    Media-type aware: /find's response carries movie_results, tv_
    results, and tv_episode_results as separate keys. Movie and TV ids
    are different id spaces (a movie id 550 and a tv id 550 are
    unrelated), so which one matched is recorded in tmdb_media_type and
    returned on the result — every downstream detail/credits/external-
    ids call must route on it, never assume /movie/. Checked in order
    movie, then tv, then tv_episode; a title can't legitimately appear
    in more than one, and movie first preserves prior behavior for
    titles that do have real movie_results."""
    from pipeline.semantic_enrich import (
        TMDB_ATTEMPTED_NO_MATCH,
        TMDB_MATCHED,
        tmdb_attempt_state,
    )

    for col, decl in (
        ("tmdb_media_type", "TEXT"), ("tmdb_episode_show_id", "INTEGER"),
        ("tmdb_episode_season_number", "INTEGER"), ("tmdb_episode_number", "INTEGER"),
    ):
        try:
            conn.execute(f"ALTER TABLE title_enrichment ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass  # column already exists

    existing = conn.execute(
        "SELECT tmdb_id, tmdb_media_type, tmdb_episode_show_id, tmdb_episode_season_number, "
        "tmdb_episode_number FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()

    def _existing_episode_parent():
        if existing["tmdb_episode_show_id"] is None:
            return None
        return {
            "show_id": existing["tmdb_episode_show_id"],
            "season_number": existing["tmdb_episode_season_number"],
            "episode_number": existing["tmdb_episode_number"],
        }

    if not force:
        state = tmdb_attempt_state(conn, tconst)
        if state == TMDB_MATCHED:
            return TmdbIdentityResult(
                tconst, TMDB_IDENTITY_CACHED_MATCH, existing["tmdb_id"], existing["tmdb_media_type"],
                _existing_episode_parent(),
            )
        if state == TMDB_ATTEMPTED_NO_MATCH:
            return TmdbIdentityResult(tconst, TMDB_IDENTITY_CACHED_NO_MATCH, None)

    find_result = tmdb_find_by_imdb(tconst)
    if find_result is None:
        return TmdbIdentityResult(tconst, TMDB_IDENTITY_SOURCE_FAILURE, None)

    for result_key, media_type in (
        ("movie_results", "movie"), ("tv_results", "tv"), ("tv_episode_results", "tv_episode"),
    ):
        matches = find_result.get(result_key, [])
        if matches:
            match = matches[0]
            tmdb_id = match["id"]
            episode_parent = None
            if media_type == "tv_episode":
                # /find's own tv_episode_results entry already carries
                # the parent show id plus season/episode number -- no
                # extra request needed to preserve this relationship.
                episode_parent = {
                    "show_id": match.get("show_id"),
                    "season_number": match.get("season_number"),
                    "episode_number": match.get("episode_number"),
                }
            conn.execute(
                """INSERT INTO title_enrichment
                       (tconst, tmdb_id, tmdb_media_type, tmdb_episode_show_id,
                        tmdb_episode_season_number, tmdb_episode_number)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(tconst) DO UPDATE SET tmdb_id=excluded.tmdb_id,
                       tmdb_media_type=excluded.tmdb_media_type,
                       tmdb_episode_show_id=excluded.tmdb_episode_show_id,
                       tmdb_episode_season_number=excluded.tmdb_episode_season_number,
                       tmdb_episode_number=excluded.tmdb_episode_number""",
                (tconst, tmdb_id, media_type,
                 episode_parent["show_id"] if episode_parent else None,
                 episode_parent["season_number"] if episode_parent else None,
                 episode_parent["episode_number"] if episode_parent else None),
            )
            conn.commit()
            return TmdbIdentityResult(tconst, TMDB_IDENTITY_MATCHED, tmdb_id, media_type, episode_parent)

    # Genuine, successful empty response (across movie, tv, AND
    # tv_episode) — a real, verified absence, not a movie-only check.
    # Never overwrite an existing real tmdb_id with NULL — only durable
    # when creating a fresh row or confirming an already-NULL one.
    if existing is not None and existing["tmdb_id"] is not None:
        return TmdbIdentityResult(
            tconst, TMDB_IDENTITY_CACHED_MATCH, existing["tmdb_id"], existing["tmdb_media_type"],
            _existing_episode_parent(),
        )
    conn.execute(
        """INSERT INTO title_enrichment (tconst, tmdb_id, tmdb_media_type) VALUES (?, NULL, NULL)
           ON CONFLICT(tconst) DO NOTHING""",
        (tconst,),
    )
    conn.commit()
    return TmdbIdentityResult(tconst, TMDB_IDENTITY_NO_MATCH, None)


def enrich_title_wikidata(
    conn: sqlite3.Connection, tconst: str, *, force: bool = False,
    sync_effective_genres: bool = True,
) -> bool:
    """Enrich a title with Wikidata data (genres, awards, review scores,
    assessment tests, thematic tags — the FULL Wikidata title pass, as
    opposed to `enrich_title_wikidata_semantic`'s genres-only scope).

    Requires the title to already have been enriched with TMDB (needs wikidata_id).
    Returns True if data was fetched successfully (with or without any
    claims present), False if not applicable (no wikidata_id) or the
    fetch failed — this boolean contract is unchanged from before Batch 2.

    Batch 2 additions, all backward-compatible for existing callers:

    `sync_effective_genres` (default True, unchanged for every existing
    caller): the future full-catalog bulk pass will pass False to defer
    the `title_genres` projection exactly like the semantic TMDB pilot
    did — see `enrich_title_semantic`'s docstring for the underlying
    cross-anchor target-mutation rationale, identical here.

    Durable full-pass attempt state (`pipeline.wikidata_full_attempts`,
    installed separately, not required for this function to work — see
    that module's docstring for why `title_wikidata_genres` row-presence
    alone was insufficient): closes the gap where a title with zero P136
    genres but real awards/themes/scores was never marked done, causing
    infinite re-fetching on every bulk resume. If that table isn't
    installed, behavior falls back to the original title_wikidata_genres-
    presence heuristic, unchanged.

    Atomicity: all writes for one title (genres, awards, review scores,
    assessments, themes, plus the optional genre-sync) happen in one
    transaction. Any exception triggers an explicit rollback before
    re-raising — the same per-title-leak hazard `enrich_title_full_detail`
    was built to avoid, now closed here too.
    """
    from pipeline.wikidata_full_attempts import (
        WD_FULL_NOT_APPLICABLE,
        WD_FULL_SUCCESS_EMPTY,
        WD_FULL_SUCCESS_WITH_DATA,
        full_attempt_state,
        record_attempt as record_full_wikidata_attempt,
    )
    from pipeline.wikidata_full_attempts import table_exists as _wd_full_table_exists

    full_table_installed = _wd_full_table_exists(conn)

    if not force:
        if full_table_installed:
            state = full_attempt_state(conn, tconst)
            if state in (WD_FULL_SUCCESS_WITH_DATA, WD_FULL_SUCCESS_EMPTY):
                log.debug("Title %s already has a full Wikidata attempt (%s), skipping.", tconst, state)
                return True
            if state == WD_FULL_NOT_APPLICABLE:
                # Stale-cache check: only honor this if wikidata_id is
                # STILL absent right now. In a staged full-catalog
                # process, TMDB full-detail can obtain a wikidata_id for
                # a title AFTER an earlier Wikidata pass already recorded
                # NOT_APPLICABLE — that recording must not permanently
                # suppress Wikidata once a real dependency (wikidata_id)
                # later appears, without requiring a manual force=True.
                current = conn.execute(
                    "SELECT wikidata_id FROM title_enrichment WHERE tconst = ?", (tconst,)
                ).fetchone()
                if not current or not current["wikidata_id"]:
                    log.debug("Title %s previously found not applicable (no wikidata_id), skipping.", tconst)
                    return False
                log.debug(
                    "Title %s previously NOT_APPLICABLE but now has a wikidata_id — "
                    "stale, re-attempting.", tconst,
                )
                # Fall through to the real attempt below; a successful
                # (or newly not-applicable, impossible here since we just
                # confirmed a real id) outcome overwrites the stale row.
        else:
            # Pre-installation fallback: the original heuristic, unchanged.
            existing = conn.execute(
                "SELECT 1 FROM title_wikidata_genres WHERE tconst = ? LIMIT 1", (tconst,)
            ).fetchone()
            if existing:
                log.debug("Title %s already has Wikidata data, skipping.", tconst)
                return True

    # Get wikidata_id from title_enrichment
    row = conn.execute(
        "SELECT wikidata_id FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if not row or not row["wikidata_id"]:
        log.debug("No wikidata_id for %s, skipping Wikidata enrichment.", tconst)
        if full_table_installed:
            record_full_wikidata_attempt(conn, tconst, WD_FULL_NOT_APPLICABLE)
            conn.commit()
        return False

    wikidata_id = row["wikidata_id"]
    log.info("Wikidata enrichment for %s (%s)", tconst, wikidata_id)

    entity = fetch_title_wikidata_entity(wikidata_id)
    if not entity:
        log.warning("  Could not fetch Wikidata entity %s", wikidata_id)
        # Source failure — nothing recorded, stays retryable.
        return False

    return persist_title_wikidata_result(
        conn, tconst, entity,
        full_table_installed=full_table_installed,
        sync_effective_genres=sync_effective_genres,
    )


def fetch_title_wikidata_entity(wikidata_id: str) -> dict | None:
    """Network-only: fetch one Wikidata entity by QID. Thin wrapper
    around `wikidata_get_entity`, named/shaped to pair with
    `persist_title_wikidata_result` (Batch 8.1 fetch/persist split,
    mirroring `fetch_title_ddd`/`persist_title_ddd_result`) and with
    `fetch_titles_wikidata_batch` for the batched multi-title path."""
    return wikidata_get_entity(wikidata_id)


def fetch_titles_wikidata_batch(wikidata_ids: list[str]) -> tuple[dict[str, dict | None], set[str]]:
    """Network-only: fetch multiple titles' Wikidata entities in as few
    HTTP requests as possible (up to 50 QIDs per request) instead of
    one request per title. Batch 8.1: proven equivalent to N individual
    `fetch_title_wikidata_entity` calls for every claim this module
    parses, ~15-80x faster in practice (dominated by the fixed
    per-request throttle, not response size) — see
    `wikidata_candidate_benchmarks.json`/`wikidata_equivalence.json`.

    Batch 8.1A: returns `(entities, failed_qids)` — see
    `wikidata_get_entities_batch`'s docstring for the exact contract.
    A QID in `failed_qids` (equivalently, absent from `entities`) MUST
    be treated as SOURCE_FAILURE — retryable, never persisted as a
    durable success/empty/not-applicable state — by the caller."""
    return wikidata_get_entities_batch(wikidata_ids)


def collect_wikidata_label_qids(entity: dict) -> set[str]:
    """Batch 10.1: every QID `persist_title_wikidata_result` would need
    a label for, across all claim types (P136 genres, P166/P1411 award
    + P805 ceremony, P5021 assessment test/result/criterion, P921/P180
    themes) -- extracted with the exact same claim-parsing logic that
    function uses, but collecting only, never resolving or writing.
    Lets a bulk caller union this across a whole chunk's entities and
    resolve every QID with ONE deduplicated `wikidata_get_labels` call
    instead of persist_title_wikidata_result's own up-to-4-calls-per-
    title fanout (measured at 604 label HTTP calls for 500 titles in
    Batch 10.1's fanout audit -- 98.4% of all Wikidata HTTP traffic,
    with zero cross-title caching)."""
    qids: set[str] = set(_wd_get_claim_qids(entity, "P136"))

    for prop in ("P166", "P1411"):
        for claim in entity.get("claims", {}).get(prop, []):
            snak = claim.get("mainsnak", {})
            award_qid = snak.get("datavalue", {}).get("value", {}).get("id")
            if award_qid:
                qids.add(award_qid)
            ceremony_qid = _wd_parse_qualifier(claim, "P805")
            if ceremony_qid:
                qids.add(ceremony_qid)

    for claim in entity.get("claims", {}).get("P5021", []):
        snak = claim.get("mainsnak", {})
        test_qid = snak.get("datavalue", {}).get("value", {}).get("id")
        if test_qid:
            qids.add(test_qid)
        result_qid = _wd_parse_qualifier(claim, "P9259")
        if result_qid:
            qids.add(result_qid)
        criterion_qid = _wd_parse_qualifier(claim, "P1013")
        if criterion_qid:
            qids.add(criterion_qid)

    for prop in ("P921", "P180"):
        for claim in entity.get("claims", {}).get(prop, []):
            snak = claim.get("mainsnak", {})
            theme_qid = snak.get("datavalue", {}).get("value", {}).get("id")
            if theme_qid:
                qids.add(theme_qid)

    return qids


def persist_title_wikidata_result(
    conn: sqlite3.Connection, tconst: str, entity: dict, *,
    full_table_installed: bool, sync_effective_genres: bool = True,
    prefetched_labels: dict[str, str] | None = None,
) -> bool:
    """DB-only: persist an already-fetched Wikidata `entity` for one
    title. Batch 8.1 split of `enrich_title_wikidata`'s persistence
    half (unchanged logic, just parameterized on a pre-fetched entity
    instead of fetching it itself) so a batched fetch
    (`fetch_titles_wikidata_batch`) can feed N titles' entities into N
    serial calls of this function under ONE writer, exactly like DDD's
    fetch/persist split. `enrich_title_wikidata` itself now composes
    `fetch_title_wikidata_entity` + this function and is otherwise
    unchanged for every existing caller.

    `prefetched_labels` (Batch 10.1): when given, every label lookup
    below reads from this dict instead of calling `wikidata_get_labels`
    -- true zero-HTTP persistence for a bulk caller that has already
    resolved every QID in the chunk once via `collect_wikidata_label_qids`
    + one deduplicated `wikidata_get_labels` call. `None` (the default)
    preserves the exact original per-title live-fetch behavior for
    `enrich_title_wikidata`'s existing single-title callers -- this
    parameter is purely additive, no existing caller's behavior changes
    unless it explicitly passes prefetched_labels. Each section below
    preserves its own original fallback semantics exactly: genres/
    assessments/themes fall back to the QID itself for an unresolved
    label (`.get(qid, qid)`, identical whether the dict came from a
    live call or the prefetched one); awards only updates QIDs actually
    present in the resolved dict, leaving an unresolved one at its
    initial empty-string label, also identical either way.

    Atomicity/rollback semantics identical to the pre-split function:
    all writes for one title happen in one transaction, any exception
    triggers an explicit rollback before re-raising."""
    from pipeline.wikidata_full_attempts import (
        WD_FULL_SUCCESS_EMPTY,
        WD_FULL_SUCCESS_WITH_DATA,
        record_attempt as record_full_wikidata_attempt,
    )

    now = datetime.now(timezone.utc).isoformat()
    any_data_found = False

    try:
        # ── P136: Genres ──
        genre_qids = _wd_get_claim_qids(entity, "P136")
        if genre_qids:
            any_data_found = True
            labels = prefetched_labels if prefetched_labels is not None else wikidata_get_labels(genre_qids)
            conn.execute("DELETE FROM title_wikidata_genres WHERE tconst = ?", (tconst,))
            for qid in genre_qids:
                label = labels.get(qid, qid)
                conn.execute(
                    "INSERT OR IGNORE INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
                    (tconst, qid, label),
                )
            log.info("  Wikidata: %d genres stored.", len(genre_qids))

        # ── P166: Awards received ──
        awards_stored = 0
        for claim in entity.get("claims", {}).get("P166", []):
            snak = claim.get("mainsnak", {})
            award_qid = snak.get("datavalue", {}).get("value", {}).get("id")
            if not award_qid:
                continue
            ceremony_qid = _wd_parse_qualifier(claim, "P805")
            year = _wd_parse_qualifier(claim, "P585")
            conn.execute(
                """INSERT OR IGNORE INTO title_awards
                   (tconst, award_qid, award_label, result, ceremony_qid, ceremony_label, year)
                   VALUES (?, ?, ?, 'won', ?, ?, ?)""",
                (tconst, award_qid, "", ceremony_qid, "", year),
            )
            awards_stored += 1

        # ── P1411: Nominations ──
        for claim in entity.get("claims", {}).get("P1411", []):
            snak = claim.get("mainsnak", {})
            award_qid = snak.get("datavalue", {}).get("value", {}).get("id")
            if not award_qid:
                continue
            ceremony_qid = _wd_parse_qualifier(claim, "P805")
            year = _wd_parse_qualifier(claim, "P585")
            conn.execute(
                """INSERT OR IGNORE INTO title_awards
                   (tconst, award_qid, award_label, result, ceremony_qid, ceremony_label, year)
                   VALUES (?, ?, ?, 'nominated', ?, ?, ?)""",
                (tconst, award_qid, "", ceremony_qid, "", year),
            )
            awards_stored += 1

        if awards_stored:
            any_data_found = True
            # Batch-resolve award and ceremony labels
            award_rows = conn.execute(
                "SELECT DISTINCT award_qid FROM title_awards WHERE tconst = ? AND award_label = ''",
                (tconst,),
            ).fetchall()
            ceremony_rows = conn.execute(
                "SELECT DISTINCT ceremony_qid FROM title_awards WHERE tconst = ? AND ceremony_label = '' AND ceremony_qid IS NOT NULL",
                (tconst,),
            ).fetchall()
            all_qids = [r["award_qid"] for r in award_rows] + [r["ceremony_qid"] for r in ceremony_rows]
            if all_qids:
                if prefetched_labels is not None:
                    labels = {q: prefetched_labels[q] for q in all_qids if q in prefetched_labels}
                else:
                    labels = wikidata_get_labels(all_qids)
                for qid, label in labels.items():
                    conn.execute(
                        "UPDATE title_awards SET award_label = ? WHERE tconst = ? AND award_qid = ? AND award_label = ''",
                        (label, tconst, qid),
                    )
                    conn.execute(
                        "UPDATE title_awards SET ceremony_label = ? WHERE tconst = ? AND ceremony_qid = ? AND ceremony_label = ''",
                        (label, tconst, qid),
                    )
            log.info("  Wikidata: %d awards/nominations stored.", awards_stored)

        # ── P444: Review scores ──
        scores_stored = 0
        for claim in entity.get("claims", {}).get("P444", []):
            snak = claim.get("mainsnak", {})
            raw_score = snak.get("datavalue", {}).get("value")
            if not raw_score:
                continue
            # String score value
            if isinstance(raw_score, dict):
                raw_score = raw_score.get("amount", str(raw_score))
            raw_score = str(raw_score)

            reviewer_qid = _wd_parse_qualifier(claim, "P447")
            if reviewer_qid is None:
                # title_review_scores.source_qid is NOT NULL and part of
                # this table's natural key -- it is a source-ATTRIBUTED
                # review-score table by design (every current reader keys
                # off source_name, none reads source_qid directly, but the
                # schema and its UNIQUE(tconst, source_qid, determination_qid)
                # both encode "identified by which source rated it"). A P444
                # claim without a usable P447 reviewer/source qualifier has
                # no known source, so it is skipped rather than inventing
                # attribution (e.g. the claim's own QID, or a sentinel
                # string) -- fabricating provenance would be worse than
                # omitting the row. Batch 6.1: this is the exact structural
                # shape that crashed enrich_title_wikidata on tt1872163 /
                # Q111802830 with an uncaught NOT NULL IntegrityError.
                log.warning(
                    "  Wikidata P444 review score skipped for %s: "
                    "missing P447 reviewer/source attribution.", tconst,
                )
                continue
            determination_qid = _wd_parse_qualifier(claim, "P459")
            reviewer_name = _REVIEWER_QIDS.get(reviewer_qid, reviewer_qid)
            review_count_raw = _wd_parse_qualifier(claim, "P7887")  # number of reviews/ratings

            normalized = _normalize_score(raw_score)

            conn.execute(
                """INSERT OR REPLACE INTO title_review_scores
                   (tconst, source_qid, source_name, score, score_normalized,
                    review_count, determination_qid, retrieved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (tconst, reviewer_qid, reviewer_name, raw_score, normalized,
                 review_count_raw, determination_qid, now),
            )
            scores_stored += 1

        if scores_stored:
            any_data_found = True
            log.info("  Wikidata: %d review scores stored.", scores_stored)

        # ── P5021: Assessment tests (Bechdel test, Vito Russo test, etc.) ──
        assessment_qids: set[str] = set()
        assessment_claims = []
        for claim in entity.get("claims", {}).get("P5021", []):
            snak = claim.get("mainsnak", {})
            test_qid = snak.get("datavalue", {}).get("value", {}).get("id")
            if not test_qid:
                continue
            result_qid = _wd_parse_qualifier(claim, "P9259")
            criterion_qid = _wd_parse_qualifier(claim, "P1013")
            assessment_qids.add(test_qid)
            if result_qid:
                assessment_qids.add(result_qid)
            if criterion_qid:
                assessment_qids.add(criterion_qid)
            assessment_claims.append((test_qid, result_qid, criterion_qid))

        if assessment_claims:
            any_data_found = True
            labels = prefetched_labels if prefetched_labels is not None else wikidata_get_labels(list(assessment_qids))
            conn.execute("DELETE FROM title_wikidata_assessments WHERE tconst = ?", (tconst,))
            for test_qid, result_qid, criterion_qid in assessment_claims:
                conn.execute(
                    """INSERT OR IGNORE INTO title_wikidata_assessments
                       (tconst, test_qid, test_label, result_qid, result_label,
                        criterion_qid, criterion_label)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (tconst, test_qid, labels.get(test_qid, test_qid),
                     result_qid, labels.get(result_qid, result_qid) if result_qid else None,
                     criterion_qid, labels.get(criterion_qid, criterion_qid) if criterion_qid else None),
                )
            log.info("  Wikidata: %d assessment tests stored.", len(assessment_claims))

        # ── P921 + P180: Thematic tags (main subject / depicts) ──
        theme_qids: set[str] = set()
        theme_claims = []
        for prop, source in (("P921", "main_subject"), ("P180", "depicts")):
            for claim in entity.get("claims", {}).get(prop, []):
                snak = claim.get("mainsnak", {})
                theme_qid = snak.get("datavalue", {}).get("value", {}).get("id")
                if not theme_qid:
                    continue
                theme_qids.add(theme_qid)
                theme_claims.append((theme_qid, source))

        if theme_claims:
            any_data_found = True
            labels = prefetched_labels if prefetched_labels is not None else wikidata_get_labels(list(theme_qids))
            conn.execute("DELETE FROM title_wikidata_themes WHERE tconst = ?", (tconst,))
            for theme_qid, source in theme_claims:
                conn.execute(
                    """INSERT OR IGNORE INTO title_wikidata_themes
                       (tconst, theme_qid, theme_label, source)
                       VALUES (?, ?, ?, ?)""",
                    (tconst, theme_qid, labels.get(theme_qid, theme_qid), source),
                )
            log.info("  Wikidata: %d thematic tags stored.", len(theme_claims))

        # Refresh the derived effective-facet layer — mapped Wikidata genres
        # (via genre_mapping) may have changed; titles.genres itself is never
        # touched here (Part 2 Repair R3-2B). Deferred when the future bulk
        # full-catalog pass needs the frozen-target stability the semantic
        # TMDB pilot already established.
        if sync_effective_genres:
            sync_title_genres_for_title(conn, tconst)

        if full_table_installed:
            record_full_wikidata_attempt(
                conn, tconst,
                WD_FULL_SUCCESS_WITH_DATA if any_data_found else WD_FULL_SUCCESS_EMPTY,
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return True


def enrich_title_wikidata_semantic(
    conn: sqlite3.Connection, tconst: str, *, force: bool = False, sync_effective_genres: bool = True,
) -> dict | None:
    """R4-2C.3A.3C.2A: semantic-only Wikidata enrichment for the pilot
    executor — genres (P136) only, via the durable `title_wikidata_attempts`
    table. Sibling to `enrich_title_semantic`, with the same scope
    discipline: `enrich_title_wikidata` (above) also writes awards,
    review scores, assessment tests, and thematic tags — none of that
    is part of the frozen semantic profile (`SEMANTIC_PROFILE_VERSION`),
    so this function never touches those tables. Unlike
    `enrich_title_wikidata`, this function also durably records its own
    outcome (that function never calls `record_attempt` at all).

    Requires `title_wikidata_attempts` to be installed — this function
    exists to be driven by the pilot executor, which gates on that
    table's presence before ever calling it; raises RuntimeError if
    called without it rather than silently skipping the idempotence
    check that table exists to provide.

    Outcome semantics (mirrors `enrich_title_semantic`'s TMDB-side
    failure/no-match distinction exactly):
      entity fetch fails (transport/API, `wikidata_get_entity` returns
          None — Wikidata's API always returns 200 for a well-formed
          QID, so None here is never a genuine "no entity" response) ->
          WD_FAILED recorded; any existing `title_wikidata_genres` rows
          are left completely untouched — a failure must never
          invalidate prior good data (the same principle already
          established for `effective_attempt_state`'s FAILED handling).
      entity fetched, >=1 P136 genre claim -> WD_SUCCESS_WITH_GENRES
          recorded; existing genre rows REPLACED with the current
          response (a success is authoritative for present state).
      entity fetched, 0 P136 genre claims -> WD_SUCCESS_NO_GENRES
          recorded; any existing genre rows are CLEARED (a retry that
          newly resolves to zero genres must not leave stale rows
          behind — SUCCESS_NO_GENRES's own consistency invariant
          requires exactly 0 real genre rows).
      Only WD_FAILED preserves prior rows; both SUCCESS_* outcomes
      unconditionally clear before (re)writing, so this function's own
      write never produces a state `effective_attempt_state` would
      reject as inconsistent.

    Label semantics: `wikidata_get_labels` never raises and never
    signals failure distinctly from "no label found" — a total network
    failure returns `{}`, a partial one returns whatever batches
    succeeded, and both are indistinguishable from a genuinely
    label-less QID. P136 QIDs are the canonical source evidence; a
    label is descriptive enrichment on top of them. This function never
    lets incomplete label resolution block or downgrade an otherwise
    successful genre fetch: any QID with no resolved English label
    falls back to storing the bare QID string as `genre_label` (never a
    fabricated English name), and the attempt outcome is always decided
    from `genre_qids` alone, before `wikidata_get_labels` is even
    called — a label-lookup failure can never turn a genre success into
    WD_FAILED.

    `force` re-attempts even if a durable attempt row already exists,
    mirroring `enrich_title_semantic`'s own force semantics; default
    skips a title that already has any attempt row (matched or not).

    `sync_effective_genres` (R4-2C.3A.3C.2B, default True): see
    `enrich_title_semantic`'s docstring — same deferral, same reason
    (target-stability across pilot interrupt/resume), same "pilot
    executor is the only caller that ever passes False" contract.
    """
    from pipeline.wikidata_attempts import (
        WD_FAILED,
        WD_SUCCESS_NO_GENRES,
        WD_SUCCESS_WITH_GENRES,
        record_attempt,
    )
    from pipeline.wikidata_attempts import table_exists as _wd_table_exists

    if not _wd_table_exists(conn):
        raise RuntimeError(
            "title_wikidata_attempts is not installed — refusing to run "
            "semantic Wikidata enrichment without durable attempt-state tracking"
        )

    if not force:
        existing_attempt = conn.execute(
            "SELECT status FROM title_wikidata_attempts WHERE tconst = ?", (tconst,)
        ).fetchone()
        if existing_attempt is not None:
            log.debug("Title %s already has a Wikidata attempt, skipping.", tconst)
            return {"tconst": tconst, "status": existing_attempt["status"], "genre_count": None}

    row = conn.execute(
        "SELECT wikidata_id FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if not row or not row["wikidata_id"]:
        log.debug("No wikidata_id for %s, skipping Wikidata semantic enrichment.", tconst)
        return None

    wikidata_id = row["wikidata_id"]
    log.info("Semantic Wikidata enrichment for %s (%s)", tconst, wikidata_id)
    now = datetime.now(timezone.utc).isoformat()
    entity = wikidata_get_entity(wikidata_id)

    if entity is None:
        log.warning("  Wikidata fetch failed for %s (%s).", tconst, wikidata_id)
        record_attempt(conn, tconst, WD_FAILED, attempted_at=now, reason="entity fetch failed")
        conn.commit()
        return {"tconst": tconst, "status": WD_FAILED, "genre_count": None}

    genre_qids = _wd_get_claim_qids(entity, "P136")
    # A successful response is authoritative for the CURRENT genre-row
    # state either way — the DELETE is unconditional so a retry that
    # newly resolves to zero genres can't leave stale rows behind
    # (which would otherwise contradict SUCCESS_NO_GENRES's own
    # invariant: exactly 0 real genre rows). Only WD_FAILED (handled
    # above, before this point) ever preserves prior rows untouched.
    conn.execute("DELETE FROM title_wikidata_genres WHERE tconst = ?", (tconst,))
    if genre_qids:
        # wikidata_get_labels never raises and never signals failure
        # distinctly — a total or partial label-lookup failure just
        # returns fewer/no entries. The QID itself (never a fabricated
        # English label) is the fallback for anything unresolved, so
        # the P136 evidence is never lost or blocked merely because
        # label enrichment is incomplete.
        labels = wikidata_get_labels(genre_qids)
        for qid in genre_qids:
            label = labels.get(qid, qid)
            conn.execute(
                "INSERT OR IGNORE INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
                (tconst, qid, label),
            )
        status = WD_SUCCESS_WITH_GENRES
        log.info("  Wikidata (semantic): %d genres stored.", len(genre_qids))
    else:
        status = WD_SUCCESS_NO_GENRES
        log.info("  Wikidata (semantic): entity found, no P136 genres.")

    record_attempt(conn, tconst, status, attempted_at=now, completed_at=now)
    if sync_effective_genres:
        sync_title_genres_for_title(conn, tconst)
    conn.commit()
    return {"tconst": tconst, "status": status, "genre_count": len(genre_qids)}


# ── DDD standalone writer (Batch 2: bulk-safe path) ────────────────────


@dataclass(frozen=True)
class DDDEnrichResult:
    tconst: str
    outcome: str  # DDD_LOOKUP_MATCHED | DDD_LOOKUP_NO_MATCH | DDD_LOOKUP_SOURCE_FAILURE
    topic_count: int = 0


def enrich_title_ddd(conn: sqlite3.Connection, tconst: str, *, force: bool = False) -> DDDEnrichResult:
    """Dedicated title-level DDD enrichment — does NOT require
    `enrich_title()`, TMDB full-detail, or Wikidata to run first or in
    the same call. Runs independently so a DDD outage can never block
    TMDB/Wikidata bulk progress and vice versa.

    Fixes the two real defects `enrich_title()`'s inline DDD block has
    (left completely unchanged there, for the manual UX path only):

    1. Failure/no-match ambiguity — uses `ddd_lookup_by_imdb`'s
       structured result instead of a bare `None`.
    2. Data-destroying delete-before-fetch — `title_triggers` is only
       ever touched AFTER a confirmed MATCHED or NO_MATCH result. A
       SOURCE_FAILURE preserves the existing rows exactly and writes
       nothing anywhere, remaining retryable.

    Durable cache via `pipeline.ddd_attempts` (installed separately; if
    not installed, this function still works correctly, it just never
    skips — every call performs a fresh lookup).

    Batch 4.1A: composes `fetch_title_ddd` (network) then
    `persist_title_ddd_result` (DB, sparse writer) sequentially — same
    one-title-at-a-time, single-connection behavior as before. Callers
    do not need to change; the only observable difference is that a
    MATCHED write now stores only signal-bearing topic rows, so
    `topic_count` reflects rows actually stored (consistent with what
    the cache-hit branch above already returned) rather than the raw
    API item count."""
    from pipeline.ddd_attempts import (
        DDD_MATCHED as _DDD_CACHE_MATCHED,
        DDD_NO_MATCH as _DDD_CACHE_NO_MATCH,
        attempt_state as ddd_attempt_state,
        table_exists as ddd_attempts_table_exists,
    )

    ddd_cache_installed = ddd_attempts_table_exists(conn)

    if not force and ddd_cache_installed:
        state = ddd_attempt_state(conn, tconst)
        if state == _DDD_CACHE_MATCHED:
            topic_count = conn.execute(
                "SELECT COUNT(*) FROM title_triggers WHERE tconst = ?", (tconst,)
            ).fetchone()[0]
            return DDDEnrichResult(tconst, DDD_LOOKUP_MATCHED, topic_count)
        if state == _DDD_CACHE_NO_MATCH:
            return DDDEnrichResult(tconst, DDD_LOOKUP_NO_MATCH, 0)

    title_row = conn.execute(
        "SELECT primaryTitle, startYear FROM titles WHERE tconst = ?", (tconst,)
    ).fetchone()
    if not title_row:
        log.warning("Title %s not found in DB.", tconst)
        return DDDEnrichResult(tconst, DDD_LOOKUP_SOURCE_FAILURE, 0)

    result = fetch_title_ddd(tconst, title_row["primaryTitle"], title_row["startYear"])

    if result.status == DDD_LOOKUP_SOURCE_FAILURE:
        log.warning("  DDD lookup failed for %s; existing title_triggers preserved.", tconst)
        return DDDEnrichResult(tconst, DDD_LOOKUP_SOURCE_FAILURE, 0)

    topic_count = persist_title_ddd_result(conn, tconst, result)
    return DDDEnrichResult(tconst, result.status, topic_count)


def enrich_person(conn: sqlite3.Connection, nconst: str, *, force: bool = False) -> dict | None:
    """Enrich a single person with TMDB data.

    Stores: biography, birthday, deathday, gender, also_known_as,
    place_of_birth, homepage, profile photo, and all profile images.
    """
    existing = conn.execute(
        "SELECT * FROM person_enrichment WHERE nconst = ?", (nconst,)
    ).fetchone()
    refetch = force or (existing is not None and _is_stale(existing["enriched_at"]))
    if existing and not refetch:
        log.debug("Person %s already enriched, skipping.", nconst)
        return dict(existing)

    person_row = conn.execute(
        "SELECT primaryName FROM persons WHERE nconst = ?", (nconst,)
    ).fetchone()
    if not person_row:
        log.warning("Person %s not found in DB.", nconst)
        return None

    log.info("Enriching person: %s (%s)", person_row["primaryName"], nconst)

    find_result = tmdb_find_by_imdb(nconst)
    tmdb_id = None
    detail = None
    if find_result:
        people = find_result.get("person_results", [])
        if people:
            tmdb_id = people[0]["id"]
            detail = tmdb_person_detail(tmdb_id)

    now = datetime.now(timezone.utc).isoformat()

    if detail:
        aka = detail.get("also_known_as", [])
        enrichment = {
            "nconst": nconst,
            "tmdb_id": tmdb_id,
            "profile_path": detail.get("profile_path") or "",
            "biography": detail.get("biography") or "",
            "birthday": detail.get("birthday") or "",
            "deathday": detail.get("deathday") or "",
            "gender": detail.get("gender", 0),
            "also_known_as": json.dumps(aka, ensure_ascii=False) if aka else "[]",
            "place_of_birth": detail.get("place_of_birth") or "",
            "homepage": detail.get("homepage") or "",
            "wikidata_id": (detail.get("external_ids") or {}).get("wikidata_id"),
            "known_for_department": detail.get("known_for_department") or "",
            "popularity": detail.get("popularity"),
            "enriched_at": now,
        }

        # Store profile images
        conn.execute("DELETE FROM person_images WHERE nconst = ?", (nconst,))
        profiles = detail.get("images", {}).get("profiles", [])
        for img in profiles:
            conn.execute(
                """INSERT INTO person_images
                   (nconst, file_path, width, height, vote_average, vote_count)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    nconst,
                    img["file_path"],
                    img.get("width"),
                    img.get("height"),
                    img.get("vote_average"),
                    img.get("vote_count"),
                ),
            )

        log.info("  TMDB: photo=%s, bio=%d chars, %d images, born=%s.",
                 detail.get("profile_path", "—"),
                 len(detail.get("biography", "")),
                 len(profiles),
                 detail.get("birthday", "—"))
    elif refetch and existing and existing["tmdb_id"] is not None:
        # Re-fetch found nothing (transient failure, rate limit, ...).
        # Keep the previously-fetched good data instead of overwriting it with blanks.
        log.warning(
            "  No TMDB data found for %s on re-fetch; keeping existing enrichment.", nconst,
        )
        enrichment = dict(existing)
        enrichment["enriched_at"] = now
    else:
        log.warning("  No TMDB data found for %s.", nconst)
        enrichment = {
            "nconst": nconst,
            "tmdb_id": None,
            "profile_path": "",
            "biography": "",
            "birthday": "",
            "deathday": "",
            "gender": 0,
            "also_known_as": "[]",
            "place_of_birth": "",
            "homepage": "",
            "wikidata_id": None,
            "known_for_department": "",
            "popularity": None,
            "enriched_at": now,
        }

    # Upsert rather than INSERT OR REPLACE: person_enrichment also carries
    # Wikidata-derived columns (wd_gender, native_name, death details, ...)
    # written separately by enrich_person_wikidata. A blanket REPLACE would
    # silently null those out on every subsequent TMDB-only re-enrichment
    # since they aren't in this statement's column list.
    conn.execute(
        """INSERT INTO person_enrichment
           (nconst, tmdb_id, profile_path, biography, birthday, deathday,
            gender, also_known_as, place_of_birth, homepage,
            wikidata_id, known_for_department, popularity, enriched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(nconst) DO UPDATE SET
               tmdb_id = excluded.tmdb_id,
               profile_path = excluded.profile_path,
               biography = excluded.biography,
               birthday = excluded.birthday,
               deathday = excluded.deathday,
               gender = excluded.gender,
               also_known_as = excluded.also_known_as,
               place_of_birth = excluded.place_of_birth,
               homepage = excluded.homepage,
               wikidata_id = excluded.wikidata_id,
               known_for_department = excluded.known_for_department,
               popularity = excluded.popularity,
               enriched_at = excluded.enriched_at""",
        (
            enrichment["nconst"], enrichment["tmdb_id"],
            enrichment["profile_path"], enrichment["biography"],
            enrichment["birthday"], enrichment["deathday"],
            enrichment["gender"], enrichment["also_known_as"],
            enrichment["place_of_birth"], enrichment["homepage"],
            enrichment["wikidata_id"], enrichment["known_for_department"],
            enrichment["popularity"], enrichment["enriched_at"],
        ),
    )
    conn.commit()
    return enrichment


def _wd_first_monolingual(entity: dict, prop: str, *, prefer_lang: str = "en") -> tuple[str | None, str | None]:
    """Return (text, lang) for the first monolingualtext claim, preferring
    `prefer_lang` if present among multiple (e.g. P1449 nicknames can carry
    several language variants — confirmed live on Toshiro Mifune: Japanese,
    plus two separate English nicknames)."""
    claims = entity.get("claims", {}).get(prop, [])
    values = []
    for c in claims:
        dv = c.get("mainsnak", {}).get("datavalue", {})
        if dv.get("type") == "monolingualtext":
            v = dv.get("value", {})
            values.append((v.get("text"), v.get("language")))
    if not values:
        return None, None
    for text, lang in values:
        if lang == prefer_lang:
            return text, lang
    return values[0]


def _wd_first_string(entity: dict, prop: str) -> str | None:
    """Return the first plain-string claim value (Commons filenames,
    kana/pseudonym text, etc. can be multi-valued — we only keep one)."""
    for c in entity.get("claims", {}).get(prop, []):
        dv = c.get("mainsnak", {}).get("datavalue", {})
        if dv.get("type") == "string":
            return dv.get("value")
    return None


def _wd_full_date(entity: dict, prop: str) -> str | None:
    """Extract a full YYYY-MM-DD date from a Wikidata time claim."""
    for c in entity.get("claims", {}).get(prop, []):
        dv = c.get("mainsnak", {}).get("datavalue", {})
        if dv.get("type") == "time":
            time_val = dv.get("value", {}).get("time", "")
            if time_val:
                try:
                    return time_val[1:11]  # "+2025-10-11T00:00:00Z" -> "2025-10-11"
                except (IndexError, ValueError):
                    pass
    return None


_PERSON_RELATION_PROPS = {
    "P22": "father",
    "P25": "mother",
    "P3373": "sibling",
    "P451": "unmarried_partner",
    "P26": "spouse",
    "P40": "child",
    "P3342": "significant_person",
}

_PERSON_FACT_PROPS = {
    "P800": "notable_work",
    "P1050": "medical_condition",
    "P1303": "instrument",
}


def enrich_person_wikidata(conn: sqlite3.Connection, nconst: str, *, force: bool = False) -> bool:
    """Enrich a person with Wikidata data: citizenship, death details,
    family/personal relations, occupations, awards, and identity facts
    (native name, birth name, nickname, pseudonym, signature/photo/plaque/
    grave images, handedness).

    Requires the person to already have been enriched with TMDB (needs
    wikidata_id). Returns True if data was stored, False otherwise.
    """
    if not force:
        existing = conn.execute(
            "SELECT 1 FROM person_occupations WHERE nconst = ? LIMIT 1", (nconst,)
        ).fetchone()
        if existing:
            log.debug("Person %s already has Wikidata data, skipping.", nconst)
            return True

    row = conn.execute(
        "SELECT wikidata_id FROM person_enrichment WHERE nconst = ?", (nconst,)
    ).fetchone()
    if not row or not row["wikidata_id"]:
        log.debug("No wikidata_id for %s, skipping Wikidata enrichment.", nconst)
        return False

    wikidata_id = row["wikidata_id"]
    log.info("Wikidata enrichment for person %s (%s)", nconst, wikidata_id)

    entity = wikidata_get_entity(wikidata_id)
    if not entity:
        log.warning("  Could not fetch Wikidata entity %s", wikidata_id)
        return False

    # ── Batch-resolve every QID we'll need a label for, across all properties ──
    all_qids: set[str] = set()
    all_qids.update(_wd_get_claim_qids(entity, "P21"))
    all_qids.update(_wd_get_claim_qids(entity, "P27"))
    all_qids.update(_wd_get_claim_qids(entity, "P552"))
    all_qids.update(_wd_get_claim_qids(entity, "P1196"))
    all_qids.update(_wd_get_claim_qids(entity, "P509"))
    all_qids.update(_wd_get_claim_qids(entity, "P106"))
    for prop in _PERSON_RELATION_PROPS:
        all_qids.update(_wd_get_claim_qids(entity, prop))
    for prop in _PERSON_FACT_PROPS:
        all_qids.update(_wd_get_claim_qids(entity, prop))

    award_qids = set()
    ceremony_qids = set()
    for prop in ("P166", "P1411"):
        for claim in entity.get("claims", {}).get(prop, []):
            award_qid = claim.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id")
            if award_qid:
                award_qids.add(award_qid)
            ceremony_qid = _wd_parse_qualifier(claim, "P805")
            if ceremony_qid:
                ceremony_qids.add(ceremony_qid)
    all_qids.update(award_qids)
    all_qids.update(ceremony_qids)

    labels = wikidata_get_labels(list(all_qids)) if all_qids else {}

    # ── Flat identity columns on person_enrichment ──
    gender_qids = _wd_get_claim_qids(entity, "P21")
    wd_gender = labels.get(gender_qids[0]) if gender_qids else None
    native_name, native_name_lang = _wd_first_monolingual(entity, "P1559")
    birth_name, _ = _wd_first_monolingual(entity, "P1477")
    nickname, _ = _wd_first_monolingual(entity, "P1449", prefer_lang="en")
    handedness_qids = _wd_get_claim_qids(entity, "P552")
    handedness = labels.get(handedness_qids[0]) if handedness_qids else None

    conn.execute(
        """UPDATE person_enrichment SET
               wd_gender = ?, native_name = ?, native_name_lang = ?, birth_name = ?,
               nickname = ?, pseudonym = ?, name_in_kana = ?, wd_image_filename = ?,
               signature_filename = ?, plaque_image_filename = ?, grave_image_filename = ?,
               handedness = ?
           WHERE nconst = ?""",
        (
            wd_gender, native_name, native_name_lang, birth_name,
            nickname, _wd_first_string(entity, "P742"), _wd_first_string(entity, "P1814"),
            _wd_first_string(entity, "P18"), _wd_first_string(entity, "P109"),
            _wd_first_string(entity, "P1801"), _wd_first_string(entity, "P1442"),
            handedness, nconst,
        ),
    )

    # ── Citizenship (P27, many-to-many) ──
    conn.execute("DELETE FROM person_citizenship WHERE nconst = ?", (nconst,))
    for qid in _wd_get_claim_qids(entity, "P27"):
        conn.execute(
            "INSERT OR IGNORE INTO person_citizenship (nconst, country_qid, country_label) VALUES (?, ?, ?)",
            (nconst, qid, labels.get(qid, qid)),
        )

    # ── Death details (P570/P1196/P509) ──
    death_date = _wd_full_date(entity, "P570")
    manner_qids = _wd_get_claim_qids(entity, "P1196")
    cause_qids = _wd_get_claim_qids(entity, "P509")
    if death_date or manner_qids or cause_qids:
        manner_qid = manner_qids[0] if manner_qids else None
        cause_qid = cause_qids[0] if cause_qids else None
        conn.execute(
            """INSERT INTO person_death_details
               (nconst, death_date, manner_of_death_qid, manner_of_death_label,
                cause_of_death_qid, cause_of_death_label)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(nconst) DO UPDATE SET
                   death_date = excluded.death_date,
                   manner_of_death_qid = excluded.manner_of_death_qid,
                   manner_of_death_label = excluded.manner_of_death_label,
                   cause_of_death_qid = excluded.cause_of_death_qid,
                   cause_of_death_label = excluded.cause_of_death_label""",
            (nconst, death_date, manner_qid, labels.get(manner_qid) if manner_qid else None,
             cause_qid, labels.get(cause_qid) if cause_qid else None),
        )

    # ── Family/personal relations ──
    conn.execute("DELETE FROM person_relations WHERE nconst = ?", (nconst,))
    for prop, relation_type in _PERSON_RELATION_PROPS.items():
        for qid in _wd_get_claim_qids(entity, prop):
            related_label = labels.get(qid, qid)
            related_nconst = _match_nconst(conn, related_label)
            conn.execute(
                """INSERT OR IGNORE INTO person_relations
                   (nconst, relation_type, related_qid, related_label, related_nconst)
                   VALUES (?, ?, ?, ?, ?)""",
                (nconst, relation_type, qid, related_label, related_nconst),
            )

    # ── Occupations (P106) ──
    conn.execute("DELETE FROM person_occupations WHERE nconst = ?", (nconst,))
    for qid in _wd_get_claim_qids(entity, "P106"):
        conn.execute(
            "INSERT OR IGNORE INTO person_occupations (nconst, occupation_qid, occupation_label) VALUES (?, ?, ?)",
            (nconst, qid, labels.get(qid, qid)),
        )

    # ── Awards received / nominated (P166/P1411) ──
    awards_stored = 0
    for prop, result in (("P166", "won"), ("P1411", "nominated")):
        for claim in entity.get("claims", {}).get(prop, []):
            award_qid = claim.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id")
            if not award_qid:
                continue
            ceremony_qid = _wd_parse_qualifier(claim, "P805")
            year = _wd_parse_qualifier(claim, "P585")
            conn.execute(
                """INSERT OR IGNORE INTO person_awards
                   (nconst, award_qid, award_label, result, ceremony_qid, ceremony_label, year)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (nconst, award_qid, labels.get(award_qid, award_qid), result,
                 ceremony_qid, labels.get(ceremony_qid) if ceremony_qid else None, year),
            )
            awards_stored += 1

    # ── Niche facts: notable work, medical condition, instrument ──
    conn.execute("DELETE FROM person_wikidata_facts WHERE nconst = ?", (nconst,))
    for prop, fact_type in _PERSON_FACT_PROPS.items():
        for qid in _wd_get_claim_qids(entity, prop):
            conn.execute(
                """INSERT OR IGNORE INTO person_wikidata_facts
                   (nconst, fact_type, value_qid, value_label) VALUES (?, ?, ?, ?)""",
                (nconst, fact_type, qid, labels.get(qid, qid)),
            )

    conn.commit()
    log.info("  Wikidata: %d relations, %d occupations, %d awards stored.",
              sum(len(_wd_get_claim_qids(entity, p)) for p in _PERSON_RELATION_PROPS),
              len(_wd_get_claim_qids(entity, "P106")), awards_stored)
    return True


def _match_nconst(conn: sqlite3.Connection, name: str | None) -> str | None:
    """Best-effort exact-name match against our own persons table (many
    Wikidata relatives never have their own IMDb/nconst entry)."""
    if not name:
        return None
    row = conn.execute(
        "SELECT nconst FROM persons WHERE primaryName = ? LIMIT 1", (name,)
    ).fetchone()
    return row["nconst"] if row else None


def complete_person_filmography(conn: sqlite3.Connection, nconst: str) -> int:
    """Fill missing filmography relationships using TMDB movie credits.

    For a person who is already enriched (has a TMDB ID), fetch their
    movie credits from TMDB and record any title this person doesn't
    already have a relationship for — via EITHER `principals` (IMDb
    canonical) or `title_supplemental_credits` (previously recorded
    supplemental facts) — as a new supplemental-credit row. Returns the
    number of new supplemental rows added.

    Part 2 Repair R3-1: this function used to INSERT directly into
    `principals`, the IMDb-canonical table — 203 rows across 201 titles
    and 11 people were confirmed live to have entered the database this
    way. `principals` is IMDb-source-only; this function now writes only
    to `title_supplemental_credits`, preserving TMDB's own source-native
    metadata (movie id, credit id when present, cast billing order, raw
    crew job text) instead of discarding it, as the old code did.

    Does NOT commit — the caller owns the transaction, so a caller that
    also needs to update `person_enrichment.filmography_completed` (or
    anything else) in the same logical operation can do so atomically
    rather than in two separate, potentially inconsistent commits.

    Preserves the current one-selected-credit-per-TMDB-movie selection
    behavior unchanged (not a filmography-selection redesign) — this
    batch is about where the result is stored and what provenance it
    carries, not about broadening what gets selected.
    """
    # Get TMDB ID from enrichment
    row = conn.execute(
        "SELECT tmdb_id FROM person_enrichment WHERE nconst = ?", (nconst,)
    ).fetchone()
    if not row or not row["tmdb_id"]:
        log.warning("Person %s not enriched or no TMDB ID — cannot complete filmography.", nconst)
        return 0

    tmdb_id = row["tmdb_id"]
    log.info("Completing filmography for %s (TMDB %d)…", nconst, tmdb_id)

    # Fetch person detail with movie_credits
    detail = tmdb_person_detail(tmdb_id)
    if not detail:
        log.warning("Could not fetch TMDB person detail for %s.", nconst)
        return 0

    credits = detail.get("movie_credits", {})
    cast_credits = credits.get("cast", [])
    crew_credits = credits.get("crew", [])

    # Build a map of TMDB movie ID → selected credit info, preserving
    # TMDB's own source-native fields instead of discarding them.
    tmdb_movies = {}
    for c in cast_credits:
        tmdb_mid = c.get("id")
        if tmdb_mid and not c.get("adult"):
            tmdb_movies[tmdb_mid] = {
                "category": "actor",
                "job": None,  # cast credits carry no separate job in TMDB's model
                "characters": json.dumps([c["character"]]) if c.get("character") else None,
                "source_credit_id": c.get("credit_id"),
                "source_order": c.get("order"),
            }
    for c in crew_credits:
        tmdb_mid = c.get("id")
        if tmdb_mid and not c.get("adult"):
            raw_job = c.get("job") or ""
            job_lower = raw_job.lower()
            if job_lower in ("director", "writer", "producer", "executive producer"):
                cat = "director" if job_lower == "director" else (
                    "writer" if job_lower == "writer" else "producer"
                )
                if tmdb_mid not in tmdb_movies:
                    tmdb_movies[tmdb_mid] = {
                        "category": cat,
                        "job": raw_job,  # preserve TMDB's raw job text even
                                         # though category is normalized —
                                         # e.g. "Executive Producer" survives
                                         # here despite category='producer'
                        "characters": None,
                        "source_credit_id": c.get("credit_id"),
                        "source_order": None,  # crew credits carry no billing order in TMDB's model
                    }

    if not tmdb_movies:
        log.info("No TMDB movie credits found for %s.", nconst)
        return 0

    log.info("  TMDB reports %d movie credits for %s.", len(tmdb_movies), nconst)

    # Step 1: Check which TMDB IDs we already have mapped via title_enrichment
    tmdb_to_tconst = {}
    tmdb_ids_list = list(tmdb_movies.keys())
    for i in range(0, len(tmdb_ids_list), 500):
        batch = tmdb_ids_list[i:i+500]
        placeholders = ",".join("?" * len(batch))
        rows = conn.execute(
            f"SELECT tmdb_id, tconst FROM title_enrichment WHERE tmdb_id IN ({placeholders})",
            batch,
        ).fetchall()
        for r in rows:
            tmdb_to_tconst[r["tmdb_id"]] = r["tconst"]

    # Step 2: For unmapped TMDB IDs, call TMDB external_ids to get IMDb tconst
    unmapped = [mid for mid in tmdb_ids_list if mid not in tmdb_to_tconst]
    log.info("  %d/%d already mapped, %d need TMDB external_ids lookup.",
             len(tmdb_to_tconst), len(tmdb_movies), len(unmapped))

    for mid in unmapped:
        ext = tmdb_movie_external_ids(mid)
        if ext and ext.get("imdb_id"):
            imdb_id = ext["imdb_id"]
            # Verify it exists in our titles table
            exists = conn.execute(
                "SELECT tconst FROM titles WHERE tconst = ?", (imdb_id,)
            ).fetchone()
            if exists:
                tmdb_to_tconst[mid] = imdb_id

    # Step 3: Insert supplemental credits for titles this person doesn't
    # already have a relationship for — checking BOTH principals (IMDb
    # canonical) and title_supplemental_credits (previously recorded
    # supplemental facts), so this never re-supplements a title already
    # represented for this person either way. This intentionally
    # preserves the pre-R3-1 practical behavior of "one relationship per
    # person/title" rather than broadening it into multi-category
    # supplementation — see the function docstring.
    existing_tconsts = set()
    for r in conn.execute(
        "SELECT tconst FROM principals WHERE nconst = ?", (nconst,)
    ).fetchall():
        existing_tconsts.add(r["tconst"])
    for r in conn.execute(
        "SELECT tconst FROM title_supplemental_credits WHERE nconst = ?", (nconst,)
    ).fetchall():
        existing_tconsts.add(r["tconst"])

    recorded_at = datetime.now(timezone.utc).isoformat()
    added = 0
    for tmdb_mid, credit in tmdb_movies.items():
        tconst = tmdb_to_tconst.get(tmdb_mid)
        if not tconst or tconst in existing_tconsts:
            continue

        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst, nconst, category, job, characters,
                source, source_title_id, source_credit_id, source_order,
                origin, recorded_at)
               VALUES (?, ?, ?, ?, ?, 'tmdb', ?, ?, ?, ?, ?)""",
            (
                tconst, nconst, credit["category"], credit["job"], credit["characters"],
                str(tmdb_mid), credit["source_credit_id"], credit["source_order"],
                "person_filmography_completion", recorded_at,
            ),
        )
        existing_tconsts.add(tconst)
        added += 1
        log.debug("  + %s (%s) → %s", tconst, credit["category"],
                  credit.get("characters", "—"))

    log.info("  Added %d new supplemental credit(s) for %s.", added, nconst)
    return added


# ── Genre mapping ──────────────────────────────────────────

# TMDB genre ID → name mapping (movie + TV)
#
# 10770 ("TV Movie") and Wikidata Q506240 ("television film") are
# deliberately excluded (R4-2C.3A.3C closure): both are release-format
# information, not content genre, and 10770 alone already duplicates
# titles.titleType for 122 of 131 titles that would otherwise carry it.
# Raw source data is unaffected — title_enrichment.tmdb_genres and
# title_wikidata_genres still record "TV Movie" verbatim when a
# provider reports it; only the derived effective title_genres
# projection stops materializing it as a facet.
_TMDB_GENRE_MAP = {
    # Movie genres
    28: "Action",
    12: "Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    14: "Fantasy",
    36: "History",
    27: "Horror",
    10402: "Music",
    9648: "Mystery",
    10749: "Romance",
    878: "Science Fiction",
    53: "Thriller",
    10752: "War",
    37: "Western",
    # TV-only genres. Truly compound labels map to a tuple of canonical
    # names instead of inventing a combined bucket (e.g. "Action & Adventure"
    # sets both the Action and Adventure dimensions).
    10759: ("Action", "Adventure"),
    10762: "Kids",
    10763: "News",
    10764: "Reality",
    10765: ("Science Fiction", "Fantasy"),
    10766: "Soap",
    10767: "Talk",
    10768: ("War", "Political"),
}

# Wikidata genre QID → canonical name
# Verified against Wikidata SPARQL (965 film genres, Feb 2026).
# Only film-relevant genres are included; sub-genres map to the closest
# canonical name used by IMDb/TMDB where practical.
_WD_GENRE_MAP = {
    # ── Core genres (direct IMDb/TMDB equivalents) ──────────
    "Q188473":   "Action",              # action film
    "Q319221":   "Adventure",           # adventure film
    "Q202866":   "Animation",           # animated film
    "Q157443":   "Comedy",              # comedy film
    "Q959790":   "Crime",               # crime film
    "Q93204":    "Documentary",         # documentary film
    "Q130232":   "Drama",               # drama film
    "Q1361932":  "Family",              # family film
    "Q157394":   "Fantasy",             # fantasy film
    "Q17013749": "History",             # historical film
    "Q200092":   "Horror",              # horror film
    "Q842256":   "Musical",             # musical film
    "Q1200678":  "Mystery",             # mystery film
    "Q1054574":  "Romance",             # romance film
    "Q471839":   "Science Fiction",     # science fiction film
    "Q2484376":  "Thriller",            # thriller film
    "Q369747":   "War",                 # war film
    "Q172980":   "Western",             # Western film
    "Q645928":   "Biography",           # biographical film
    "Q185867":   "Film Noir",           # film noir
    "Q1339864":  "Sports",              # sport film
    "Q24862":    "Short",               # short film
    "Q596138":   "Educational",         # educational film
    "Q622812":   "Talk Show",           # talk show
    # ── Broader Wikidata items sometimes used as P136 ───────
    "Q11425":    "Animation",           # animation (general)
    "Q29168811": "Animation",           # animated feature film
    "Q17517379": "Animation",           # animated short film
    "Q28968258": "Animation",           # computer-animated film
    "Q17175676": "Animation",           # animated cartoon
    "Q4765076":  ("Documentary", "Animation"),         # animated documentary
    "Q24925":    "Science Fiction",     # science fiction (general)
    "Q132311":   "Fantasy",             # fantasy (general)
    "Q25372":    "Drama",               # drama (general)
    "Q40831":    "Comedy",              # comedy (general)
    "Q83267":    "Crime",               # crime (general)
    "Q182015":   "Thriller",            # thriller (general)
    "Q309":      "History",             # history (general)
    "Q4164344":  "Documentary",         # documentary (general)
    "Q2743":     "Musical",             # musical (general)
    "Q638":      "Music",               # music (general)
    "Q349":      "Sports",              # sport (general)
    "Q36279":    "Biography",           # biography (general)
    # ── Sub-genres → nearest canonical parent ───────────────
    # Action sub-genres
    "Q78461348": ("Action", "Adventure"),              # action-adventure film
    "Q2678111":  ("Action", "Comedy"),  # action comedy film
    "Q3990883":  ("Action", "Thriller"), # action thriller
    "Q622310":   "Action",              # heroic bloodshed
    "Q845641":   "Action",              # Hong Kong action cinema
    "Q20656232": ("Action", "Science Fiction"),              # science fiction action film
    # Adventure sub-genres
    "Q222639":   "Adventure",           # swashbuckler film
    "Q2096633":  "Adventure",           # pirate film
    "Q22982906": "Adventure",           # treasure hunt film
    # Animation sub-genres
    "Q1107":     "Animation",           # anime
    "Q20650540": "Animation",           # anime film
    "Q184781":   "Animation",           # traditional animation
    "Q18089587": "Animation",           # stop-motion animated film
    "Q1401416":  "Animation",           # computer animation
    # Comedy sub-genres
    "Q5778924":  "Dark Comedy",         # black comedy film
    "Q860626":   ("Romance", "Comedy"), # romantic comedy
    "Q248583":   "Comedy",              # screwball comedy film
    "Q624771":   "Comedy",              # slapstick
    "Q17112331": "Comedy",              # slapstick film
    "Q193979":   "Comedy",              # farce
    "Q222926":   "Comedy",              # comedy of manners
    "Q2991535":  "Comedy",              # comedy of intrigue
    "Q5151497":  "Comedy",              # comedy of remarriage
    "Q15804095": "Comedy",              # culture clash comedy
    "Q3745400":  "Comedy",              # comical film
    "Q170539":   "Comedy",              # parody
    "Q622548":   "Comedy",              # parody film
    "Q459435":   "Comedy",              # mockumentary
    "Q2991560":  "Comedy",              # sex comedy
    "Q95952108": "Comedy",              # social comedy film
    "Q761469":   ("Comedy", "Science Fiction"),              # science fiction comedy
    "Q1637212":  ("Comedy", "Fantasy"),              # fantasy comedy
    "Q1548170":  ("Comedy", "Musical"),              # musical comedy
    "Q95440291": ("Comedy", "Fantasy"),              # fantasy comedy film
    "Q118612349":("Romance", "Comedy"), # romantic comedy film
    "Q1033640":  ("Romance", "Comedy"), # love comedy
    # Crime sub-genres
    "Q1788980":  ("Crime", "Comedy"),               # crime comedy film
    "Q113485322":("Crime", "Drama"),               # crime drama film
    "Q19367312": ("Crime", "Thriller"),               # crime thriller film
    "Q65966627": ("Crime", "Thriller"),               # crime thriller
    "Q7444356":  "Crime",               # gangster film
    "Q33130924": "Crime",               # mafia film
    "Q496523":   "Heist",               # heist film
    "Q25533274": "Crime",               # detective film
    "Q1494434":  "Crime",               # whodunit
    "Q2321734":  "Crime",               # police procedural
    "Q2101714":  "Crime",               # police film
    "Q109733630":"Crime",               # police procedural film
    "Q9259710":  ("Crime", "Documentary"),               # crime documentary
    "Q3907193":  "Crime",               # polar
    "Q1740789":  "Crime",               # poliziotteschi
    "Q5035283":  "Heist",               # caper story
    # Documentary sub-genres
    "Q622370":   "Documentary",         # docudrama
    "Q472637":   "Documentary",         # docufiction
    "Q1323308":  "Documentary",         # direct cinema
    "Q1092621":  "Documentary",         # cinéma vérité
    "Q735478":   "Documentary",         # newsreel
    "Q1760864":  "Documentary",         # nature documentary
    "Q110593123":"Documentary",         # music documentary film
    "Q116512806":("Documentary", "History"),         # historical documentary film
    "Q338632":   "Documentary",         # docu-soap
    "Q124425556":"Documentary",         # sports documentary
    "Q121742706":"Documentary",         # short documentary film
    "Q2670855":  "Documentary",         # travel documentary
    "Q430525":   "Documentary",         # concert film
    # Drama sub-genres
    "Q104559206":("Drama", "Biography"),               # biographical drama film
    "Q113930130":"Drama",               # biographical sports film
    "Q65224847": ("Drama", "Family"),               # family drama film
    "Q116514801":("Drama", "History"),               # historical drama film
    "Q542475":   "Drama",               # period drama film
    "Q116513497":"Drama",               # period film
    "Q643873":   "Drama",               # legal drama
    "Q1786567":  "Drama",               # medical drama
    "Q135332722":"Drama",               # medical drama film
    "Q1919632":  "Drama",               # melodrama
    "Q2305470":  "Drama",               # social drama
    "Q7551315":  "Drama",               # social problem film
    "Q7551110":  "Drama",               # social film
    "Q108102008":"Drama",               # psychological drama
    "Q63214877": "Drama",               # psychological drama film
    "Q3038946":  ("Drama", "Romance"),               # romantic drama
    "Q117536422":("Drama", "Romance"),               # romantic drama film
    "Q5814190":  "Drama",               # rural drama
    "Q5290180":  "Drama",               # domestic drama
    "Q102430127":"Drama",               # coming-of-age drama
    "Q859369":   ("Drama", "Comedy"),               # comedy drama
    "Q7168625":  ("Drama", "History"),               # historical drama
    "Q116456802":("Drama", "War"),               # war drama
    "Q117830868":"Drama",               # sports drama
    "Q7210294":  "Drama",               # political drama
    "Q29621749": ("Drama", "Family"),               # family drama
    "Q110024700":("Drama", "Fantasy"),               # fantasy drama
    "Q108528969":"Drama",               # space drama
    "Q123777276":("Drama", "Musical"),               # musical drama
    # Fantasy sub-genres
    "Q129558045":"Fantasy",             # fantasy epic film
    "Q5855976":  ("Fantasy", "Horror"),             # horror fantasy film
    "Q1128592":  "Fantasy",             # contemporary fantasy
    "Q326439":   "Fantasy",             # high fantasy
    "Q794912":   "Fantasy",             # dark fantasy
    "Q3332709":  "Fantasy",             # medieval fantasy
    "Q603291":   ("Fantasy", "History"),             # historical fantasy
    "Q930383":   ("Fantasy", "Romance"),             # romantic fantasy
    "Q1080374":  "Fantasy",             # science fantasy
    "Q1188977":  "Fantasy",             # urban fantasy
    "Q1999690":  "Fantasy",             # sword and sorcery
    "Q130130466":"Fantasy",             # sword and sorcery film
    # History sub-genres
    "Q3327002":  "History",             # medieval film
    "Q576131":   "History",             # classical antiquity film
    "Q10654943": "History",             # knight film
    "Q28192631": "History",             # Romanian historical film
    "Q1196408":  "History",             # historical fiction
    # Horror sub-genres
    "Q108466999":("Horror", "Comedy"),              # comedy horror film
    "Q224700":   ("Horror", "Comedy"),              # comedy horror
    "Q853630":   "Slasher",             # slasher film
    "Q1538137":  "Horror",              # gore
    "Q909586":   "Horror",              # splatter film
    "Q102260466":"Horror",              # body horror film
    "Q3641550":  "Horror",              # body horror
    "Q109628205":"Horror",              # found footage horror
    "Q114413232":"Horror",              # gothic horror film
    "Q5769663":  "Horror",              # gothic film
    "Q43911809": "Horror",              # supernatural horror film
    "Q106095290":"Horror",              # supernatural horror
    "Q109628222":"Horror",              # cosmic horror film
    "Q105809369":"Horror",              # cosmic horror
    "Q604725":   "Horror",              # psychological horror
    "Q109629396":"Horror",              # psychological horror film
    "Q104902646":"Horror",              # folk horror film
    "Q118141790":"Horror",              # folk horror
    "Q1696148":  "Horror",              # animal horror film
    "Q2584671":  "Horror",              # Japanese horror
    "Q2973154":  "Horror",              # Asian horror film
    "Q2137852":  "Horror",              # vampire film
    "Q5258881":  "Horror",              # werewolf film
    "Q3072049":  "Horror",              # zombie film
    "Q1747837":  ("Horror", "Comedy"),              # zombie comedy
    "Q10663882": ("Horror", "Science Fiction"),              # science fiction horror film
    "Q2448865":  "Horror",              # Lovecraftian horror
    "Q12049743": ("Horror", "Romance"),              # romantic horror film
    "Q109653432":"Horror",              # haunted house film (not in SPARQL but common)
    "Q112078206":"Horror",              # analog horror
    "Q116495775":"Horror",              # digital horror film
    "Q31888058": "Horror",              # ghost film
    "Q1332055":  "Horror",              # giallo
    "Q92162007": "Horror",              # erotic horror
    "Q85805416": "Horror",              # techno-horror
    # Musical / Music sub-genres
    "Q643684":   "Musical",             # jukebox musical
    "Q3868655":  "Musical",             # musicarello
    "Q126678330":"Musical",             # aqua-musical
    "Q4839755":  "Musical",             # backstage musical
    "Q109733358":"Music",               # music-themed film
    "Q1800833":  "Music",               # rockumentary
    # Mystery sub-genres
    "Q6585139":  "Mystery",             # mystery fiction
    "Q1141200":  "Mystery",             # locked room mystery
    "Q1093312":  ("Mystery", "History"),             # historical mystery
    "Q127339487":"Mystery",             # murder mystery
    # Romance sub-genres
    "Q25230421": ("Romance", "Horror"),             # Gothic romance film
    "Q738473":   "Romance",             # romance (general)
    # Science Fiction sub-genres
    "Q468478":   "Science Fiction",     # space opera
    "Q66914288": "Science Fiction",     # space adventure film
    "Q174526":   "Science Fiction",     # cyberpunk
    "Q1341831":  "Science Fiction",     # postcyberpunk
    "Q725757":   "Science Fiction",     # hard science fiction
    "Q904447":   "Science Fiction",     # military science fiction
    "Q944250":   "Science Fiction",     # social science fiction
    "Q4686573":  ("Science Fiction", "Adventure"),     # adventure science fiction
    "Q2630193":  "Science Fiction",     # planetary romance
    "Q20443008": "Science Fiction",     # dystopian film
    "Q15062348": "Science Fiction",     # dystopian fiction
    "Q197949":   "Science Fiction",     # post-apocalyptic fiction
    "Q1341051":  "Science Fiction",     # post-apocalyptic film
    "Q223685":   "Science Fiction",     # steampunk
    "Q63860397": "Science Fiction",     # steampunk film
    "Q2376899":  "Science Fiction",     # dieselpunk
    "Q858784":   "Science Fiction",     # mecha
    "Q1894374":  "Science Fiction",     # tech noir
    "Q116778237":"Science Fiction",     # tech-noir film
    "Q104765957":"Science Fiction",     # time-travel film
    "Q182154":   "Science Fiction",     # time travel
    # Thriller sub-genres
    "Q590103":   "Thriller",            # psychological thriller
    "Q109733304":"Thriller",            # psychological thriller film
    "Q622291":   "Thriller",            # political thriller
    "Q109733333":"Thriller",            # political thriller film
    "Q2490520":  "Thriller",            # legal thriller
    "Q580850":   "Thriller",            # techno-thriller
    "Q1864294":  "Thriller",            # financial thriller
    "Q3990887":  "Thriller",            # medical thriller
    "Q2928728":  "Thriller",            # business thriller
    "Q2439025":  "Thriller",            # erotic thriller
    "Q109733294":"Thriller",            # erotic thriller film
    "Q123517983":"Thriller",            # domestic thriller
    "Q38608778": "Thriller",            # social thriller film
    "Q16950433": ("Thriller", "Comedy"),            # comedy thriller
    "Q11304653": "Thriller",            # suspense film
    "Q7362831":  ("Thriller", "Romance"),            # romantic thriller
    "Q107397740":"Thriller",            # supernatural thriller
    # War sub-genres
    "Q4774498":  "War",                 # anti-war film
    "Q23056577": "War",                 # military comedy film
    "Q11894225": "War",                 # military farce film
    "Q21803247": "War",                 # military fiction
    "Q1615638":  "War",                 # submarine film
    "Q3442060":  "War",                 # partisan film
    # Western sub-genres
    "Q212781":   "Western",             # Spaghetti Western
    "Q491158":   "Western",             # Revisionist Western
    "Q268854":   "Western",             # Red Western
    "Q4674071":  "Western",             # acid Western
    "Q78528852": "Western",             # contemporary Western film
    "Q4836991":  "Western",             # B western
    "Q7433678":  ("Western", "Science Fiction"),             # science fiction Western
    "Q4235011":  "Western",             # space Western
    "Q135246202":"Western",             # space Western film
    "Q775169":   "Western",             # Weird West
    "Q108280930":("Western", "Horror"),             # horror western
    "Q1278107":  "Western",             # Eastern
    "Q1504407":  "Western",             # Late Western
    # ── Distinct sub-genres (kept as own canonical name) ────
    "Q1535153":  "Superhero",           # superhero film
    "Q2297927":  "Spy",                 # spy film
    "Q133857225":"Spy",                 # spy comedy film
    "Q846544":   "Disaster",            # disaster film
    "Q102429885":"Coming-of-Age",       # coming-of-age film
    "Q1146335":  "Teen",               # teen film
    "Q127739154":"Teen",               # teen drama film
    "Q127738900":"Teen",               # teen horror film
    "Q2143665":  "Children's",          # children's film
    "Q652256":   "Epic",                # epic film
    "Q599558":   "Erotic",              # erotic film
    "Q116456830":"Erotic",              # erotic drama film
    "Q185529":   "Erotic",              # pornographic film
    "Q790192":   "Experimental",        # experimental film
    "Q1135802":  "Art Film",            # art film
    "Q459290":   "Independent",         # independent film
    "Q663106":   "Buddy Film",          # buddy film
    "Q4984974":  "Buddy Film",          # buddy cop film
    "Q628165":   "Road Movie",          # road movie
    "Q1033891":  "Martial Arts",        # martial arts film
    "Q3072042":  "Martial Arts",        # kung fu film
    "Q121094324":"Martial Arts",        # martial arts comedy film
    "Q964061":   "Martial Arts",        # Wire fu
    "Q169672":   "Martial Arts",        # samurai cinema
    "Q754803":   "Martial Arts",        # wuxia
    "Q15858553": "Martial Arts",        # wuxia film
    "Q629917":   "Martial Arts",        # Jidaigeki
    "Q1065444":  "Kaiju",               # kaiju
    "Q1342372":  "Monster",             # monster film
    "Q2642760":  "Vigilante",           # vigilante film
    "Q586250":   "Prison",              # prison film
    "Q3634883":  "Supernatural",        # supernatural film
    "Q80837":    "Supernatural",        # supernatural (general)
    "Q7644030":  "Supernatural",        # supernatural fiction
    "Q336144":   "Anthology",           # anthology film
    "Q1067324":  "Exploitation",        # exploitation film
    "Q883179":   "Exploitation",        # blaxploitation film
    "Q535518":   "Exploitation",        # Nazi exploitation
    "Q2292320":  "Exploitation",        # sexploitation film
    "Q1474387":  "Exploitation",        # mondo film
    "Q638364":   "Exploitation",        # midnight movie
    "Q1935609":  "Propaganda",          # propaganda film
    "Q3272147":  "Found Footage",       # found footage
    "Q1941707":  "Mockbuster",          # mockbuster
    "Q2254193":  "Revenge",             # rape and revenge film
    "Q15898171": "Survival",            # survival film
    "Q28026639": "Holiday",             # Christmas film
    "Q116918819":"Holiday",             # Halloween film
    "Q110593120":"Holiday",             # holiday-themed film
    "Q2973201":  "Political",           # political film
    "Q9259727":  "Religious",           # religious film
    "Q115122793":"Religious",           # Christian film
    "Q20442589": "LGBTQ+",             # LGBT-related film
    "Q105320349":"LGBTQ+",             # gay-related film
    "Q110876331":"LGBTQ+",             # lesbian-related film
    "Q104097073":"LGBTQ+",             # transgender film
    "Q103888910":"LGBTQ+",             # intersex film
    "Q128149892":"LGBTQ+",             # queer film
    "Q2724311":  "LGBTQ+",             # new queer cinema
    "Q223770":   "B Movie",             # B movie
    "Q1117103":  "B Movie",             # Z movie
    "Q226730":   "Silent Film",         # silent film
    "Q20667187": "Silent Film",         # silent short film
    "Q731194":   "Crime",               # yakuza film
    "Q895583":   "Sports",              # boxing film
    "Q3076696":  "Sports",              # association football film
    "Q111278985":"Sports",              # American football film
    "Q111279477":"Sports",              # athletics film
    "Q108212954":"Sports",              # ice hockey film
    "Q108258724":"Sports",              # bandy film
    "Q2281511":  "Sports",              # spokon
    "Q2075808":  "Romance",             # chick flick
    "Q47009776": "Science Fiction",     # apocalyptic film
    "Q819652":   "Adventure",           # mountain film
    "Q2002987":  "Art Film",            # Novo Cinema
    "Q1352102":  "Art Film",            # Free Cinema
    "Q193541":   "Art Film",            # French New Wave
    "Q13209138": "Art Film",            # auteur film
    "Q858436":   "Art Film",            # neorealism
    "Q1108032":  "Independent",         # mumblecore
    "Q3786423":  "Horror",              # home invasion
    "Q798555":   "Horror",              # backwoods film
    "Q5032666":  "Horror",              # cannibal boom
    "Q1723850":  "Horror",              # cannibal film
    "Q7256286":  "Horror",              # psycho-biddy
    "Q882006":   "Drama",               # rubble film
    "Q304538":   "Drama",               # Heimatfilm
    "Q2096046":  "Documentary",         # city symphony film
    "Q457832":   "Comedy",              # stoner film
    "Q2331945":  "Comedy",              # high school comedy
    "Q18355406": "Horror",              # Satanic film
    "Q1194365":  "Erotic",              # pink film
    "Q2000136":  "Erotic",              # softcore pornography
    "Q1476435":  "Erotic",              # Golden Age of Porn
    "Q10475300": "Animation",           # puppet film
    "Q7189589":  "Comedy",              # physical comedy
    "Q37450532": "Drama",               # Drame
    "Q3648909":  "Documentary",         # popular science film
    "Q6804274":  "Western",             # Australian Western
    "Q116771830":"Western",             # Goulash Western
    "Q116771781":"Western",             # Eurowestern
    # ── Full Wikidata film-genre taxonomy sweep ─────────────
    # Cross-referenced against the authoritative SPARQL query for every
    # Wikidata item that is (a subclass of) "film genre" (Q201658) —
    # 687 QIDs total. These 193 are the ones with an honest single- or
    # multi-genre canonical match. The remaining ~250 (national film
    # industries like Bollywood/Kannywood, production-format descriptors
    # like "student film"/"home movie", art movements without a clear
    # genre signal) are deliberately left unmapped rather than forced
    # into a misleading bucket — origin_country already covers the
    # national-industry case, and format isn't genre.
    "Q129505087":   'Action',  # B-action
    "Q129505165":   'Action',  # action epic film
    "Q4797626":     'Action',  # arthouse action film
    "Q20970492":    'Action',  # car-chase film
    "Q16538713":    'Action',  # chase film
    "Q129557109":   'Action',  # one-person army action film
    "Q3461143":     'Adult',  # BDSM-themed film
    "Q84041":       'Adult',  # Bavarian porn
    "Q128151033":   'Adult',  # LGBT erotic film
    "Q123851043":   'Adult',  # LGBTQ pornographic film
    "Q123011518":   'Adult',  # Malayalam softcore pornography
    "Q114051112":   'Adult',  # POV pornographic film
    "Q4047254":     'Adult',  # Pornochanchada
    "Q140380310":   'Adult',  # bisexual pornographic film
    "Q4930081":     'Adult',  # blue film
    "Q128145862":   'Adult',  # gay erotic film
    "Q128145358":   'Adult',  # gay pornographic film
    "Q125719481":   'Adult',  # lesbian pornographic film
    "Q81746082":    'Adult',  # nudie-cutie
    "Q125454281":   'Adult',  # porn misery
    "Q16254232":    'Adult',  # pornographic parody film
    "Q128155184":   'Adult',  # queer erotic film
    "Q128150456":   'Adult',  # queer porn film
    "Q2275499":     'Adult',  # sex film
    "Q2145099":     'Adult',  # sex report film
    "Q20649407":    'Adult',  # stag film
    "Q129505324":   'Adventure',  # desert adventure film
    "Q129505563":   'Adventure',  # dinosaur adventure film
    "Q135437558":   'Adventure',  # jungle adventure film
    "Q129505825":   'Adventure',  # mountain adventure film
    "Q22981906":    'Adventure',  # treasure hunt film
    "Q136465905":   'Animation',  # Chinese animated film
    "Q136466138":   'Animation',  # South Korean animated film
    "Q13377551":    'Animation',  # Soviet animated film
    "Q332564":      'Animation',  # abstract animation film
    "Q138831212":   'Animation',  # adult animated film
    "Q85632254":    'Animation',  # animated film with LGBT character(s)
    "Q108179271":   'Animation',  # arthouse animation
    "Q849666":      'Animation',  # brickfilm
    "Q4373044":     ('Animation', 'Adult'),  # cartoon pornography
    "Q18089617":    'Animation',  # clay animation film
    "Q124242658":   'Animation',  # drawn-on-film animated film
    "Q124745294":   'Animation',  # isekai anime film
    "Q25110269":    'Animation',  # live-action/animated film
    "Q863402":      'Animation',  # machinima
    "Q116771444":   'Animation',  # paint-on-glass animation film
    "Q25405194":    'Animation',  # puppetoon animated film
    "Q20089346":    ('Animation', 'Science Fiction'),  # science fiction animation
    "Q103925569":   ('Animation', 'Science Fiction'),  # science fiction anime
    "Q28968511":    'Animation',  # traditionally animated film
    "Q83646243":    'Animation',  # western animation
    "Q19952560":    'Comedy',  # American comedy film
    "Q4971312":     'Comedy',  # British comedy film
    "Q120205248":   'Comedy',  # Comedia picaresca
    "Q18331260":    'Comedy',  # French comedy film
    "Q5769572":     ('Comedy', 'Adult'),  # Mexican sex comedy
    "Q105813043":   'Comedy',  # Portuguese comedy film
    "Q116680333":   'Comedy',  # absurdist comedy film
    "Q3072035":     'Comedy',  # barracks comedy film
    "Q129505924":   'Comedy',  # body swap comedy
    "Q18398246":    'Comedy',  # bromantic comedy
    "Q21572790":    'Comedy',  # comedia ranchera
    "Q56296585":    'Comedy',  # comedy of error
    "Q10505214":    ('Comedy', 'Adult'),  # comedy porn film
    "Q6729489":     ('Comedy', 'Crime'),  # mafia comedy film
    "Q135301237":   'Comedy',  # raunchy comedy film
    "Q138603203":   'Comedy',  # satirical film
    "Q3745430":     'Comedy',  # satirical film or television program
    "Q7514732":     'Comedy',  # silent comedy
    "Q131208975":   'Comedy',  # street comedy
    "Q127738803":   'Comedy',  # teen comedy film
    "Q5578091":     'Crime',  # Gokudō
    "Q2273331":     'Crime',  # serial killer film
    "Q124391280":   'Documentary',  # Danish sex documentary film
    "Q137682494":   'Documentary',  # LGBTQ+ documentary film
    "Q116763393":   'Documentary',  # animals documentary
    "Q21028464":    'Documentary',  # ecological documentary
    "Q116777134":   'Documentary',  # environmental documentary
    "Q11356864":    'Documentary',  # essay film
    "Q1371394":     'Documentary',  # ethnographic film
    "Q140045034":   'Documentary',  # food documentary film
    "Q140045038":   'Documentary',  # political documentary film
    "Q8812380":     'Documentary',  # pseudo-documentary
    "Q116777250":   'Documentary',  # science documentary
    "Q4461646":     'Documentary',  # travelogue
    "Q138036418":   'Documentary',  # youth documentary
    "Q2665147":     'Experimental',  # French avant-garde cinema
    "Q3677211":     'Experimental',  # German avant-garde cinema
    "Q107324856":   'Experimental',  # Modernist film
    "Q3677207":     'Experimental',  # Russian avant-garde cinema
    "Q3677205":     'Experimental',  # avant-garde silent film
    "Q17093751":    'Experimental',  # non-narrative film
    "Q2973217":     'Experimental',  # structural film
    "Q1190502":     'Experimental',  # surrealist film
    "Q2007999":     'Experimental',  # underground film
    "Q682010":      'Experimental',  # video art
    "Q580013":      'Exploitation',  # Bruceploitation
    "Q5872891":     'Exploitation',  # Hixploitation
    "Q112483357":   'Exploitation',  # Kongsploitation
    "Q4044177":     'Exploitation',  # Mexploitation
    "Q7116678":     'Exploitation',  # Ozploitation film
    "Q1412580":     'Exploitation',  # Pinky Violence
    "Q66425231":    'Exploitation',  # Redsploitation
    "Q1092361":     'Exploitation',  # Turksploitation
    "Q5768328":     'Exploitation',  # hippie exploitation film
    "Q1550219":     'Exploitation',  # mo lei tau
    "Q96405489":    'Exploitation',  # sharksploitation
    "Q24905792":    'Exploitation',  # vansploitation
    "Q11857634":    'Fantasy',  # animal fantasy
    "Q1957385":     'Fantasy',  # cinematic fairy tale
    "Q133454450":   'Fantasy',  # fantastique film
    "Q30897106":    'Fantasy',  # phantasmagoria
    "Q3492614":     'Fantasy',  # space fantasy
    "Q137392233":   'Fantasy',  # teen fantasy film
    "Q116497340":   'Film Noir',  # Nordic noir film
    "Q114729802":   'Film Noir',  # Welsh noir film
    "Q122942591":   ('Film Noir', 'Horror'),  # horror noir
    "Q2421031":     'Film Noir',  # neo-noir
    "Q34848596":    'Film Noir',  # neon noir
    "Q20656352":    'History',  # alternate history film
    "Q1433443":     'History',  # sword-and-sandal film
    "Q16247268":    'Horror',  # Bollywood horror film
    "Q60791959":    'Horror',  # British horror cinema
    "Q5005883":     'Horror',  # Chinese horror film
    "Q23044991":    'Horror',  # Finnish horror film
    "Q5551875":     'Horror',  # German underground horror
    "Q16249176":    'Horror',  # Indian ghost movie
    "Q110269801":   'Horror',  # Indonesian horror film
    "Q116778904":   'Horror',  # J-Splatter
    "Q5620056":     'Horror',  # Korean horror film
    "Q21001900":    'Horror',  # Mexican horror film
    "Q116394292":   'Horror',  # Southern Gothic film
    "Q10674355":    'Horror',  # Spanish horror film
    "Q110269805":   'Horror',  # Thai horror film
    "Q139074902":   'Horror',  # analog horror film
    "Q97191621":    'Horror',  # art horror film
    "Q4925568":     ('Horror', 'Exploitation'),  # blaxploitation horror film
    "Q109653422":   'Horror',  # costume horror film
    "Q109653474":   'Horror',  # false snuff
    "Q116255614":   'Horror',  # horror anthology film
    "Q5905225":     'Horror',  # horror films of Cambodia
    "Q116375520":   'Horror',  # horror of Armageddon
    "Q5905132":     'Horror',  # horror of demonic
    "Q5905136":     'Horror',  # horror of personality
    "Q116784146":   'Horror',  # kaidan eiga
    "Q109626272":   'Horror',  # natural horror film
    "Q1377546":     ('Horror', 'Exploitation'),  # nunsploitation
    "Q112913148":   'Horror',  # postmodern horror film
    "Q131353969":   'Horror',  # psychological horror film or television program
    "Q123291714":   'Horror',  # religious horror
    "Q109653402":   'Horror',  # sex horror film
    "Q644437":      'Horror',  # snuff film
    "Q116495722":   'Horror',  # techno-horror film
    "Q2445146":     'Horror',  # torture horror film
    "Q5769586":     'Horror',  # vampire film in France
    "Q5769580":     'Horror',  # vampire film in Germany
    "Q5769589":     'Horror',  # vampire film in Italy
    "Q5769592":     'Horror',  # vampire film in Mexico
    "Q5769583":     'Horror',  # vampire film in Spain
    "Q116784175":   'Horror',  # yokai eiga
    "Q1523808":     'Musical',  # Schlagerfilm
    "Q4484381":     'Musical',  # ballet film
    "Q6942568":     'Musical',  # musical short
    "Q16909344":    'Musical',  # opera film
    "Q7097859":     'Musical',  # operetta film
    "Q4453959":     'Musical',  # television ballet
    "Q116680132":   'Mystery',  # whodunit film
    "Q7379160":     'Romance',  # Rumberas film
    "Q127738976":   'Romance',  # teen romance film
    "Q116680334":   'Science Fiction',  # alien invasion film
    "Q108084492":   'Science Fiction',  # arthouse science fiction film
    "Q109733685":   'Science Fiction',  # space exploration film
    "Q64705787":    'Science Fiction',  # spacesuit film
    "Q2973181":     'Science Fiction',  # speculative fiction film
    "Q108202399":   'Sports',  # cheerleading film
    "Q7645884":     'Sports',  # surf film
    "Q111280422":   'Sports',  # triathlon films
    "Q108202384":   'Sports',  # women's association football film
    "Q122360343":   'Thriller',  # psychological film
    "Q3990885":     'Thriller',  # religious thriller
    "Q6722594":     'War',  # Euro War
    "Q131393611":   ('War', 'Comedy'),  # war comedy film
    "Q129557010":   'War',  # war epic film
    "Q5461696":     'Western',  # Florida Western
    "Q12594828":    'Western',  # Manchurian Western
    "Q116771790":   'Western',  # Paella Western
    "Q116771780":   'Western',  # Sauerkraut Western
    "Q3964134":     'Western',  # Soy Western
    "Q56345535":    'Western',  # Trio Western
    "Q8066387":     'Western',  # Zapata Western
    "Q5905668":     'Western',  # horse opera
    "Q26268098":    'Western',  # ostern
    # ── Discovered live once the Wikidata batch grew past the original
    # 687-QID reference taxonomy — genre tagged via P136 isn't limited to
    # items formally classified as a "film genre" subclass, so new QIDs
    # keep surfacing as more titles get scraped. Confirmed against real
    # scraped data, not the static reference list.
    "Q128758":    "Comedy",              # satire
    "Q7225114":   "Comedy",              # political satire
    "Q7311396":   "Comedy",              # religious satire
    "Q7696995":   "Comedy",              # comedy television program
    "Q53094":     "Comedy",              # black comedy
    "Q53911753":  "Fantasy",             # isekai
    "Q15637301":  ("Animation", "Fantasy"),      # fantasy anime and manga
    "Q104623124": ("Animation", "Supernatural"), # supernatural anime
    "Q186424":    "Mystery",             # detective fiction
    "Q5937792":   "Crime",               # crime fiction
    "Q21010853":  "Drama",               # drama fiction
    "Q2975633":   "Coming-of-Age",       # coming-of-age fiction
    "Q224989":    "History",             # alternate history
    "Q2447078":   "Science Fiction",     # alien invasion
    "Q1077883":   "Science Fiction",     # biopunk
    "Q2561438":   "Drama",               # slice of life
    "Q192881":    "Drama",               # tragicomedy
    "Q80930":     "Drama",               # tragedy
    "Q3072043":   "Musical",             # dance film
    "Q3072039":   "Drama",               # trial film
    "Q3745429":   "Action",              # ninja film
    "Q1776156":   "Action",              # girls with guns
    "Q5442753":   "Buddy Film",          # female buddy film
    "Q5897543":   "Crime",               # hood film
    "Q279060":    "Adventure",           # robinsonade
    "Q102706436": "Fantasy",             # magic realist film
    "Q20649626":  "Horror",              # "list of holiday horror films" —
                                          # a Wikidata list-article QID used
                                          # as a genre tag, not a genre item
                                          # itself; the one film carrying it
                                          # (Silent Night, Deadly Night) is
                                          # genuinely a holiday horror film.
    # Deliberately left unmapped — not genre concepts, same reasoning as
    # the original ~250: Q11298267 gambling film, Q121432339 huis-clos
    # film, Q12912091 fiction film, Q132803402 white savior film,
    # Q16861950 mysticism, Q2116008 psychological experiment, Q21192427
    # crossover fiction, Q21401869 flashback film, Q52162262 film based on
    # a literary work, Q52207310 film based on book, Q60753838 screenlife.
    #
    # Q506240 (television film) — deliberately unmapped (R4-2C.3A.3C
    # closure), see _TMDB_GENRE_MAP's note on TMDB 10770: release-format,
    # not content genre.
    #
    # Q18450913 (high school film) — was mapped to "Family", removed
    # (R4-2C.3A.3C.3D audit finding): its stored carriers are R-rated
    # teen comedies (American Pie, Superbad, Not Another Teen Movie),
    # nothing like the Family genre. A crosswalk-authoring error, not a
    # defensible judgment call — confirmed via stored IMDb/TMDB evidence,
    # no re-mapping to a different canonical name proposed.
}



def populate_genre_mapping(conn: sqlite3.Connection):
    """Populate the genre_mapping table with canonical genre mappings
    across IMDb, TMDB, and Wikidata, then refresh the derived
    title_genres facets for every title whose effective genres could
    depend on this crosswalk (title_enrichment UNION
    title_wikidata_genres — a bounded, provider-backed population, not
    the full titles table).

    Does NOT commit — the caller owns the transaction, so a maintenance
    caller that also needs canonical titles.genres repairs or a full
    title_genres rebuild in the same logical operation can do so
    atomically."""
    log.info("Populating genre_mapping table…")
    conn.execute("DELETE FROM genre_mapping")

    # IMDb genres — the complete official list (IMDB_GENRES) only. Never
    # scan live titles.genres here (Part 2 Repair R3-2B): that column can
    # contain TMDB-derived tokens if enrichment ever wrote non-canonical
    # values, and treating whatever happens to be in it as "IMDb source"
    # would silently re-launder contamination back into this crosswalk's
    # imdb-sourced rows.
    for genre in sorted(IMDB_GENRES):
        canonical = GENRE_ALIAS.get(genre, genre)
        conn.execute(
            "INSERT OR IGNORE INTO genre_mapping (canonical_name, source, source_id, source_label) VALUES (?, 'imdb', ?, ?)",
            (canonical, genre, genre),
        )

    # TMDB genres (movie + TV). A value may be a single name or a tuple of
    # names for genuinely compound labels (e.g. "Action & Adventure" ->
    # both Action and Adventure) — one row per canonical name either way.
    for tmdb_id, name in _TMDB_GENRE_MAP.items():
        label = name if isinstance(name, str) else " & ".join(name)
        for raw in (name,) if isinstance(name, str) else name:
            canonical = GENRE_ALIAS.get(raw, raw)
            conn.execute(
                "INSERT OR IGNORE INTO genre_mapping (canonical_name, source, source_id, source_label) VALUES (?, 'tmdb', ?, ?)",
                (canonical, str(tmdb_id), label),
            )

    # Wikidata genres — same one-or-many handling.
    for qid, name in _WD_GENRE_MAP.items():
        label = name if isinstance(name, str) else " / ".join(name)
        for raw in (name,) if isinstance(name, str) else name:
            canonical = GENRE_ALIAS.get(raw, raw)
            conn.execute(
                "INSERT OR IGNORE INTO genre_mapping (canonical_name, source, source_id, source_label) VALUES (?, 'wikidata', ?, ?)",
                (canonical, qid, label),
            )

    count = conn.execute("SELECT COUNT(*) FROM genre_mapping").fetchone()[0]
    log.info("Genre mapping: %d entries stored.", count)

    # The crosswalk just changed, so any title whose effective facets
    # depend on it (TMDB or Wikidata provenance) may need to change too.
    # Canonical IMDb-only facets don't depend on genre_mapping beyond the
    # stable GENRE_ALIAS vocabulary, so they're excluded from this pass.
    provider_backed_tconsts = [
        r[0]
        for r in conn.execute(
            "SELECT tconst FROM title_enrichment "
            "UNION SELECT DISTINCT tconst FROM title_wikidata_genres"
        ).fetchall()
    ]
    for tconst in provider_backed_tconsts:
        sync_title_genres_for_title(conn, tconst)
    log.info("Derived genre facets refreshed for %d provider-backed title(s).",
              len(provider_backed_tconsts))


# ── Composite rating ──────────────────────────────────────

def composite_rating(
    imdb_rating: float | None,
    imdb_votes: int | None,
    tmdb_average: float | None,
    tmdb_votes: int | None,
    rt_score: float | None = None,
    metacritic_score: float | None = None,
) -> float | None:
    """Compute a weighted composite rating fusing IMDb + TMDB + RT + Metacritic.

    All scores normalized to 0-10 scale.
    Default weights: IMDb 0.40, TMDB 0.20, RT 0.20, Metacritic 0.20.
    Missing sources are excluded and weights renormalized.
    """
    from config import COMPOSITE_RATING_WEIGHTS

    sources: list[tuple[float, float]] = []  # (score_0_10, weight)
    weights = COMPOSITE_RATING_WEIGHTS

    if imdb_rating and imdb_votes and imdb_votes > 0:
        sources.append((imdb_rating, weights.get("imdb", 0.40)))
    if tmdb_average and tmdb_votes and tmdb_votes > 0:
        sources.append((tmdb_average, weights.get("tmdb", 0.20)))
    if rt_score is not None and rt_score > 0:
        # RT score is 0-100, normalize to 0-10
        sources.append((rt_score / 10.0, weights.get("rt", 0.20)))
    if metacritic_score is not None and metacritic_score > 0:
        # Metacritic is 0-100, normalize to 0-10
        sources.append((metacritic_score / 10.0, weights.get("metacritic", 0.20)))

    if not sources:
        return None

    # Renormalize weights for available sources
    total_weight = sum(w for _, w in sources)
    weighted_sum = sum(score * (w / total_weight) for score, w in sources)
    return round(weighted_sum, 2)


def _parse_review_score(score_str: str | None) -> float | None:
    """Parse a review score string like '85%' or '8.5/10' to a 0-100 float."""
    if not score_str:
        return None
    score_str = score_str.strip()
    try:
        if "%" in score_str:
            return float(score_str.replace("%", ""))
        if "/" in score_str:
            num, denom = score_str.split("/")
            return float(num) / float(denom) * 100
        return float(score_str)
    except (ValueError, ZeroDivisionError):
        return None


def compute_composite_ratings(conn: sqlite3.Connection):
    """Compute and store composite ratings for all enriched titles.

    Fuses IMDb + TMDB + Rotten Tomatoes + Metacritic scores.
    """
    log.info("Computing composite ratings…")

    # Ensure the column exists
    try:
        conn.execute("ALTER TABLE title_enrichment ADD COLUMN composite_rating REAL")
    except sqlite3.OperationalError:
        pass  # column already exists

    # Load RT and Metacritic scores from title_review_scores
    rt_scores: dict[str, float] = {}
    mc_scores: dict[str, float] = {}
    try:
        review_rows = conn.execute(
            """SELECT tconst, source_name, score
               FROM title_review_scores"""
        ).fetchall()
        for rr in review_rows:
            parsed = _parse_review_score(rr["score"])
            if parsed is None:
                continue
            src = (rr["source_name"] or "").lower()
            if "rotten" in src or "tomato" in src:
                rt_scores[rr["tconst"]] = parsed
            elif "metacritic" in src:
                mc_scores[rr["tconst"]] = parsed
    except sqlite3.OperationalError:
        pass  # table may not exist

    rows = conn.execute(
        """SELECT e.tconst, r.averageRating, r.numVotes,
                  e.tmdb_vote_average, e.tmdb_vote_count
           FROM title_enrichment e
           LEFT JOIN ratings r ON e.tconst = r.tconst"""
    ).fetchall()

    updated = 0
    for row in rows:
        rating = composite_rating(
            row["averageRating"], row["numVotes"],
            row["tmdb_vote_average"], row["tmdb_vote_count"],
            rt_score=rt_scores.get(row["tconst"]),
            metacritic_score=mc_scores.get(row["tconst"]),
        )
        if rating is not None:
            conn.execute(
                "UPDATE title_enrichment SET composite_rating = ? WHERE tconst = ?",
                (rating, row["tconst"]),
            )
            updated += 1

    conn.commit()
    log.info("Composite ratings: %d titles updated (using IMDb+TMDB+RT+Metacritic).", updated)


# ── CLI ─────────────────────────────────────────────────────

def _format_duration(seconds: float) -> str:
    """Human-readable duration."""
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _batch_enrich(
    conn: sqlite3.Connection,
    ids: list[str],
    enrich_fn,           # enrich_title or enrich_person
    *,
    force: bool = False,
    label: str = "batch",
    progress_every: int = 25,
):
    """Generic batch enrichment with progress, ETA, and safe interruption.

    Each item is committed individually by the enrich_fn, so we can stop
    at any time with Ctrl+C and pick up where we left off.
    """
    total = len(ids)
    enriched = 0
    skipped = 0
    failed = 0
    t0 = time.time()

    for i, item_id in enumerate(ids, 1):
        try:
            result = enrich_fn(conn, item_id, force=force)
            if result:
                enriched += 1
            else:
                skipped += 1
        except KeyboardInterrupt:
            conn.rollback()  # discard any partial writes from the interrupted item
            elapsed = time.time() - t0
            log.info(
                "\n⏸  Interrupted after %s! %d/%d done (enriched=%d, skipped=%d, failed=%d)."
                "\n   Run the same command again to continue — already-enriched items are skipped automatically.",
                _format_duration(elapsed), i - 1, total, enriched, skipped, failed,
            )
            return enriched, skipped, failed
        except Exception:
            log.exception("Failed to enrich %s", item_id)
            # A failure mid-enrich_fn can leave partial writes (e.g. a
            # DELETE issued before a since-failed API call) pending in the
            # connection's implicit transaction. Roll them back so they
            # aren't silently persisted by a later, unrelated item's commit.
            conn.rollback()
            failed += 1

        # Progress + ETA
        if i % progress_every == 0 or i == total:
            elapsed = time.time() - t0
            rate = i / elapsed if elapsed > 0 else 0
            remaining = (total - i) / rate if rate > 0 else 0
            log.info(
                "  [%s] %d/%d  (enriched=%d, skip=%d, fail=%d)  "
                "%.1f/s  elapsed %s  ETA %s",
                label, i, total, enriched, skipped, failed,
                rate, _format_duration(elapsed), _format_duration(remaining),
            )

    elapsed = time.time() - t0
    log.info(
        "✅ [%s] Finished %d items in %s (enriched=%d, skipped=%d, failed=%d)",
        label, total, _format_duration(elapsed), enriched, skipped, failed,
    )
    return enriched, skipped, failed


# ── Movie-only filter ───────────────────────────────────────

MOVIE_TYPES = ("movie", "tvMovie")      # no tvSeries, tvEpisode, video, short


def _already_enriched(conn, table: str, id_col: str, *, require_col: str | None = None) -> set[str]:
    """Return set of already-enriched IDs from a table.

    require_col, if given, additionally requires that column to be
    NOT NULL. Needed for title_enrichment: R4-2C.3A.3B's semantic-only
    enrichment (enrich_title_semantic) inserts rows with
    enriched_at=NULL for titles that only have partial (semantic)
    coverage, never full detail. Row presence alone can no longer mean
    "fully enriched" there — without this, every full-enrichment
    collector below would silently and permanently skip those titles,
    since none of them ever re-checks staleness for a title it
    considers already done. require_col="enriched_at" restores
    "fully enriched" to its correct meaning for those callers.
    """
    where = f" WHERE {require_col} IS NOT NULL" if require_col else ""
    return {r[id_col] for r in conn.execute(f"SELECT {id_col} FROM {table}{where}").fetchall()}


# ── Status dashboard ────────────────────────────────────────

def _show_status(conn):
    """Print a dashboard of enrichment progress and estimates.

    `te` (the headline "Titles enriched" count) and phases P1/P2/P4 all
    require `enriched_at IS NOT NULL` — R4-2C.3A.3B's semantic-only
    enrichment gives a title a `title_enrichment` row with `enriched_at`
    left NULL, so plain row presence no longer means "fully enriched"
    (see `_already_enriched`'s docstring). Phase 3 and Phase 5 are
    deliberately NOT changed: both use `title_enrichment` purely as a
    discovery seed (which titles/wikidata_ids are worth chaining into,
    same as the unchanged `_collect_expand_persons`), not as a claim
    that the seed title itself is fully enriched.
    """
    te = conn.execute(
        "SELECT count(*) FROM title_enrichment WHERE enriched_at IS NOT NULL"
    ).fetchone()[0]
    pe = conn.execute("SELECT count(*) FROM person_enrichment").fetchone()[0]
    watched = conn.execute("SELECT count(*) FROM titles WHERE isWatched = 1").fetchone()[0]
    movies_total = conn.execute(
        "SELECT count(*) FROM titles WHERE titleType IN ('movie','tvMovie')"
    ).fetchone()[0]
    persons_total = conn.execute("SELECT count(*) FROM persons").fetchone()[0]

    # New enrichment table counts
    recs = conn.execute("SELECT count(*) FROM title_recommendations").fetchone()[0]
    wd_genres = conn.execute("SELECT count(DISTINCT tconst) FROM title_wikidata_genres").fetchone()[0]
    awards = conn.execute("SELECT count(*) FROM title_awards").fetchone()[0]
    reviews = conn.execute("SELECT count(*) FROM title_review_scores").fetchone()[0]
    genre_map = conn.execute("SELECT count(*) FROM genre_mapping").fetchone()[0]
    with_wikidata = conn.execute(
        "SELECT count(*) FROM title_enrichment WHERE wikidata_id IS NOT NULL"
    ).fetchone()[0]
    with_composite = conn.execute(
        "SELECT count(*) FROM title_enrichment WHERE composite_rating IS NOT NULL"
    ).fetchone()[0]

    # Phase 1: watched movies not yet enriched
    p1 = conn.execute("""
        SELECT count(*) FROM titles
        WHERE isWatched = 1
          AND tconst NOT IN (
              SELECT tconst FROM title_enrichment WHERE enriched_at IS NOT NULL
          )
    """).fetchone()[0]

    # Phase 2: filmography movies of enriched persons
    p2 = conn.execute("""
        SELECT count(DISTINCT pr.tconst)
        FROM person_enrichment pe
        JOIN principals pr ON pr.nconst = pe.nconst
        JOIN titles t ON t.tconst = pr.tconst
        WHERE t.titleType IN ('movie','tvMovie')
          AND t.tconst NOT IN (
              SELECT tconst FROM title_enrichment WHERE enriched_at IS NOT NULL
          )
    """).fetchone()[0]

    # Phase 3: persons from enriched titles not yet enriched
    p3 = conn.execute("""
        SELECT count(DISTINCT pr.nconst)
        FROM title_enrichment te
        JOIN principals pr ON pr.tconst = te.tconst
        JOIN titles t ON t.tconst = te.tconst
        WHERE t.titleType IN ('movie','tvMovie')
          AND pr.nconst NOT IN (SELECT nconst FROM person_enrichment)
    """).fetchone()[0]

    # Phase 4: all remaining movies
    p4 = conn.execute("""
        SELECT count(*) FROM titles
        WHERE titleType IN ('movie','tvMovie')
          AND tconst NOT IN (
              SELECT tconst FROM title_enrichment WHERE enriched_at IS NOT NULL
          )
    """).fetchone()[0]

    # Phase 5: Wikidata enrichment remaining
    p5 = conn.execute("""
        SELECT count(*) FROM title_enrichment
        WHERE wikidata_id IS NOT NULL
          AND tconst NOT IN (SELECT DISTINCT tconst FROM title_wikidata_genres)
    """).fetchone()[0]

    print(f"""
╔══════════════════════════════════════════════════════════════╗
║                  ENRICHMENT STATUS                          ║
╠══════════════════════════════════════════════════════════════╣
║  Titles enriched:   {te:>8,}  / {movies_total:>10,} movies     ║
║  Persons enriched:  {pe:>8,}  / {persons_total:>10,} persons   ║
║  Watched titles:    {watched:>8,}                               ║
╠══════════════════════════════════════════════════════════════╣
║  ADDITIONAL DATA                                            ║
╠──────────────────────────────────────────────────────────────╣
║  TMDB recommendations:     {recs:>7,} links                    ║
║  Wikidata IDs available:   {with_wikidata:>7,}                          ║
║  Wikidata genres enriched: {wd_genres:>7,} titles                   ║
║  Awards (won+nominated):   {awards:>7,}                          ║
║  Review scores:            {reviews:>7,}                          ║
║  Genre mappings:           {genre_map:>7,}                          ║
║  Composite ratings:        {with_composite:>7,}                          ║
╠══════════════════════════════════════════════════════════════╣
║  ENRICHMENT PHASES          Remaining    Est. time          ║
╠══════════════════════════════════════════════════════════════╣
║  P1  Watched titles          {p1:>7,}     {_format_duration(p1 * 1.5):>8}          ║
║  P2  Filmography titles      {p2:>7,}     {_format_duration(p2 * 1.5):>8}          ║
║  P3  Cast of enriched films  {p3:>7,}     {_format_duration(p3 * 1.0):>8}          ║
║  P4  All remaining movies    {p4:>7,}     {_format_duration(p4 * 1.5):>8}          ║
║  P5  Wikidata enrichment     {p5:>7,}     {_format_duration(p5 * 1.5):>8}          ║
╠══════════════════════════════════════════════════════════════╣
║  Use --expand to run P2→P3 in a loop (graph expansion)     ║
║  Use --all-movies for P4 (complete DB coverage)             ║
║  Use --batch-wikidata for P5 (Wikidata genres/awards)       ║
║  Use --genres to populate genre mapping table               ║
║  Use --composite to compute composite ratings               ║
║  Use --auto to run everything continuously                  ║
╚══════════════════════════════════════════════════════════════╝
""")


# ── Collectors ──────────────────────────────────────────────

def _collect_titles(conn, args) -> list[str]:
    """Build the list of title IDs to enrich."""
    titles = list(args.titles or [])
    already = _already_enriched(conn, "title_enrichment", "tconst", require_col="enriched_at") if not args.force else set()

    if args.all_watched or args.batch_titles:
        rows = conn.execute("SELECT tconst FROM titles WHERE isWatched = 1 ORDER BY tconst").fetchall()
        all_tconsts = [r["tconst"] for r in rows if r["tconst"] not in already]
        total_watched = len(rows)
        log.info("Watched titles: %d total, %d already enriched, %d remaining.",
                 total_watched, total_watched - len(all_tconsts), len(all_tconsts))
        if args.batch_size > 0:
            all_tconsts = all_tconsts[:args.batch_size]
        titles.extend(all_tconsts)

    return titles


def _collect_persons(conn, args) -> list[str]:
    """Build the list of person IDs to enrich."""
    persons = list(args.persons or [])
    already = _already_enriched(conn, "person_enrichment", "nconst") if not args.force else set()

    if args.batch_persons:
        # persons.creditCount doesn't exist (it's an IMDb-supplementary
        # field this dataset never populated) — count credits within
        # watched titles directly instead of relying on a precomputed
        # column. Confirmed live: every ORDER BY p.creditCount in this
        # file raised "no such column", meaning bulk person enrichment
        # (--batch-persons, --expand, --auto) has never been runnable.
        rows = conn.execute("""
            SELECT p.nconst
            FROM principals pr
            JOIN titles t ON t.tconst = pr.tconst
            JOIN persons p ON p.nconst = pr.nconst
            WHERE t.isWatched = 1
            GROUP BY p.nconst
            ORDER BY COUNT(*) DESC, p.nconst
        """).fetchall()
        all_nconsts = [r["nconst"] for r in rows if r["nconst"] not in already]
        log.info("Persons in watched titles: %d total, %d remaining.",
                 len(rows), len(all_nconsts))
        if args.batch_size > 0:
            all_nconsts = all_nconsts[:args.batch_size]
        persons.extend(all_nconsts)

    return persons


def _collect_expand_titles(conn, batch_size: int) -> list[str]:
    """Filmography expansion: movies of enriched persons not yet enriched.

    Ordered by how many enriched persons appear in each title (most connected first),
    so we enrich the most recommendation-relevant movies first.
    """
    already = _already_enriched(conn, "title_enrichment", "tconst", require_col="enriched_at")
    rows = conn.execute("""
        SELECT pr.tconst, count(DISTINCT pr.nconst) as person_count
        FROM person_enrichment pe
        JOIN principals pr ON pr.nconst = pe.nconst
        JOIN titles t ON t.tconst = pr.tconst
        WHERE t.titleType IN ('movie', 'tvMovie')
        GROUP BY pr.tconst
        ORDER BY person_count DESC, pr.tconst
    """).fetchall()
    result = [r["tconst"] for r in rows if r["tconst"] not in already]
    total = len(result)
    if batch_size > 0:
        result = result[:batch_size]
    log.info("Filmography titles: %d remaining (batch %d).", total, len(result))
    return result


def _collect_expand_persons(conn, batch_size: int) -> list[str]:
    """Graph expansion: persons from enriched movies not yet enriched.

    Ordered by credit count within enriched movies (most prolific first)
    for recommendation value. persons.creditCount doesn't exist — see the
    matching comment in _collect_persons.
    """
    already = _already_enriched(conn, "person_enrichment", "nconst")
    rows = conn.execute("""
        SELECT p.nconst
        FROM title_enrichment te
        JOIN principals pr ON pr.tconst = te.tconst
        JOIN titles t ON t.tconst = te.tconst
        JOIN persons p ON p.nconst = pr.nconst
        WHERE t.titleType IN ('movie', 'tvMovie')
        GROUP BY p.nconst
        ORDER BY COUNT(*) DESC, p.nconst
    """).fetchall()
    result = [r["nconst"] for r in rows if r["nconst"] not in already]
    total = len(result)
    if batch_size > 0:
        result = result[:batch_size]
    log.info("Persons in enriched movies: %d remaining (batch %d).", total, len(result))
    return result


def _collect_all_movies(
    conn,
    batch_size: int,
    min_votes: int | None = None,
    min_rating: float | None = None,
    min_year: int | None = None,
    max_year: int | None = None,
) -> list[str]:
    """Movies in the DB not yet enriched, ordered by numVotes desc.

    min_votes/min_rating optionally scope this to the same "quality pool"
    the feature builders and recommender candidate queries already
    restrict themselves to. min_year/max_year (inclusive) scope it to a
    decade/year range for batched full-coverage runs; a title with a NULL
    startYear is only picked up by a call with neither bound set.
    """
    already = _already_enriched(conn, "title_enrichment", "tconst", require_col="enriched_at")
    where = ["t.titleType IN ('movie', 'tvMovie')"]
    params: list[float | int] = []
    if min_votes is not None:
        where.append("r.numVotes >= ?")
        params.append(min_votes)
    if min_rating is not None:
        where.append("r.averageRating >= ?")
        params.append(min_rating)
    if min_year is not None:
        where.append("t.startYear >= ?")
        params.append(min_year)
    if max_year is not None:
        where.append("t.startYear <= ?")
        params.append(max_year)
    rows = conn.execute(f"""
        SELECT t.tconst FROM titles t
        LEFT JOIN ratings r ON r.tconst = t.tconst
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(r.numVotes, 0) DESC, t.tconst
    """, params).fetchall()
    result = [r["tconst"] for r in rows if r["tconst"] not in already]
    total = len(result)
    if batch_size > 0:
        result = result[:batch_size]
    log.info("All movies: %d remaining (batch %d).", total, len(result))
    return result


# ── Auto / Expand loops ────────────────────────────────────

def _run_expand_loop(conn, batch_size: int, force: bool = False):
    """Alternate between filmography titles and their persons until nothing remains.

    This is the graph expansion loop:
    1. Enrich movies of enriched persons (filmographies)
    2. Enrich persons from enriched movies (new cast/crew)
    3. Repeat — each round discovers more movies → more persons → more movies…
    """
    round_num = 0
    while True:
        round_num += 1
        log.info("━━━ EXPAND round %d ━━━", round_num)

        # Titles from enriched persons' filmographies
        titles = _collect_expand_titles(conn, batch_size)
        if titles:
            log.info("Round %d: enriching %d filmography titles…", round_num, len(titles))
            _batch_enrich(conn, titles, enrich_title, force=force, label=f"expand-titles-r{round_num}")
        else:
            log.info("Round %d: no new filmography titles.", round_num)

        # Persons from enriched titles
        persons = _collect_expand_persons(conn, batch_size)
        if persons:
            log.info("Round %d: enriching %d new persons…", round_num, len(persons))
            _batch_enrich(conn, persons, enrich_person, force=force, label=f"expand-persons-r{round_num}")
        else:
            log.info("Round %d: no new persons.", round_num)

        if not titles and not persons:
            log.info("✅ Expand complete — no more connected movies/persons to discover.")
            break


def _run_auto(conn, batch_size: int, force: bool = False):
    """Run the full enrichment pipeline unattended:

    1. Watched titles (if any remaining)
    2. Persons from watched titles (if any remaining)
    3. Graph expansion loop (filmographies ↔ cast)
    4. All remaining movies by popularity
    """
    log.info("════ AUTO MODE ════  Ctrl+C to stop anytime, re-run to continue.")

    # Step 1: watched titles
    already_t = _already_enriched(conn, "title_enrichment", "tconst", require_col="enriched_at")
    watched = [r["tconst"] for r in conn.execute(
        "SELECT tconst FROM titles WHERE isWatched = 1 ORDER BY tconst"
    ).fetchall() if r["tconst"] not in already_t]
    if watched:
        log.info("AUTO step 1: %d watched titles remaining.", len(watched))
        _batch_enrich(conn, watched, enrich_title, force=force, label="auto-watched")

    # Step 2: persons from watched titles
    already_p = _already_enriched(conn, "person_enrichment", "nconst")
    watched_persons = [r["nconst"] for r in conn.execute("""
        SELECT p.nconst FROM principals pr
        JOIN titles t ON t.tconst = pr.tconst
        JOIN persons p ON p.nconst = pr.nconst
        WHERE t.isWatched = 1
        GROUP BY p.nconst
        ORDER BY COUNT(*) DESC
    """).fetchall() if r["nconst"] not in already_p]
    if watched_persons:
        log.info("AUTO step 2: %d persons from watched titles remaining.", len(watched_persons))
        _batch_enrich(conn, watched_persons, enrich_person, force=force, label="auto-watched-persons")

    # Step 3: graph expansion
    log.info("AUTO step 3: graph expansion (filmographies ↔ cast)…")
    _run_expand_loop(conn, batch_size, force=force)

    # Step 4: all remaining movies by popularity
    remaining = _collect_all_movies(conn, batch_size=0)
    if remaining:
        log.info("AUTO step 4: %d remaining movies in DB.", len(remaining))
        _batch_enrich(conn, remaining, enrich_title, force=force, label="auto-all-movies")

    # Step 5: Wikidata enrichment for titles with wikidata_id
    wd_rows = conn.execute("""
        SELECT te.tconst FROM title_enrichment te
        WHERE te.wikidata_id IS NOT NULL
          AND te.tconst NOT IN (SELECT DISTINCT tconst FROM title_wikidata_genres)
        ORDER BY te.tconst
    """).fetchall()
    wd_ids = [r["tconst"] for r in wd_rows]
    if wd_ids:
        log.info("AUTO step 5: %d titles for Wikidata enrichment.", len(wd_ids))
        _batch_enrich(conn, wd_ids, enrich_title_wikidata, force=force, label="auto-wikidata")

    # Step 6: Genre mapping + composite ratings
    log.info("AUTO step 6: genre mapping + composite ratings…")
    populate_genre_mapping(conn)
    conn.commit()
    compute_composite_ratings(conn)

    log.info("════ AUTO COMPLETE ════")


def main():
    parser = argparse.ArgumentParser(
        description="Enrich titles and persons with TMDB + DDD data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # See what's enriched and what remains
  python pipeline/enrich.py --status

  # Enrich specific titles/persons
  python pipeline/enrich.py --titles tt0120338 tt0093773
  python pipeline/enrich.py --persons nm0000138 nm0000093

  # Enrich all watched titles / persons from watched titles
  python pipeline/enrich.py --batch-titles
  python pipeline/enrich.py --batch-persons

  # Expand: enrich filmographies of known persons, then their cast, repeat
  python pipeline/enrich.py --expand
  python pipeline/enrich.py --expand --batch-size 1000

  # All remaining movies in the DB (by popularity)
  python pipeline/enrich.py --all-movies --batch-size 1000

  # Full autopilot: watched → persons → expand → all movies
  python pipeline/enrich.py --auto

  # Wikidata enrichment (genres, awards, review scores)
  python pipeline/enrich.py --batch-wikidata
  python pipeline/enrich.py --batch-wikidata --batch-size 100

  # Populate genre mapping across IMDb/TMDB/Wikidata
  python pipeline/enrich.py --genres

  # Compute composite IMDb+TMDB ratings
  python pipeline/enrich.py --composite

  # Preview without API calls
  python pipeline/enrich.py --expand --dry-run

Rate limits:
  TMDB: ~4 req/s (40 per 10s). Each person = 2 calls, each title = 2-4 calls.
  Estimated speeds: ~1 person/s, ~0.7 titles/s.
  HTTP 429 responses trigger automatic backoff + retry.
  Press Ctrl+C to stop anytime — progress is saved after every item.
  Re-run the same command to continue where you left off.
""",
    )
    parser.add_argument("--titles", nargs="*", metavar="TCONST", help="Title IDs to enrich")
    parser.add_argument("--persons", nargs="*", metavar="NCONST", help="Person IDs to enrich")
    parser.add_argument("--all-watched", action="store_true", help="Enrich all watched titles (alias for --batch-titles)")
    parser.add_argument("--batch-persons", action="store_true",
                        help="Persons from watched titles (ordered by credit count)")
    parser.add_argument("--batch-titles", action="store_true",
                        help="All watched titles")
    parser.add_argument("--expand", action="store_true",
                        help="Graph expansion: filmographies of enriched persons → their cast → repeat")
    parser.add_argument("--all-movies", action="store_true",
                        help="All movies in the DB (by popularity), excluding TV series/episodes")
    parser.add_argument("--min-votes", type=int, default=None,
                        help="With --all-movies, skip titles below this numVotes")
    parser.add_argument("--min-rating", type=float, default=None,
                        help="With --all-movies, skip titles below this averageRating")
    parser.add_argument("--min-year", type=int, default=None,
                        help="With --all-movies, skip titles released before this year")
    parser.add_argument("--max-year", type=int, default=None,
                        help="With --all-movies, skip titles released after this year")
    parser.add_argument("--auto", action="store_true",
                        help="Full autopilot: watched→persons→expand→all movies")
    parser.add_argument("--batch-wikidata", action="store_true",
                        help="Enrich titles with Wikidata data (genres, awards, review scores)")
    parser.add_argument("--batch-wikidata-persons", action="store_true",
                        help="Enrich persons with Wikidata data (citizenship, death details, relations, occupations, awards)")
    parser.add_argument("--genres", action="store_true",
                        help="Populate genre mapping table across IMDb/TMDB/Wikidata")
    parser.add_argument("--composite", action="store_true",
                        help="Compute composite IMDb+TMDB ratings for all enriched titles")
    parser.add_argument("--status", action="store_true",
                        help="Show enrichment progress dashboard")
    parser.add_argument("--batch-size", type=int, default=500,
                        help="Max items per batch (default 500, 0=unlimited)")
    parser.add_argument("--force", action="store_true", help="Re-enrich even if already cached")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be done without calling APIs")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)

    # ── Status ──
    if args.status:
        _show_status(conn)
        conn.close()
        return

    # ── Auto mode ──
    if args.auto:
        if args.dry_run:
            _show_status(conn)
            log.info("[DRY RUN] --auto would run all phases above until complete.")
            conn.close()
            return
        _run_auto(conn, args.batch_size, force=args.force)
        conn.close()
        return

    # ── Expand mode ──
    if args.expand:
        if args.dry_run:
            titles = _collect_expand_titles(conn, args.batch_size)
            persons = _collect_expand_persons(conn, args.batch_size)
            log.info("[DRY RUN] --expand would enrich %d titles + %d persons this round.", len(titles), len(persons))
            est = len(titles) * 1.5 + len(persons) * 1.0
            log.info("  Estimated time for this round: %s", _format_duration(est))
            conn.close()
            return
        _run_expand_loop(conn, args.batch_size, force=args.force)
        conn.close()
        return

    # ── All movies ──
    if args.all_movies:
        movies = _collect_all_movies(
            conn, args.batch_size, args.min_votes, args.min_rating, args.min_year, args.max_year,
        )
        if args.dry_run:
            log.info("[DRY RUN] Would enrich %d movies.", len(movies))
            log.info("  Estimated time: %s", _format_duration(len(movies) * 1.5))
            conn.close()
            return
        if movies:
            log.info("Enriching %d movies…  (Ctrl+C to stop, re-run to continue)", len(movies))
            _batch_enrich(conn, movies, enrich_title, force=args.force, label="all-movies")
        else:
            log.info("No movies remaining to enrich.")
        conn.close()
        return

    # ── Wikidata enrichment ──
    if args.batch_wikidata:
        # Find titles with wikidata_id but no Wikidata enrichment yet
        rows = conn.execute("""
            SELECT te.tconst FROM title_enrichment te
            WHERE te.wikidata_id IS NOT NULL
              AND te.tconst NOT IN (SELECT DISTINCT tconst FROM title_wikidata_genres)
            ORDER BY te.tconst
        """).fetchall()
        ids = [r["tconst"] for r in rows]
        total = len(ids)
        if args.batch_size > 0:
            ids = ids[:args.batch_size]
        if args.dry_run:
            log.info("[DRY RUN] Would enrich %d / %d titles with Wikidata data.", len(ids), total)
            log.info("  Estimated time: %s", _format_duration(len(ids) * 1.5))
            conn.close()
            return
        if ids:
            log.info("Wikidata enrichment: %d titles (of %d remaining)…", len(ids), total)
            _batch_enrich(conn, ids, enrich_title_wikidata, force=args.force, label="wikidata")
        else:
            log.info("No titles remaining for Wikidata enrichment.")
        conn.close()
        return

    # ── Wikidata enrichment for persons ──
    if args.batch_wikidata_persons:
        rows = conn.execute("""
            SELECT pe.nconst FROM person_enrichment pe
            WHERE pe.wikidata_id IS NOT NULL
              AND pe.nconst NOT IN (SELECT DISTINCT nconst FROM person_occupations)
            ORDER BY pe.nconst
        """).fetchall()
        ids = [r["nconst"] for r in rows]
        total = len(ids)
        if args.batch_size > 0:
            ids = ids[:args.batch_size]
        if args.dry_run:
            log.info("[DRY RUN] Would enrich %d / %d persons with Wikidata data.", len(ids), total)
            log.info("  Estimated time: %s", _format_duration(len(ids) * 1.5))
            conn.close()
            return
        if ids:
            log.info("Wikidata enrichment: %d persons (of %d remaining)…", len(ids), total)
            _batch_enrich(conn, ids, enrich_person_wikidata, force=args.force, label="wikidata-persons")
        else:
            log.info("No persons remaining for Wikidata enrichment.")
        conn.close()
        return

    # ── Genre mapping ──
    if args.genres:
        populate_genre_mapping(conn)
        conn.commit()
        conn.close()
        return

    # ── Composite ratings ──
    if args.composite:
        compute_composite_ratings(conn)
        conn.close()
        return

    # ── Manual / batch modes ──
    titles = _collect_titles(conn, args)
    persons = _collect_persons(conn, args)

    ran_batch = args.all_watched or args.batch_titles or args.batch_persons
    if not titles and not persons:
        if ran_batch:
            log.info("✅ Nothing left to enrich — all items already processed.")
        else:
            parser.print_help()
        conn.close()
        return

    # ── Dry run ──
    if args.dry_run:
        if titles:
            log.info("[DRY RUN] Would enrich %d titles.", len(titles))
            log.info("  Estimated time: %s  (~2 TMDB + 1-2 DDD calls each)", _format_duration(len(titles) * 1.5))
        if persons:
            log.info("[DRY RUN] Would enrich %d persons.", len(persons))
            log.info("  Estimated time: %s  (~2 TMDB calls each)", _format_duration(len(persons) * 1.0))
        conn.close()
        return

    # ── Titles ──
    if titles:
        log.info("Enriching %d titles…  (Ctrl+C to stop, re-run to continue)", len(titles))
        _batch_enrich(conn, titles, enrich_title, force=args.force, label="titles")

    # ── Persons ──
    if persons:
        log.info("Enriching %d persons…  (Ctrl+C to stop, re-run to continue)", len(persons))
        _batch_enrich(conn, persons, enrich_person, force=args.force, label="persons")

    conn.close()
    log.info("Done.")


if __name__ == "__main__":
    from db_lifecycle import DatabaseBusyError, shared_database_access

    try:
        with shared_database_access(DB_PATH):
            main()
    except DatabaseBusyError as e:
        log.error(str(e))
        sys.exit(1)

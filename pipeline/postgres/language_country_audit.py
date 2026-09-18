"""Language/country field audit and refresh for the watched cohort.

Background: `enrichment.tmdb_detail.spoken_languages` was carried over
verbatim from SQLite's `title_enrichment` cache during the original
Phase 1C reconciliation. That cache predates a fix to
`pipeline.enrich._merge_languages` -- its docstring documents the exact
bug directly: the old version merged `title_akas.language` (what
language an *alternate title variant* is registered under) into
spoken_languages, which made The Godfather show ~29 "spoken languages"
sourced entirely from its international title AKAs. The code is
already fixed; the *cached data* from before the fix was not. A cohort
scan below (see `find_suspicious_spoken_languages`) confirms this is
not an isolated case: 1,482/2,335 watched titles with cached
spoken_languages carry >=5 entries, consistent with the same
AKA-contamination pattern at scale.

`origin_country` has no known merge bug in the code, but a live check
against the TMDB API found Jaws (tmdb_id=578) stored locally as
`["AU", "US"]` while TMDB's API currently returns `["US"]` only -- an
unexplained discrepancy (root cause not isolated: either a since-
corrected TMDB crowd-edit, or an undiagnosed defect). Since
`country_vector` consumes `origin_country` directly (unlike
`language_vector`, which uses the separate, structurally clean
`original_language` field -- confirmed NOT affected by the AKA bug),
this is refreshed live for the whole matched cohort rather than left
as-is.

`original_language` is a single-value field taken directly from TMDB's
own field with no merging step -- structurally distinct from the
contaminated spoken_languages array. It is not "wrong", but TMDB uses a
few non-standard codes ('cn' for Chinese instead of ISO 639-1 'zh',
'xx' for "no linguistic content") that are normalized here before
being stored; the anomaly is logged in the refresh report (tconst +
raw code) rather than kept in a separate raw-value column, since only
two quirks are known and a whole extra column for them was judged not
worth the schema churn.

IMDb's own `title_akas.language`/`region` columns are untouched by any
of this -- they were always stored separately (core.title_akas), never
merged with TMDB's fields, and remain a fully independent signal.
"""
from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass

import requests

sys.path.insert(0, ".")
from pipeline.enrich import TMDB_HEADERS, _merge_languages  # noqa: E402

# Deliberately NOT reusing pipeline.enrich's shared _tmdb_get/_throttle
# global backoff state: a single oversized Retry-After response
# anywhere in the process (this run or a concurrent one) elevates that
# shared `_backoff["tmdb"]` value, and every subsequent call sleeps
# that same elevated amount BEFORE even attempting a request -- a 2xx
# clears it again immediately (Batch 5.1's fix), but until one call
# gets through, the whole run looks hung with near-zero CPU use. A
# 2026-09-17 run of this exact refresh sat for 45+ minutes with only
# ~30s of CPU time before being killed -- consistent with exactly this.
# This module uses its own capped retry/backoff instead, isolated from
# that shared state, with a hard ceiling on any single sleep.
MAX_RETRY_SLEEP_SECONDS = 10
REQUEST_TIMEOUT_SECONDS = 15
BASE_DELAY_SECONDS = 0.26

# TMDB-specific quirks, not IMDb/ISO issues -- documented, not guessed.
KNOWN_NONSTANDARD_TMDB_LANGUAGE_CODES = {
    "cn": "zh",   # TMDB's legacy code for Chinese; ISO 639-1 is 'zh'
    "xx": None,   # TMDB's "no linguistic content" marker -- not a real language
}
_ALPHA2_LOWER = re.compile(r"^[a-z]{2}$")
_ALPHA2_UPPER = re.compile(r"^[A-Z]{2}$")


@dataclass
class LanguageCountryResult:
    tconst: str
    tmdb_id: int
    origin_country: list[str]
    original_language_raw: str | None
    original_language_normalized: str | None
    spoken_languages: list[dict]
    anomalies: list[str]


def normalize_language_code(code: str | None) -> tuple[str | None, list[str]]:
    """Returns (normalized_code, anomalies). Does not consult a full
    ISO-639-1 table (no such table is vendored in this codebase and
    adding a dependency for two known quirks is not worth it) -- only
    checks structural well-formedness (2 lowercase letters) and the two
    documented TMDB-specific quirks above."""
    anomalies = []
    if not code:
        return None, ["missing_original_language"]
    if code in KNOWN_NONSTANDARD_TMDB_LANGUAGE_CODES:
        normalized = KNOWN_NONSTANDARD_TMDB_LANGUAGE_CODES[code]
        anomalies.append(f"tmdb_nonstandard_code:{code}->{normalized}")
        return normalized, anomalies
    if not _ALPHA2_LOWER.match(code):
        anomalies.append(f"non_alpha2_language_code:{code}")
        return code, anomalies
    return code, anomalies


def normalize_country_codes(codes: list[str]) -> tuple[list[str], list[str]]:
    anomalies = []
    normalized = []
    for c in codes or []:
        if not _ALPHA2_UPPER.match(c):
            anomalies.append(f"non_alpha2_country_code:{c}")
        normalized.append(c)
    return normalized, anomalies


def find_suspicious_spoken_languages(sqlite_conn, tconsts: list[str], threshold: int = 5) -> list[tuple[str, int]]:
    """Diagnostic only -- does not mutate anything. Returns
    (tconst, language_count) for cached rows likely still carrying the
    pre-fix AKA-language contamination."""
    import json

    ph = ",".join("?" * len(tconsts))
    rows = sqlite_conn.execute(
        f"SELECT tconst, spoken_languages FROM title_enrichment "
        f"WHERE tconst IN ({ph}) AND spoken_languages IS NOT NULL", tconsts,
    ).fetchall()
    suspicious = []
    for t, sl in rows:
        n = len(json.loads(sl))
        if n >= threshold:
            suspicious.append((t, n))
    return sorted(suspicious, key=lambda x: -x[1])


def refresh_one(tmdb_id: int) -> dict | None:
    """Live TMDB fetch for a single title's language/country fields --
    base movie-detail fields only (origin_country/original_language/
    spoken_languages don't require append_to_response), with its own
    capped retry/backoff (see module docstring for why this doesn't
    reuse pipeline.enrich's shared throttle state)."""
    url = f"https://api.themoviedb.org/3/movie/{tmdb_id}"
    for attempt in range(3):
        time.sleep(BASE_DELAY_SECONDS)
        try:
            r = requests.get(url, headers=TMDB_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException:
            time.sleep(min(2 ** attempt, MAX_RETRY_SLEEP_SECONDS))
            continue
        if r.status_code == 429:
            try:
                retry_after = int(r.headers.get("Retry-After", 5))
            except (TypeError, ValueError):
                retry_after = 5
            time.sleep(min(retry_after, MAX_RETRY_SLEEP_SECONDS))
            continue
        if r.status_code != 200:
            return None
        detail = r.json()
        return {
            "origin_country": detail.get("origin_country", []),
            "original_language": detail.get("original_language") or None,
            "spoken_languages": _merge_languages_as_list(detail.get("spoken_languages", [])),
        }
    return None


def _merge_languages_as_list(tmdb_languages: list[dict]) -> list[dict]:
    import json

    return json.loads(_merge_languages(tmdb_languages))


def refresh_watched_language_country(
    pg_cur, pg_conn, tmdb_ids_by_tconst: dict[str, int], *,
    commit_every: int = 100, progress_callback=None,
) -> dict:
    """Live-refreshes origin_country/original_language/spoken_languages
    for every (tconst, tmdb_id) pair, validates/normalizes, writes back
    to enrichment.tmdb_detail, and returns a summary report. Network
    calls are scoped strictly to this watched cohort (not the catalog).

    Commits incrementally every `commit_every` titles rather than in
    one batch at the end -- a slow or interrupted run then leaves real,
    visible partial progress instead of an all-or-nothing black box.
    `progress_callback(done, total)` is called after each title if given."""
    import psycopg2.extras

    total = len(tmdb_ids_by_tconst)
    report = {"refreshed": 0, "failed": [], "language_anomalies": [], "country_anomalies": []}
    pending = []
    for i, (tconst, tmdb_id) in enumerate(tmdb_ids_by_tconst.items(), start=1):
        fields = refresh_one(tmdb_id)
        if fields is None:
            report["failed"].append(tconst)
        else:
            norm_lang, lang_anomalies = normalize_language_code(fields["original_language"])
            norm_countries, country_anomalies = normalize_country_codes(fields["origin_country"])
            if lang_anomalies:
                report["language_anomalies"].append({"tconst": tconst, "anomalies": lang_anomalies})
            if country_anomalies:
                report["country_anomalies"].append({"tconst": tconst, "anomalies": country_anomalies})
            pending.append((
                norm_lang, psycopg2.extras.Json(norm_countries),
                psycopg2.extras.Json(fields["spoken_languages"]), tconst,
            ))
            report["refreshed"] += 1

        if progress_callback:
            progress_callback(i, total)

        if len(pending) >= commit_every or i == total:
            if pending:
                psycopg2.extras.execute_batch(
                    pg_cur, "UPDATE enrichment.tmdb_detail SET original_language=%s, origin_country=%s, "
                    "spoken_languages=%s WHERE tconst=%s", pending,
                )
                pg_conn.commit()
                pending = []

    return report

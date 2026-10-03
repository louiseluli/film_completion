"""Deterministic unwatched-candidate manifest for checkpoint A2 (v2 --
corrected per controller review of the first 238-title cut).

Corrections from v1, each confirmed live before being fixed:
  - v1 read data/raw/*.tsv.gz directly -- an OLDER, un-pinned Feb 2026
    dump, NOT the canonical snapshot the watched cohort was imported
    from. This version reads only PINNED_SNAPSHOT_DIR
    (imdb_snapshot_2026-09-17) and verifies every file's sha256 against
    provenance.imdb_snapshot_files before trusting it.
  - v1 never applied the movie/tvMovie type gate to the two
    Wikidata-sourced buckets. Confirmed live: tt0040261 ("Daffy Dilly")
    is titleType='short' in the pinned snapshot and would have been
    silently included. All five buckets now share one type gate.
  - v1 excluded "watched" via `SELECT tconst FROM core.titles`, which
    only coincidentally equals the ledger today. This version excludes
    via personal.watch_sessions directly, and `recheck_watched_before_import`
    exists as the explicit gate to call again immediately before any
    actual import (the two moments are not guaranteed to agree).
  - v1 claimed Carole Lombard's "filmography"; title.principals is a
    PRINCIPAL-CREDIT list (ordering<=10, IMDb's own top-billed cutoff),
    not her complete filmography, and includes archive_footage/"Self"
    credits that are not ordinary acting performances. This version
    reads title.principals' own `category` column and reports
    "principal-credit coverage", splitting archive_footage/self into
    their own bucket.
  - v1's SPARQL query had no ORDER BY (non-deterministic LIMIT) and
    compared two runs by tconst SET equality only. This version keeps
    the ORDER BY fix, additionally persists each query's raw JSON
    response + exact query text under WIKIDATA_PROVENANCE_DIR, and
    `verify_full_manifest_stable` compares full manifest CONTENTS
    (every field, not just tconst membership) across two in-process
    rebuilds.
  - v1's cache_availability collapsed "identity resolved" and "detail
    fetched" into one boolean per source. This version distinguishes
    not_attempted / identity_known / detail_complete / completed_no_data
    for each source, reusing each source's OWN real status vocabulary
    (title_wikidata_full_attempts, title_ddd_attempts,
    title_cinemorgue_attempts) rather than inventing a parallel one,
    and reports an HTTP-request ESTIMATE separately from the
    titles-needing-work count, with its own documented methodology
    (see HTTP_REQUESTS_PER_TITLE_ESTIMATE).

Five buckets (unchanged from v1 in intent, corrected in execution):
  shortlist_anchor_relation     Other films by a director of one of the
                                 12 pilot shortlist anchors.
  carole_lombard_principal_credit   Carole Lombard (nm0001479) credited
                                 as actress/actor -- a principal-credit
                                 list, not a complete filmography.
  carole_lombard_archive_or_self    Same person, but credited as
                                 archive_footage or self (documentaries/
                                 retrospectives), kept separate from
                                 ordinary performances.
  screwball_comedy_sourced      Wikidata wdt:P136 (genre) = wd:Q248583.
  time_travel_sourced           Wikidata wdt:P136 = wd:Q104765957 or
                                 wd:Q182154.
  horror_for_survival_review    IMDb genre contains "Horror", capped by
                                 vote count, reserved for checkpoint C.

Run directly to regenerate the manifest JSON:
    python -m pipeline.postgres.build_candidate_manifest_a2 <output.json>

Requires FILM_COMPLETION_PG_DATABASE_URL (ledger exclusion) and network
access to the public Wikidata Query Service (bounded: one query per
genre QID, ~1.5s apart, response saved to disk).
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import sys
import time
from datetime import datetime, timezone

import psycopg2
import requests

from config import DATA_DIR, RAW_DIR

PINNED_SNAPSHOT_ID = "2026-09-17"
PINNED_SNAPSHOT_DIR = os.path.join(RAW_DIR, f"imdb_snapshot_{PINNED_SNAPSHOT_ID}")

WIKIDATA_PROVENANCE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "candidate_manifest_a2_provenance",
)

LOMBARD_NCONST = "nm0001479"  # confirmed via name.basics: born 1908, died 1942
LOMBARD_PERFORMANCE_CATEGORIES = {"actress", "actor"}
LOMBARD_NON_PERFORMANCE_CATEGORIES = {"archive_footage", "self"}

SHORTLIST_ANCHORS = [
    "tt0004457", "tt0015864", "tt0025004", "tt0032484", "tt0050539", "tt0056277",
    "tt0067824", "tt0078428", "tt0099385", "tt0120912", "tt0455944", "tt0499097",
]
DIRECTOR_TOP_N = 6

WIKIDATA_GENRE_QIDS = {
    "screwball_comedy_sourced": ["Q248583"],
    "time_travel_sourced": ["Q104765957", "Q182154"],
}
WIKIDATA_UA = "FilmCompletionBot/1.0 (personal, non-commercial recommendation pilot; bounded research query)"
WIKIDATA_ENDPOINT = "https://query.wikidata.org/sparql"
WIKIDATA_QUERY_LIMIT = 45

HORROR_MIN_VOTES = 20_000
HORROR_MAX_CANDIDATES = 45

MAX_MANIFEST_SIZE = 250

ALLOWED_TITLE_TYPES = {"movie", "tvMovie"}

# Documented, honest estimate -- NOT a measured count. Read directly off
# the request call sites in pipeline/enrich.py:
#   TMDB:    /find/{imdb_id} (identity, only if not already known) +
#            /movie/{tmdb_id} (detail) -- 1 request if identity already
#            known, else 2.
#   Wikidata: wbgetentities (claims) is the minimum real call at
#            enrich.py:585; up to 2 more label/property lookups appear
#            at lines 621/642 depending on how many claims need label
#            resolution -- estimated 1-3 requests per title.
#   DDD:     /search (1) + /media/{id} (1, only if search matched) --
#            1 request if no match, else 2.
# These are per-title upper/lower bounds from reading the code, not
# measurements of an actual run (actual counts depend on provider
# responses this manifest hasn't fetched yet).
HTTP_REQUESTS_PER_TITLE_ESTIMATE = {
    "tmdb": {"min": 1, "max": 2},
    "wikidata": {"min": 1, "max": 3},
    "ddd": {"min": 1, "max": 2},
}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_pinned_snapshot(cur) -> dict:
    """Fails closed: refuses to proceed if a pinned-snapshot file's
    on-disk sha256 doesn't match the hash this project already recorded
    in provenance.imdb_snapshot_files at import time. A silent mismatch
    here is exactly how v1 ended up reading the wrong (un-pinned, Feb
    2026) dump without anyone noticing."""
    cur.execute(
        "SELECT file_name, checksum FROM provenance.imdb_snapshot_files WHERE snapshot_id = %s",
        (PINNED_SNAPSHOT_ID,),
    )
    expected = dict(cur.fetchall())
    if not expected:
        raise RuntimeError(f"No provenance.imdb_snapshot_files rows for snapshot {PINNED_SNAPSHOT_ID}")
    verified = {}
    for fname, expected_hash in expected.items():
        path = os.path.join(PINNED_SNAPSHOT_DIR, fname)
        if not os.path.exists(path):
            continue  # not every registered file is needed by this manifest
        actual_hash = sha256_file(path)
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"Pinned snapshot integrity failure: {fname} on disk does not match "
                f"provenance.imdb_snapshot_files (expected {expected_hash}, got {actual_hash})"
            )
        verified[fname] = actual_hash
    return verified


def open_tsv(filename: str) -> io.TextIOWrapper:
    return io.TextIOWrapper(gzip.open(os.path.join(PINNED_SNAPSHOT_DIR, filename), "rb"), encoding="utf-8")


def read_tsv_rows(filename: str):
    """IMDb bulk files use literal, unescaped double-quote characters in
    free-text fields -- csv.QUOTE_NONE is required or Python's csv
    reader will treat '"' as a quote character and silently merge rows
    (documented root cause of a prior import that landed 57/2357 titles
    instead of 2357)."""
    with open_tsv(filename) as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(reader)
        idx = {c: i for i, c in enumerate(header)}
        for row in reader:
            yield row, idx


def nn(v: str) -> str | None:
    return None if v == r"\N" else v


def pg_conn():
    return psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])


def watched_tconsts_from_ledger(cur) -> set[str]:
    """Ledger-derived, per the project's own standing rule: watched
    membership is personal.watch_sessions, never 'presence in
    core.titles' (that equality is coincidental pre-A2 and breaks the
    moment unwatched candidates are imported)."""
    cur.execute("SELECT DISTINCT tconst FROM personal.watch_sessions")
    return {r[0] for r in cur.fetchall()}


def recheck_watched_before_import(tconsts: list[str]) -> set[str]:
    """Call again immediately before any actual Postgres import -- the
    ledger can change between manifest-build time and import time, and
    a title watched in between must never be imported as a fresh
    'unwatched candidate'. Returns the tconsts from the input list that
    are NOW watched (the import step must skip these)."""
    conn = pg_conn()
    cur = conn.cursor()
    now_watched = watched_tconsts_from_ledger(cur)
    return set(tconsts) & now_watched


def shortlist_director_nconsts(cur) -> dict[str, str]:
    cur.execute(
        "SELECT tcm.nconst, p.primary_name FROM core.title_crew_members tcm "
        "JOIN core.persons p ON p.nconst = tcm.nconst "
        "WHERE tcm.role='director' AND tcm.tconst = ANY(%s)",
        (SHORTLIST_ANCHORS,),
    )
    return dict(cur.fetchall())


def find_director_relation_candidates(director_names: dict[str, str], watched: set[str]) -> list[dict]:
    wanted = set(director_names)
    by_tconst_dirs: dict[str, set[str]] = {}
    for row, idx in read_tsv_rows("title.crew.tsv.gz"):
        directors = nn(row[idx["directors"]])
        if not directors:
            continue
        matched = set(directors.split(",")) & wanted
        if matched:
            by_tconst_dirs[row[idx["tconst"]]] = matched

    movie_tconsts = set(by_tconst_dirs)
    basics: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t in movie_tconsts and row[idx["titleType"]] in ALLOWED_TITLE_TYPES and t not in watched:
            basics[t] = {
                "primaryTitle": row[idx["primaryTitle"]],
                "startYear": nn(row[idx["startYear"]]),
                "titleType": row[idx["titleType"]],
            }

    ratings: dict[str, tuple[float, int]] = {}
    for row, idx in read_tsv_rows("title.ratings.tsv.gz"):
        t = row[idx["tconst"]]
        if t in basics:
            ratings[t] = (float(row[idx["averageRating"]]), int(row[idx["numVotes"]]))

    by_director: dict[str, list[dict]] = {n: [] for n in wanted}
    for t, b in basics.items():
        rating, votes = ratings.get(t, (None, 0))
        for nconst in by_tconst_dirs[t]:
            by_director[nconst].append({
                "tconst": t, "title": b["primaryTitle"], "year": b["startYear"],
                "title_type": b["titleType"], "votes": votes, "rating": rating, "nconst": nconst,
            })

    out = []
    for nconst, films in by_director.items():
        films.sort(key=lambda f: f["votes"], reverse=True)
        for f in films[:DIRECTOR_TOP_N]:
            out.append({
                **f,
                "selection_reason": f"Directed by {director_names[nconst]}, who directs a shortlist anchor film",
                "supporting_evidence": (
                    f"IMDb title.crew.tsv.gz (pinned snapshot {PINNED_SNAPSHOT_ID}): nconst={nconst} "
                    f"listed as director; titleType={f['title_type']}; {f['votes']} votes, {f['rating']} avg rating"
                ),
                "bucket": "shortlist_anchor_relation",
            })
    return out


def find_lombard_candidates(watched: set[str]) -> list[dict]:
    """Principal-credit coverage, NOT a complete filmography --
    title.principals only records IMDb's own top-billed cutoff per
    title (ordering, typically <=10), the same caveat this project
    already documents for knownForTitles (cinemorgue_person_import.py).
    category is read directly from the row rather than guessed from the
    title's name: archive_footage/self credits (documentaries,
    retrospectives, footage reuse) are kept in a separate bucket from
    ordinary actress/actor performances."""
    lombard_credits: dict[str, str] = {}  # tconst -> category
    for row, idx in read_tsv_rows("title.principals.tsv.gz"):
        if row[idx["nconst"]] == LOMBARD_NCONST:
            lombard_credits[row[idx["tconst"]]] = row[idx["category"]]

    basics: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t in lombard_credits and row[idx["titleType"]] in ALLOWED_TITLE_TYPES and t not in watched:
            basics[t] = {
                "primaryTitle": row[idx["primaryTitle"]],
                "startYear": nn(row[idx["startYear"]]),
                "titleType": row[idx["titleType"]],
            }

    out = []
    for t, b in basics.items():
        category = lombard_credits[t]
        is_performance = category in LOMBARD_PERFORMANCE_CATEGORIES
        out.append({
            "tconst": t, "title": b["primaryTitle"], "year": b["startYear"], "title_type": b["titleType"],
            "selection_reason": (
                "Carole Lombard principal acting credit (category=actress)" if is_performance
                else f"Carole Lombard credited as '{category}' (not an ordinary performance -- "
                     "archive footage or self-appearance, e.g. a documentary/retrospective)"
            ),
            "supporting_evidence": (
                f"IMDb title.principals.tsv.gz (pinned snapshot {PINNED_SNAPSHOT_ID}): nconst={LOMBARD_NCONST} "
                f"(Carole Lombard, 1908-1942, confirmed via name.basics birth/death years against a second, "
                f"unrelated same-name nconst) category={category}"
            ),
            "bucket": "carole_lombard_principal_credit" if is_performance else "carole_lombard_archive_or_self",
        })
    return out


def _wikidata_provenance_path(qid: str, suffix: str) -> str:
    os.makedirs(WIKIDATA_PROVENANCE_DIR, exist_ok=True)
    return os.path.join(WIKIDATA_PROVENANCE_DIR, f"{qid}_{suffix}")


def query_wikidata_genre(qid: str) -> list[dict]:
    # ORDER BY is required for a deterministic candidate manifest: WDQS
    # makes no ordering guarantee without it -- confirmed live, the
    # same code-identical query returned a different subset of matching
    # films across two back-to-back runs before this fix. Publication
    # date is deliberately left out of the query (it's multi-valued for
    # some films, which would turn LIMIT into a cross-product over
    # duplicate rows for the same film) -- year is backfilled from the
    # pinned local IMDb snapshot afterwards instead, same as every
    # other bucket, and the type gate is also applied there.
    sparql = f"""
    SELECT ?film ?filmLabel ?imdbId WHERE {{
      ?film wdt:P136 wd:{qid} .
      ?film wdt:P31/wdt:P279* wd:Q11424 .
      ?film wdt:P345 ?imdbId .
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
    }}
    ORDER BY ?imdbId
    LIMIT {WIKIDATA_QUERY_LIMIT}
    """
    r = requests.get(
        WIKIDATA_ENDPOINT, params={"query": sparql, "format": "json"},
        headers={"User-Agent": WIKIDATA_UA}, timeout=30,
    )
    r.raise_for_status()
    data = r.json()

    # Persist raw response + exact query text/params as provenance --
    # a saved HTTP response plus the literal query that produced it,
    # so "what Wikidata returned on this date" is independently
    # checkable later without re-querying a service whose live content
    # can change.
    fetched_at = datetime.now(timezone.utc).isoformat()
    with open(_wikidata_provenance_path(qid, "query.rq"), "w") as f:
        f.write(sparql)
    with open(_wikidata_provenance_path(qid, "response.json"), "w") as f:
        json.dump({"fetched_at": fetched_at, "endpoint": WIKIDATA_ENDPOINT, "response": data}, f, indent=2)

    seen: dict[str, dict] = {}
    for b in data["results"]["bindings"]:
        imdb_id = b.get("imdbId", {}).get("value")
        if not imdb_id or imdb_id in seen:
            continue
        seen[imdb_id] = {
            "qid": b["film"]["value"].rsplit("/", 1)[-1],
            "label": b.get("filmLabel", {}).get("value"),
            "imdb_id": imdb_id,
        }
    return list(seen.values())


def find_wikidata_sourced_candidates(bucket: str, qids: list[str], watched: set[str]) -> list[dict]:
    raw: list[dict] = []
    qid_by_imdb: dict[str, str] = {}
    for qid in qids:
        for f in query_wikidata_genre(qid):
            if f["imdb_id"] in watched:
                continue
            raw.append(f)
            qid_by_imdb[f["imdb_id"]] = qid
        time.sleep(1.5)

    wanted = {f["imdb_id"] for f in raw}
    basics: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t in wanted:
            basics[t] = {"startYear": nn(row[idx["startYear"]]), "titleType": row[idx["titleType"]]}

    out = []
    for f in raw:
        b = basics.get(f["imdb_id"])
        # The movie/tvMovie type gate applies here too (v1's confirmed
        # bug: tt0040261 "Daffy Dilly", titleType=short, was never
        # filtered) -- a title absent from the pinned snapshot's
        # title.basics at all is also excluded, never silently kept.
        if b is None or b["titleType"] not in ALLOWED_TITLE_TYPES:
            continue
        qid = qid_by_imdb[f["imdb_id"]]
        topic = "screwball comedy film" if bucket == "screwball_comedy_sourced" else "time travel film/time travel"
        out.append({
            "tconst": f["imdb_id"], "title": f["label"], "year": b["startYear"], "title_type": b["titleType"],
            "selection_reason": (
                f"Wikidata-sourced {('screwball comedy' if bucket == 'screwball_comedy_sourced' else 'time travel')} "
                "classification (not inferred from broad genre)"
            ),
            "supporting_evidence": (
                f"Wikidata {f['qid']}: wdt:P136 (genre) = wd:{qid} ({topic}); "
                f"IMDb titleType={b['titleType']} confirmed in pinned snapshot {PINNED_SNAPSHOT_ID}"
            ),
            "bucket": bucket,
        })
    return out


def find_horror_candidates(watched: set[str]) -> list[dict]:
    horror_tconsts: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        if row[idx["titleType"]] not in ALLOWED_TITLE_TYPES:
            continue
        genres = nn(row[idx["genres"]])
        if not genres or "Horror" not in genres.split(","):
            continue
        t = row[idx["tconst"]]
        if t in watched:
            continue
        horror_tconsts[t] = {
            "primaryTitle": row[idx["primaryTitle"]], "startYear": nn(row[idx["startYear"]]),
            "titleType": row[idx["titleType"]],
        }

    combined = []
    for row, idx in read_tsv_rows("title.ratings.tsv.gz"):
        t = row[idx["tconst"]]
        if t not in horror_tconsts:
            continue
        votes = int(row[idx["numVotes"]])
        if votes < HORROR_MIN_VOTES:
            continue
        combined.append({
            "tconst": t, "title": horror_tconsts[t]["primaryTitle"], "year": horror_tconsts[t]["startYear"],
            "title_type": horror_tconsts[t]["titleType"], "votes": votes, "rating": float(row[idx["averageRating"]]),
        })
    combined.sort(key=lambda r: r["votes"], reverse=True)
    out = []
    for f in combined[:HORROR_MAX_CANDIDATES]:
        out.append({
            **f,
            "selection_reason": "Horror genre, reserved for future protagonist/ending-survival review (Checkpoint C)",
            "supporting_evidence": (
                f"IMDb title.basics genres field (pinned snapshot {PINNED_SNAPSHOT_ID}) contains 'Horror'; "
                f"titleType={f['title_type']}; {f['votes']} votes, {f['rating']} avg rating "
                f"(>={HORROR_MIN_VOTES:,} votes threshold)"
            ),
            "bucket": "horror_for_survival_review",
        })
    return out


def cache_state(cur_sqlite, tconsts: list[str]) -> dict[str, dict]:
    """Per-source cache state using each source's OWN real status
    vocabulary (never a boolean "is it cached"):

      TMDB has no dedicated attempts table in this schema -- its states
      are read off title_enrichment directly: no row at all ->
      not_attempted; row present, tmdb_id NULL -> identity_unresolved;
      tmdb_id present, overview NULL -> identity_known (detail not
      actually fetched yet); tmdb_id present AND overview present ->
      detail_complete. There is no way to distinguish "never tried" a
      failed TMDB search from "no row at all" in this schema -- both
      report not_attempted, and that gap is reported honestly rather
      than papered over.

      Wikidata: title_enrichment.wikidata_id tells identity; the FULL
      pass (genres/awards/review-scores/themes/assessments) has its own
      durable table, title_wikidata_full_attempts, whose real statuses
      map directly: full_success_with_data -> detail_complete,
      full_success_empty -> completed_no_data, not_applicable ->
      identity_unresolved (the full pass has nothing to run against
      without an id), no row -> not_attempted.

      DDD / Cinemorgue: status in their own *_attempts tables maps
      directly -- matched -> detail_complete, no_match ->
      completed_no_data, no row -> not_attempted.
    """
    result = {t: {
        "tmdb": {"state": "not_attempted", "original_acquired_at": None},
        "wikidata": {"state": "not_attempted", "original_acquired_at": None},
        "ddd": {"state": "not_attempted", "original_acquired_at": None},
        "cinemorgue": {"state": "not_attempted", "original_acquired_at": None},
    } for t in tconsts}

    for i in range(0, len(tconsts), 500):
        chunk = tconsts[i:i + 500]
        ph = ",".join("?" * len(chunk))

        cur_sqlite.execute(
            f"SELECT tconst, tmdb_id, overview, wikidata_id, enriched_at FROM title_enrichment WHERE tconst IN ({ph})",
            chunk,
        )
        for t, tmdb_id, overview, wd_id, enriched_at in cur_sqlite.fetchall():
            if tmdb_id is not None and overview:
                result[t]["tmdb"] = {"state": "detail_complete", "original_acquired_at": enriched_at}
            elif tmdb_id is not None:
                result[t]["tmdb"] = {"state": "identity_known", "original_acquired_at": enriched_at}
            else:
                result[t]["tmdb"] = {"state": "identity_unresolved", "original_acquired_at": enriched_at}
            if wd_id:
                # Identity-only signal until the full-attempts table
                # (queried next) says more.
                result[t]["wikidata"] = {"state": "identity_known", "original_acquired_at": enriched_at}

        cur_sqlite.execute(
            f"SELECT tconst, status, completed_at FROM title_wikidata_full_attempts WHERE tconst IN ({ph})", chunk,
        )
        wd_full_map = {"full_success_with_data": "detail_complete",
                       "full_success_empty": "completed_no_data",
                       "not_applicable": "identity_unresolved"}
        for t, status, completed_at in cur_sqlite.fetchall():
            result[t]["wikidata"] = {"state": wd_full_map.get(status, status), "original_acquired_at": completed_at}

        cur_sqlite.execute(f"SELECT tconst, status, completed_at FROM title_ddd_attempts WHERE tconst IN ({ph})", chunk)
        ddd_map = {"matched": "detail_complete", "no_match": "completed_no_data"}
        for t, status, completed_at in cur_sqlite.fetchall():
            result[t]["ddd"] = {"state": ddd_map.get(status, status), "original_acquired_at": completed_at}

        cur_sqlite.execute(
            f"SELECT tconst, status, completed_at FROM title_cinemorgue_attempts WHERE tconst IN ({ph})", chunk,
        )
        cm_map = {"matched": "detail_complete", "no_match": "completed_no_data"}
        for t, status, completed_at in cur_sqlite.fetchall():
            result[t]["cinemorgue"] = {"state": cm_map.get(status, status), "original_acquired_at": completed_at}

    return result


NEEDS_WORK_STATES = {"not_attempted", "identity_unresolved", "identity_known"}


def planned_source_work(cache: dict) -> list[str]:
    """A source needs work unless it already has a REAL completed
    result (detail_complete or completed_no_data) -- identity_known
    alone (an id with no fetched payload) still counts as needing
    work, correcting v1's "tmdb_id/wikidata_id present = cached"
    conflation."""
    return [source for source, info in cache.items() if info["state"] in NEEDS_WORK_STATES]


def estimate_http_requests(manifest: list[dict]) -> dict:
    """Separate, clearly-labeled ESTIMATE (see
    HTTP_REQUESTS_PER_TITLE_ESTIMATE's docstring) -- titles-needing-work
    is a real count; requests-needed is a bounded guess, never conflated
    with it."""
    per_source_titles = {"tmdb": 0, "wikidata": 0, "ddd": 0}
    for e in manifest:
        for s in e["planned_source_work"]:
            if s in per_source_titles:
                per_source_titles[s] += 1
    estimate = {}
    for source, n_titles in per_source_titles.items():
        bounds = HTTP_REQUESTS_PER_TITLE_ESTIMATE[source]
        estimate[source] = {
            "titles_needing_work": n_titles,
            "estimated_requests_min": n_titles * bounds["min"],
            "estimated_requests_max": n_titles * bounds["max"],
        }
    return estimate


def build_manifest() -> list[dict]:
    conn = pg_conn()
    cur = conn.cursor()
    verify_pinned_snapshot(cur)
    watched = watched_tconsts_from_ledger(cur)
    director_names = shortlist_director_nconsts(cur)

    raw_candidates = (
        find_director_relation_candidates(director_names, watched)
        + find_lombard_candidates(watched)
        + find_wikidata_sourced_candidates("screwball_comedy_sourced", WIKIDATA_GENRE_QIDS["screwball_comedy_sourced"], watched)
        + find_wikidata_sourced_candidates("time_travel_sourced", WIKIDATA_GENRE_QIDS["time_travel_sourced"], watched)
        + find_horror_candidates(watched)
    )

    merged: dict[str, dict] = {}
    for c in raw_candidates:
        t = c["tconst"]
        if t not in merged:
            merged[t] = {
                "tconst": t, "title": c["title"], "year": c["year"], "title_type": c["title_type"],
                "buckets": [], "selection_reasons": [], "supporting_evidence": [],
            }
        merged[t]["buckets"].append(c["bucket"])
        merged[t]["selection_reasons"].append(c["selection_reason"])
        merged[t]["supporting_evidence"].append(c["supporting_evidence"])

    manifest = sorted(merged.values(), key=lambda e: e["tconst"])
    if len(manifest) > MAX_MANIFEST_SIZE:
        manifest = manifest[:MAX_MANIFEST_SIZE]

    import sqlite3
    sconn = sqlite3.connect(os.path.join(DATA_DIR, "film_completion.db"))
    cache = cache_state(sconn.cursor(), [e["tconst"] for e in manifest])
    for entry in manifest:
        entry["cache_state"] = cache[entry["tconst"]]
        entry["planned_source_work"] = planned_source_work(cache[entry["tconst"]])

    return manifest


def verify_full_manifest_stable(n_runs: int = 2) -> bool:
    """Rebuilds the manifest n_runs times and compares full CONTENTS
    (every field of every entry), not just the set of tconsts -- the
    controller's explicit correction: tconst-set equality alone does
    not prove the manifest itself is reproducible."""
    runs = [build_manifest() for _ in range(n_runs)]
    first = json.dumps(runs[0], sort_keys=True)
    return all(json.dumps(r, sort_keys=True) == first for r in runs[1:])


if __name__ == "__main__":
    out_path = sys.argv[1] if len(sys.argv) > 1 else "candidate_manifest_a2.json"
    manifest = build_manifest()
    with open(out_path, "w") as f:
        json.dump(manifest, f, indent=2)
    print(f"Wrote {len(manifest)} candidates to {out_path}", file=sys.stderr)

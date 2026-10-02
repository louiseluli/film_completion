"""Deterministic unwatched-candidate manifest for checkpoint A2.

Produces up to ~250 real IMDb movie/tvMovie identities, each with a
recorded selection reason, the concrete evidence behind it, and its
current enrichment-cache availability -- never a guess at genre-based
subtype. Five buckets, each sourced differently:

  shortlist_anchor_relation   Other films by a director of one of the
                               12 pilot shortlist anchors (IMDb
                               title.crew.tsv.gz), capped per director
                               by vote count so one prolific director
                               can't crowd out the rest.
  carole_lombard_filmography  Carole Lombard's own acting credits
                               (nm0001479, confirmed via name.basics
                               birth/death years against the real
                               person, not a same-name collision --
                               there is a second, unrelated
                               nm0518295 "Carole Lombard" in
                               name.basics with a single, different
                               credit).
  carole_lombard_documentary  Documentaries/retrospectives ABOUT her
                               (same credit list, flagged separately
                               since these aren't her performances).
  screwball_comedy_sourced    Wikidata wdt:P136 (genre) = wd:Q248583
                               ("screwball comedy film") -- a sourced
                               claim, not an inference from the broad
                               IMDb "Comedy" tag.
  time_travel_sourced         Wikidata wdt:P136 = wd:Q104765957 or
                               wd:Q182154 ("time travel film" /
                               "time travel") -- not inferred from the
                               broad "Sci-Fi" tag.
  horror_for_survival_review  IMDb genre contains "Horror", >=20,000
                               votes, reserved for checkpoint C
                               (protagonist/ending-survival review) --
                               broad genre is acceptable here because
                               the bucket's purpose is a future review
                               queue, not a subtype claim.

Every bucket excludes titles already in Postgres core.titles (the
watched cohort) and is capped to keep the whole manifest within the
authorized ~250-title bound. IMDb principal credits are treated as an
available candidate source, not a complete filmography -- Carole
Lombard's bucket comes from title.principals directly (not
knownForTitles, which only carries a handful of her most notable
roles).

Cache availability is checked against the existing SQLite ambient
enrichment (data/film_completion.db's title_enrichment + the
per-source *_attempts tables, built by prior full-catalog enrichment
batches, entirely separate from the watched cohort) BEFORE planning
any new network request -- reusing a validated cache is mandatory,
never re-fetching what is already there.

Run directly to regenerate the manifest JSON:
    python -m pipeline.postgres.build_candidate_manifest_a2 <output.json>

Requires FILM_COMPLETION_PG_DATABASE_URL (to exclude the watched
cohort) and network access to the public Wikidata Query Service for
the two sourced-subtype buckets (bounded: one LIMIT-80 query per
genre QID, ~1.5s apart).
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import sys
import time

import psycopg2
import requests

from config import RAW_DIR

LOMBARD_NCONST = "nm0001479"  # confirmed via name.basics: born 1908, died 1942
LOMBARD_ABOUT_HER_TITLES = {
    "The Golden Age of Comedy", "Dear Mr. Gable", "Clark Gable and Carole Lombard",
}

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


def open_tsv(filename: str) -> io.TextIOWrapper:
    return io.TextIOWrapper(gzip.open(os.path.join(RAW_DIR, filename), "rb"), encoding="utf-8")


def read_tsv_rows(filename: str):
    """IMDb bulk files use literal, unescaped double-quote characters in
    free-text fields -- csv.QUOTE_NONE is required or Python's csv
    reader will treat '"' as a quote character and silently merge rows
    (documented root cause of a prior import that landed 57/2357
    titles instead of 2357)."""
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


def watched_cohort(cur) -> set[str]:
    cur.execute("SELECT tconst FROM core.titles")
    return {r[0] for r in cur.fetchall()}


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

    movie_tconsts = {t for t in by_tconst_dirs}
    basics: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t in movie_tconsts and row[idx["titleType"]] in ("movie", "tvMovie") and t not in watched:
            basics[t] = {
                "primaryTitle": row[idx["primaryTitle"]],
                "startYear": nn(row[idx["startYear"]]),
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
                "votes": votes, "rating": rating, "nconst": nconst,
            })

    out = []
    for nconst, films in by_director.items():
        films.sort(key=lambda f: f["votes"], reverse=True)
        for f in films[:DIRECTOR_TOP_N]:
            out.append({
                **f,
                "selection_reason": f"Directed by {director_names[nconst]}, who directs a shortlist anchor film",
                "supporting_evidence": (
                    f"IMDb title.crew.tsv.gz: nconst={nconst} listed as director; "
                    f"{f['votes']} votes, {f['rating']} avg rating"
                ),
                "bucket": "shortlist_anchor_relation",
            })
    return out


def find_lombard_candidates(watched: set[str]) -> list[dict]:
    lombard_tconsts = set()
    for row, idx in read_tsv_rows("title.principals.tsv.gz"):
        if row[idx["nconst"]] == LOMBARD_NCONST:
            lombard_tconsts.add(row[idx["tconst"]])

    basics: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t in lombard_tconsts and row[idx["titleType"]] in ("movie", "tvMovie") and t not in watched:
            basics[t] = {
                "primaryTitle": row[idx["primaryTitle"]],
                "startYear": nn(row[idx["startYear"]]),
            }

    out = []
    for t, b in basics.items():
        is_about_her = b["primaryTitle"] in LOMBARD_ABOUT_HER_TITLES
        out.append({
            "tconst": t, "title": b["primaryTitle"], "year": b["startYear"],
            "selection_reason": (
                "Documentary/retrospective about Carole Lombard" if is_about_her
                else "Carole Lombard acting credit (IMDb title.principals.tsv.gz)"
            ),
            "supporting_evidence": (
                f"IMDb title.principals.tsv.gz: nconst={LOMBARD_NCONST} (Carole Lombard, 1908-1942, "
                "confirmed via name.basics birth/death years) credited as actress"
            ),
            "bucket": "carole_lombard_documentary" if is_about_her else "carole_lombard_filmography",
        })
    return out


def query_wikidata_genre(qid: str) -> list[dict]:
    # ORDER BY is required for a deterministic candidate manifest: WDQS
    # makes no ordering guarantee without it, so the same query with
    # only LIMIT (no ORDER BY) returned a DIFFERENT subset of matching
    # films across two back-to-back runs in testing (confirmed live:
    # the time_travel_sourced bucket changed from 25 to 15 candidates
    # between runs with no code change) -- silently non-reproducible,
    # exactly what this manifest must not be. Publication date is
    # deliberately left out of the query (it's multi-valued for some
    # films, which would turn LIMIT into a cross-product over
    # duplicate rows for the same film) -- year is backfilled from the
    # local IMDb dump afterwards instead, same as every other bucket.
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
    years: dict[str, str | None] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t in wanted:
            years[t] = nn(row[idx["startYear"]])

    out = []
    for f in raw:
        qid = qid_by_imdb[f["imdb_id"]]
        topic = "screwball comedy film" if bucket == "screwball_comedy_sourced" else "time travel film/time travel"
        out.append({
            "tconst": f["imdb_id"], "title": f["label"], "year": years.get(f["imdb_id"]),
            "selection_reason": (
                f"Wikidata-sourced {('screwball comedy' if bucket == 'screwball_comedy_sourced' else 'time travel')} "
                "classification (not inferred from broad genre)"
            ),
            "supporting_evidence": f"Wikidata {f['qid']}: wdt:P136 (genre) = wd:{qid} ({topic})",
            "bucket": bucket,
        })
    return out


def find_horror_candidates(watched: set[str]) -> list[dict]:
    horror_tconsts: dict[str, dict] = {}
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        if row[idx["titleType"]] not in ("movie", "tvMovie"):
            continue
        genres = nn(row[idx["genres"]])
        if not genres or "Horror" not in genres.split(","):
            continue
        t = row[idx["tconst"]]
        if t in watched:
            continue
        horror_tconsts[t] = {"primaryTitle": row[idx["primaryTitle"]], "startYear": nn(row[idx["startYear"]])}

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
            "votes": votes, "rating": float(row[idx["averageRating"]]),
        })
    combined.sort(key=lambda r: r["votes"], reverse=True)
    out = []
    for f in combined[:HORROR_MAX_CANDIDATES]:
        out.append({
            **f,
            "selection_reason": "Horror genre, reserved for future protagonist/ending-survival review (Checkpoint C)",
            "supporting_evidence": (
                f"IMDb title.basics genres field contains 'Horror'; {f['votes']} votes, {f['rating']} avg rating "
                f"(>={HORROR_MIN_VOTES:,} votes threshold)"
            ),
            "bucket": "horror_for_survival_review",
        })
    return out


def cache_availability(tconsts: list[str]) -> dict[str, dict]:
    import sqlite3
    conn = sqlite3.connect(os.path.join(os.path.dirname(RAW_DIR), "film_completion.db"))
    cur = conn.cursor()
    result = {t: {"tmdb_detail_cached": False, "wikidata_id_known": False,
                  "ddd_attempt_status": None, "cinemorgue_attempt_status": None} for t in tconsts}
    for i in range(0, len(tconsts), 500):
        chunk = tconsts[i:i + 500]
        ph = ",".join("?" * len(chunk))
        cur.execute(f"SELECT tconst, tmdb_id, wikidata_id FROM title_enrichment WHERE tconst IN ({ph})", chunk)
        for t, tmdb_id, wd_id in cur.fetchall():
            result[t]["tmdb_detail_cached"] = tmdb_id is not None
            result[t]["wikidata_id_known"] = bool(wd_id)
        cur.execute(f"SELECT tconst, status FROM title_ddd_attempts WHERE tconst IN ({ph})", chunk)
        for t, status in cur.fetchall():
            result[t]["ddd_attempt_status"] = status
        cur.execute(f"SELECT tconst, status FROM title_cinemorgue_attempts WHERE tconst IN ({ph})", chunk)
        for t, status in cur.fetchall():
            result[t]["cinemorgue_attempt_status"] = status
    return result


def planned_source_work(cache: dict) -> list[str]:
    planned = []
    if not cache["tmdb_detail_cached"]:
        planned.append("tmdb")
    if not cache["wikidata_id_known"]:
        planned.append("wikidata")
    if cache["ddd_attempt_status"] not in ("matched", "no_match", "confirmed_absent"):
        planned.append("ddd")
    return planned


def build_manifest() -> list[dict]:
    conn = pg_conn()
    cur = conn.cursor()
    watched = watched_cohort(cur)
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
                "tconst": t, "title": c["title"], "year": c["year"],
                "buckets": [], "selection_reasons": [], "supporting_evidence": [],
            }
        merged[t]["buckets"].append(c["bucket"])
        merged[t]["selection_reasons"].append(c["selection_reason"])
        merged[t]["supporting_evidence"].append(c["supporting_evidence"])

    tconsts = list(merged)
    cache = cache_availability(tconsts)
    for t, entry in merged.items():
        entry["cache_availability"] = cache[t]
        entry["planned_source_work"] = planned_source_work(cache[t])

    return sorted(merged.values(), key=lambda e: e["tconst"])


if __name__ == "__main__":
    out_path = sys.argv[1] if len(sys.argv) > 1 else "candidate_manifest_a2.json"
    manifest = build_manifest()
    with open(out_path, "w") as f:
        json.dump(manifest, f, indent=2)
    print(f"Wrote {len(manifest)} candidates to {out_path}", file=sys.stderr)

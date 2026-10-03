"""Authoritative source-coverage report for checkpoint A2 -- queries
ONLY film_completion_v2 (Postgres), never SQLite, for the headline
numbers. SQLite's ambient cache is read here ONLY to report whether it
ever disagrees with what actually landed in Postgres (acquired-in-cache
vs successfully-imported are different claims; a title can be fully
enriched in the legacy SQLite cache and still have failed to sync, and
that gap must be visible, not silently absorbed into "done").

Reports watched and candidate cohorts SEPARATELY throughout -- never a
combined count that would hide which population a number describes.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

import psycopg2

from config import DATA_DIR


def pg_conn():
    return psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])


def sqlite_conn():
    return sqlite3.connect(os.path.join(DATA_DIR, "film_completion.db"))


def _tmdb_wikidata_ddd_counts(cur, tconsts: list[str]) -> dict:
    """TMDB identity and detail live in two SEPARATE tables
    (enrichment.tmdb_identity.resolution_state: matched / no_match /
    needs_reevaluation; enrichment.tmdb_detail: a row only for matched
    identities) -- an earlier version of this query joined them
    incorrectly and double-counted titles under both
    'identity_unresolved' and a separately-computed 'not_attempted',
    overstating the watched cohort's total by 18 (exactly the
    needs_reevaluation titles, confirmed by re-deriving the counts
    directly from resolution_state instead of inferring them from
    overview presence alone). Buckets below are mutually exclusive by
    construction (one CASE over one LEFT JOIN), verified to sum to
    len(tconsts) exactly."""
    out = {}
    cur.execute(
        "SELECT CASE "
        "  WHEN ti.resolution_state = 'matched' AND d.overview IS NOT NULL AND d.overview != '' THEN 'detail_complete' "
        "  WHEN ti.resolution_state = 'matched' THEN 'matched_detail_incomplete' "
        "  WHEN ti.resolution_state = 'no_match' THEN 'no_match' "
        "  WHEN ti.resolution_state = 'needs_reevaluation' THEN 'needs_reevaluation' "
        "  WHEN ti.resolution_state IS NULL THEN 'not_attempted' "
        "  ELSE ti.resolution_state END AS state, COUNT(*) "
        "FROM (SELECT unnest(%s::text[]) AS tconst) want "
        "LEFT JOIN enrichment.tmdb_identity ti ON ti.tconst = want.tconst "
        "LEFT JOIN enrichment.tmdb_detail d ON d.tconst = want.tconst "
        "GROUP BY 1", (tconsts,),
    )
    out["tmdb"] = dict(cur.fetchall())
    assert sum(out["tmdb"].values()) == len(tconsts), "tmdb buckets must be mutually exclusive and exhaustive"

    cur.execute(
        "SELECT resolution_state, COUNT(*) FROM enrichment.wikidata_facts WHERE tconst = ANY(%s) GROUP BY 1",
        (tconsts,),
    )
    out["wikidata"] = dict(cur.fetchall())
    cur.execute(
        "SELECT COUNT(*) FROM (SELECT unnest(%s::text[]) AS tconst) want "
        "WHERE tconst NOT IN (SELECT tconst FROM enrichment.wikidata_facts)", (tconsts,),
    )
    out["wikidata"]["not_attempted"] = cur.fetchone()[0]
    assert sum(out["wikidata"].values()) == len(tconsts), "wikidata buckets must be mutually exclusive and exhaustive"

    cur.execute(
        "SELECT resolution_state, COUNT(*) FROM enrichment.ddd_content WHERE tconst = ANY(%s) GROUP BY 1",
        (tconsts,),
    )
    out["ddd"] = dict(cur.fetchall())
    cur.execute(
        "SELECT COUNT(*) FROM (SELECT unnest(%s::text[]) AS tconst) want "
        "WHERE tconst NOT IN (SELECT tconst FROM enrichment.ddd_content)", (tconsts,),
    )
    out["ddd"]["not_attempted"] = cur.fetchone()[0]
    assert sum(out["ddd"].values()) == len(tconsts), "ddd buckets must be mutually exclusive and exhaustive"
    return out


def _cinemorgue_film_vs_actor_page_breakdown(cur, tconsts: list[str]) -> dict:
    """Splits the raw cinemorgue.title_snapshot_attempts.coverage_state
    (not the collapsed six-state view) specifically to separate
    film-page-sourced incompleteness (processing_incomplete -- the
    title's OWN page was matched but not fully processed) from
    actor-page-sourced evidence with no film-page match at all
    (person_claims_only -- the title's own page was never matched, but
    a cast member's PERSON page mentions it by name). A matched film
    page or a parsed actor-page claim establishes coverage for exactly
    what it covers, never the other."""
    cur.execute(
        "SELECT coverage_state, COUNT(*) FROM cinemorgue.title_snapshot_attempts WHERE tconst = ANY(%s) GROUP BY 1",
        (tconsts,),
    )
    return dict(cur.fetchall())


def _cinemorgue_counts(cur, tconsts: list[str]) -> dict:
    """The six-state canonical vocabulary (reporting.title_cinemorgue_status,
    migration 031) -- never a raw matched/unmatched boolean. A matched
    page or a parsed claim does NOT by itself mean the title's actor
    identities are fully resolved; 'complete' requires that."""
    cur.execute(
        "SELECT status, COUNT(*) FROM reporting.title_cinemorgue_status WHERE tconst = ANY(%s) GROUP BY status",
        (tconsts,),
    )
    found = dict(cur.fetchall())
    cur.execute(
        "SELECT COUNT(*) FROM (SELECT unnest(%s::text[]) AS tconst) want "
        "WHERE tconst NOT IN (SELECT tconst FROM reporting.title_cinemorgue_status)", (tconsts,),
    )
    found["not_checked_no_attempt_record"] = cur.fetchone()[0]
    assert sum(found.values()) == len(tconsts), "cinemorgue buckets must be mutually exclusive and exhaustive"
    found["raw_coverage_state_film_vs_actor_page"] = _cinemorgue_film_vs_actor_page_breakdown(cur, tconsts)
    return found


def _postgres_vs_sqlite_discrepancies(pg_cur, sqlite_cur, tconsts: list[str]) -> dict:
    """Titles where the legacy SQLite ambient cache has real data that
    never made it into Postgres -- 'acquired in the cache' is not the
    same claim as 'successfully imported,' and this is the check that
    tells them apart rather than assuming sync always succeeds."""
    ph = ",".join("?" * len(tconsts))

    sqlite_cur.execute(
        f"SELECT tconst FROM title_enrichment WHERE tconst IN ({ph}) AND overview IS NOT NULL AND overview != ''",
        tconsts,
    )
    sqlite_has_tmdb = {r[0] for r in sqlite_cur.fetchall()}
    pg_cur.execute(
        "SELECT tconst FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND overview IS NOT NULL AND overview != ''",
        (tconsts,),
    )
    pg_has_tmdb = {r[0] for r in pg_cur.fetchall()}

    sqlite_cur.execute(
        f"SELECT tconst FROM title_wikidata_full_attempts WHERE tconst IN ({ph}) AND status='full_success_with_data'",
        tconsts,
    )
    sqlite_has_wikidata = {r[0] for r in sqlite_cur.fetchall()}
    pg_cur.execute(
        "SELECT tconst FROM enrichment.wikidata_facts WHERE tconst = ANY(%s) AND resolution_state='full_success_with_data'",
        (tconsts,),
    )
    pg_has_wikidata = {r[0] for r in pg_cur.fetchall()}

    sqlite_cur.execute(
        f"SELECT tconst FROM title_ddd_attempts WHERE tconst IN ({ph}) AND status='matched'", tconsts,
    )
    sqlite_has_ddd = {r[0] for r in sqlite_cur.fetchall()}
    pg_cur.execute(
        "SELECT tconst FROM enrichment.ddd_content WHERE tconst = ANY(%s) AND resolution_state='matched'",
        (tconsts,),
    )
    pg_has_ddd = {r[0] for r in pg_cur.fetchall()}

    return {
        "tmdb_in_sqlite_cache_not_in_postgres": sorted(sqlite_has_tmdb - pg_has_tmdb),
        "wikidata_in_sqlite_cache_not_in_postgres": sorted(sqlite_has_wikidata - pg_has_wikidata),
        "ddd_in_sqlite_cache_not_in_postgres": sorted(sqlite_has_ddd - pg_has_ddd),
    }


def build_report(candidate_tconsts: list[str]) -> dict:
    pconn = pg_conn()
    pcur = pconn.cursor()
    sconn = sqlite_conn()
    scur = sconn.cursor()

    pcur.execute("SELECT DISTINCT tconst FROM personal.watch_sessions")
    watched_tconsts = [r[0] for r in pcur.fetchall()]

    report = {
        "watched": {
            "count": len(watched_tconsts),
            "sources": _tmdb_wikidata_ddd_counts(pcur, watched_tconsts),
            "cinemorgue": _cinemorgue_counts(pcur, watched_tconsts),
        },
        "candidates": {
            "count": len(candidate_tconsts),
            "sources": _tmdb_wikidata_ddd_counts(pcur, candidate_tconsts),
            "cinemorgue": _cinemorgue_counts(pcur, candidate_tconsts),
        },
        "cache_vs_postgres_discrepancies": {
            "watched": _postgres_vs_sqlite_discrepancies(pcur, scur, watched_tconsts),
            "candidates": _postgres_vs_sqlite_discrepancies(pcur, scur, candidate_tconsts),
        },
    }
    return report


if __name__ == "__main__":
    manifest_path = sys.argv[1] if len(sys.argv) > 1 else "pipeline/postgres/candidate_manifest_a2.json"
    with open(manifest_path) as f:
        manifest = json.load(f)
    report = build_report([e["tconst"] for e in manifest])
    print(json.dumps(report, indent=2, default=str))

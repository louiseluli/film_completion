"""Backfills enrichment.tmdb_detail.release_status (migration 042) --
deliberately a standalone, Postgres-only tool rather than a change to
pipeline/enrich.py's SQLite persistence: production SQLite schema is
frozen at version 6, so this field is never written there. New
persistent data belongs in Postgres going forward (per the standing
"legacy SQLite is a read-only cache" rule); this is the first field
that only ever exists on the Postgres side.

Confirmed need: tt32094399 ("Gods Unknown") and tt1667308 ("Sugar
Bandits") both have null start_year, null runtime, and zero votes
everywhere -- indistinguishable, under the old schema, from a real but
obscure released film. TMDB's own /movie/{id} response actually says
"Canceled" and "Planned" respectively; this tool fetches and persists
that field directly, bounded to an explicit tconst list, reusing
enrich.py's existing rate-limited _tmdb_get (shared backoff state, so
this respects the same cooldown as every other TMDB caller)."""
from __future__ import annotations

import os
import sys
import time

import psycopg2
import psycopg2.extras

from pipeline.enrich import _tmdb_get


def pg_conn():
    return psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])


def backfill_release_status(conn, tconsts: list[str]) -> dict:
    cur = conn.cursor()
    cur.execute(
        "SELECT tconst, tmdb_id FROM enrichment.tmdb_identity "
        "WHERE tconst = ANY(%s) AND tmdb_id IS NOT NULL", (tconsts,),
    )
    tmdb_id_by_t = dict(cur.fetchall())

    cur.execute(
        "SELECT tconst FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND release_status IS NOT NULL",
        (tconsts,),
    )
    already_known = {r[0] for r in cur.fetchall()}

    to_fetch = {t: tid for t, tid in tmdb_id_by_t.items() if t not in already_known}
    results, failures = {}, []
    for tconst, tmdb_id in to_fetch.items():
        data = _tmdb_get(f"https://api.themoviedb.org/3/movie/{tmdb_id}", f"/movie/{tmdb_id} (release_status backfill)")
        if data is None:
            failures.append(tconst)
            continue
        status = data.get("status")
        results[tconst] = status
        time.sleep(0.05)

    if results:
        psycopg2.extras.execute_values(
            cur, "UPDATE enrichment.tmdb_detail AS d SET release_status = v.release_status "
            "FROM (VALUES %s) AS v(tconst, release_status) WHERE d.tconst = v.tconst",
            list(results.items()),
        )
        conn.commit()

    return {
        "requested": len(tconsts), "already_known": len(already_known),
        "no_tmdb_identity": len(tconsts) - len(tmdb_id_by_t) - len(already_known),
        "fetched": len(results), "source_failures": failures,
        "by_status": {s: sum(1 for v in results.values() if v == s) for s in set(results.values())},
    }


if __name__ == "__main__":
    import json
    tconsts = sys.argv[1:]
    if not tconsts:
        print("usage: python -m pipeline.postgres.tmdb_release_status tt0000001 tt0000002 ...", file=sys.stderr)
        sys.exit(1)
    conn = pg_conn()
    report = backfill_release_status(conn, tconsts)
    print(json.dumps(report, indent=2))

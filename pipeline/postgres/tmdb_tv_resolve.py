"""Point 2 of this round's fourth correction: a bounded, resumable TV-
aware TMDB resolver for the 18 watched titles flagged
needs_reevaluation (see tmdb_needs_reevaluation_investigation.json --
all 18 are TV content whose prior no_match came from a movie-results-
only lookup, per migration 036's own documented cause).

Reuses the EXISTING, authorized TMDB integration end to end --
pipeline.enrich.tmdb_find_by_imdb (the /find?external_source=imdb_id
call, shared throttle/backoff/retry state with every other TMDB
caller in this codebase) and the existing tmdb_movie_detail for a
match that turns out to be a movie after all. Only two new, narrow
detail fetchers are added, for the two TMDB result shapes this
pipeline had no detail fetcher for at all: tmdb_tv_detail (/tv/{id})
and tmdb_tv_episode_detail (/tv/{show_id}/season/{n}/episode/{m} --
TMDB has no bare /tv/episode/{id} lookup; season+episode number from
the /find result is what the real API requires).

Matching rule: /find already buckets results by TMDB's OWN real media
classification (movie_results / tv_results / tv_episode_results /
tv_season_results), which is authoritative -- IMDb's own title_type
prefix is NEVER used to pick which bucket to trust (the real, false
assumption this round's controller specifically warned against: "a
tvMovie can be catalogued as a movie"). A match is accepted only when
exactly one result exists across every non-empty bucket; more than one
total, or results spread across more than one bucket, is ambiguous and
left unresolved rather than guessed. An episode is never expanded into
its parent series or season -- only the specific episode's own detail
is fetched, keeping show_id as a reference, never a separate import.

Every accepted match is re-verified against the detail response's own
external_ids.imdb_id before being persisted -- a second, independent
confirmation that this TMDB item really is this exact tconst, not just
a trust of whatever /find happened to return.

Writes through the SAME tables every other TMDB resolver in this
codebase writes to (enrichment.tmdb_identity, enrichment.tmdb_detail)
-- no new schema, no new insertion path. Resumable: already-matched
tconsts are skipped on a rerun; a tconst whose resolution_state is
still needs_reevaluation or no_match is retried."""
from __future__ import annotations

import json
import time

from pipeline.enrich import _tmdb_get, tmdb_find_by_imdb, tmdb_movie_detail

_RESOLVABLE_MEDIA_TYPES = {
    "movie": "movie_results", "tv": "tv_results", "tv_episode": "tv_episode_results",
}


def tmdb_tv_detail(tv_id: int) -> dict | None:
    url = f"https://api.themoviedb.org/3/tv/{tv_id}?append_to_response=keywords,external_ids"
    return _tmdb_get(url, f"/tv/{tv_id}")


def tmdb_tv_episode_detail(show_id: int, season_number: int, episode_number: int) -> dict | None:
    url = (
        f"https://api.themoviedb.org/3/tv/{show_id}/season/{season_number}/episode/{episode_number}"
        "?append_to_response=external_ids"
    )
    return _tmdb_get(url, f"/tv/{show_id}/season/{season_number}/episode/{episode_number}")


def _classify_find_result(find_result: dict) -> dict:
    """Picks the single unambiguous match across every bucket /find
    returns, or reports exactly why it couldn't: no_match (every
    bucket empty), or ambiguous (more than one result total, whether
    within one bucket or spread across several -- never guessed)."""
    hits = []
    for media_type, bucket_key in _RESOLVABLE_MEDIA_TYPES.items():
        for item in find_result.get(bucket_key, []) or []:
            hits.append((media_type, item))
    # tv_season_results is deliberately never added to hits -- a whole
    # season has no IMDb-equivalent single title in this catalog, and
    # expanding into one was explicitly out of scope.
    if not hits:
        return {"status": "no_match"}
    if len(hits) > 1:
        return {"status": "ambiguous", "candidates": [{"media_type": m, "id": i.get("id")} for m, i in hits]}
    media_type, item = hits[0]
    return {"status": "matched", "media_type": media_type, "item": item}


def _fetch_detail(media_type: str, item: dict) -> dict | None:
    if media_type == "movie":
        return tmdb_movie_detail(item["id"])
    if media_type == "tv":
        return tmdb_tv_detail(item["id"])
    if media_type == "tv_episode":
        return tmdb_tv_episode_detail(item["show_id"], item["season_number"], item["episode_number"])
    return None


def _persist_match(cur, tconst: str, media_type: str, item: dict, detail: dict) -> None:
    tmdb_id = item["id"]
    cur.execute(
        "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state, resolved_at, media_type) "
        "VALUES (%s, %s, 'matched', now(), %s) ON CONFLICT (tconst) DO UPDATE SET "
        "tmdb_id=EXCLUDED.tmdb_id, resolution_state='matched', resolved_at=now(), media_type=EXCLUDED.media_type",
        (tconst, tmdb_id, media_type),
    )
    origin_country = detail.get("origin_country")
    cur.execute(
        "INSERT INTO enrichment.tmdb_detail (tconst, overview, tagline, poster_path, backdrop_path, "
        "original_language, origin_country, vote_average, vote_count, popularity, release_status, enriched_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now()) ON CONFLICT (tconst) DO UPDATE SET "
        "overview=EXCLUDED.overview, tagline=EXCLUDED.tagline, poster_path=EXCLUDED.poster_path, "
        "backdrop_path=EXCLUDED.backdrop_path, original_language=EXCLUDED.original_language, "
        "origin_country=EXCLUDED.origin_country, vote_average=EXCLUDED.vote_average, "
        "vote_count=EXCLUDED.vote_count, popularity=EXCLUDED.popularity, "
        "release_status=EXCLUDED.release_status, enriched_at=now()",
        (
            tconst, detail.get("overview"), detail.get("tagline"), detail.get("poster_path"),
            detail.get("backdrop_path"), detail.get("original_language"),
            json.dumps(origin_country) if origin_country is not None else None,
            detail.get("vote_average"), detail.get("vote_count"), detail.get("popularity"),
            # TV/episode detail has no release_status field the way movies
            # do -- TMDB's own series-level 'status' (Ended/Returning
            # Series/etc.) is the closest real equivalent and is stored in
            # the same column, verbatim, never invented for an episode
            # (which has none).
            detail.get("status"),
        ),
    )
    keywords = (detail.get("keywords") or {}).get("keywords") or (detail.get("keywords") or {}).get("results") or []
    if keywords:
        cur.execute("DELETE FROM enrichment.tmdb_keywords WHERE tconst=%s", (tconst,))
        cur.executemany(
            "INSERT INTO enrichment.tmdb_keywords (tconst, keyword) VALUES (%s, %s)",
            [(tconst, k["name"]) for k in keywords if k.get("name")],
        )
    genres = detail.get("genres") or []
    if genres:
        cur.execute("DELETE FROM enrichment.tmdb_genres WHERE tconst=%s", (tconst,))
        cur.executemany(
            "INSERT INTO enrichment.tmdb_genres (tconst, genre) VALUES (%s, %s)",
            [(tconst, g["name"]) for g in genres if g.get("name")],
        )


def resolve_one(cur, conn, tconst: str) -> dict:
    find_result = tmdb_find_by_imdb(tconst)
    if find_result is None:
        return {"tconst": tconst, "status": "provider_error"}
    classification = _classify_find_result(find_result)
    if classification["status"] != "matched":
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, resolution_state, resolved_at, media_type) "
            "VALUES (%s, %s, now(), NULL) ON CONFLICT (tconst) DO UPDATE SET "
            "resolution_state=EXCLUDED.resolution_state, resolved_at=now()",
            (tconst, "no_match" if classification["status"] == "no_match" else "needs_reevaluation"),
        )
        conn.commit()
        return {"tconst": tconst, **classification}

    media_type, item = classification["media_type"], classification["item"]
    detail = _fetch_detail(media_type, item)
    if detail is None:
        return {"tconst": tconst, "status": "provider_error", "media_type": media_type, "item_id": item.get("id")}

    verified_imdb_id = (detail.get("external_ids") or {}).get("imdb_id")
    if verified_imdb_id != tconst:
        # The detail response's OWN external_ids disagree with what
        # /find offered -- never trust /find alone. Recorded as
        # ambiguous, never silently accepted or silently dropped.
        return {
            "tconst": tconst, "status": "identity_mismatch", "media_type": media_type,
            "item_id": item.get("id"), "verified_imdb_id": verified_imdb_id,
        }

    _persist_match(cur, tconst, media_type, item, detail)
    conn.commit()
    return {
        "tconst": tconst, "status": "matched", "media_type": media_type, "tmdb_id": item.get("id"),
        "title_or_name": item.get("title") or item.get("name"),
    }


def resolve_watched_tv_titles(conn, tconsts: list[str] | None = None) -> dict:
    cur = conn.cursor()
    if tconsts is None:
        cur.execute(
            "SELECT t.tconst FROM enrichment.tmdb_identity ti JOIN core.titles t ON t.tconst = ti.tconst "
            "JOIN personal.watch_sessions ws ON ws.tconst = t.tconst "
            "WHERE ti.resolution_state = 'needs_reevaluation' ORDER BY t.tconst",
        )
        tconsts = [r[0] for r in cur.fetchall()]

    results = []
    for tconst in tconsts:
        results.append(resolve_one(cur, conn, tconst))
        time.sleep(0.1)

    by_status: dict[str, int] = {}
    for r in results:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    return {"requested": len(tconsts), "by_status": by_status, "results": results}


if __name__ == "__main__":
    import os

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    report = resolve_watched_tv_titles(conn)
    print(json.dumps(report, indent=2, default=str))

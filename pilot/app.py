"""Read-only recommendation pilot -- a completely separate FastAPI app
from server.py, on its own port, talking directly to film_completion_v2
via the `film_completion_app` role. Never imports recommender.py or
server.py. The only write path is personal.watch_reactions, through
pilot/reactions.py's wrapper over the existing, already-tested store.

Run with: uvicorn pilot.app:app --port 8100
"""
from __future__ import annotations

import os
from contextlib import contextmanager

import psycopg2
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from pilot.dedup import exclude_anchor_and_duplicate_titles
from pilot.explain import explanation_text, shared_features
from pilot.reactions import LABEL_TO_FEELING, get_reaction, save_reaction
from pilot.shortlist import select_shortlist
from pilot.similarity import SimilarityEngine

app = FastAPI(title="Film Completion -- Recommendation Pilot (read-only, watched-only)")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


@contextmanager
def get_conn():
    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    try:
        yield conn
    finally:
        conn.close()


def latest_build_id(cur) -> str:
    cur.execute("SELECT build_id FROM features.feature_builds WHERE status='complete' ORDER BY completed_at DESC LIMIT 1")
    row = cur.fetchone()
    if row is None:
        raise HTTPException(500, "No complete feature build available.")
    return row[0]


def title_display(cur, tconst: str) -> dict:
    cur.execute(
        "SELECT primary_title, start_year, runtime_minutes, title_type FROM core.titles WHERE tconst=%s",
        (tconst,),
    )
    base = cur.fetchone()
    if base is None:
        raise HTTPException(404, f"Unknown tconst {tconst}")
    primary_title, start_year, runtime_minutes, title_type = base

    cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst=%s ORDER BY rank", (tconst,))
    imdb_genres = [r[0] for r in cur.fetchall()]

    cur.execute(
        "SELECT p.nconst, p.primary_name FROM core.title_crew_members c "
        "JOIN core.persons p ON p.nconst=c.nconst WHERE c.tconst=%s AND c.role='director'", (tconst,),
    )
    directors = [{"nconst": r[0], "name": r[1]} for r in cur.fetchall()]

    # Extended genres/themes/keywords are TMDB/Wikidata-sourced --
    # displayed separately from IMDb's own genres, with their source
    # labeled, never merged into the canonical IMDb fields.
    cur.execute("SELECT genre, 'tmdb' AS src FROM enrichment.tmdb_genres WHERE tconst=%s "
                "UNION ALL SELECT genre_label, 'wikidata' FROM enrichment.wikidata_genres WHERE tconst=%s",
                (tconst, tconst))
    extended_genres = [{"label": r[0], "source": r[1]} for r in cur.fetchall()]

    cur.execute("SELECT theme_label, theme_source FROM enrichment.wikidata_themes WHERE tconst=%s", (tconst,))
    themes = [{"label": r[0], "source": r[1]} for r in cur.fetchall()]

    # Cinemorgue status, kept distinguishable: settled death evidence,
    # survival-only, disputed/uncertain (ambiguous), fully-checked-zero
    # (no death info), vs. genuinely never checked / source absent.
    # The actual counts stay hidden from the API response's headline
    # fields -- the UI gates them behind a spoiler control using the
    # separate /api/title/{tconst}/deaths endpoint.
    cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (tconst,))
    cm_row = cur.fetchone()
    cinemorgue_status = cm_row[0] if cm_row else "not_checked"

    cur.execute(
        "SELECT available, reason FROM features.coverage_masks WHERE build_id=%s AND tconst=%s "
        "AND component='death_content_vector'", (latest_build_id(cur), tconst),
    )
    death_mask = cur.fetchone()

    return {
        "tconst": tconst, "primary_title": primary_title, "start_year": start_year,
        "runtime_minutes": runtime_minutes, "title_type": title_type,
        "imdb_genres": imdb_genres, "directors": directors,
        "extended_genres": extended_genres, "themes": themes,
        "cinemorgue": {
            "status": cinemorgue_status,
            "death_data_available": bool(death_mask and death_mask[0]),
            "unavailable_reason": death_mask[1] if death_mask and not death_mask[0] else None,
        },
    }


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/shortlist")
def api_shortlist():
    with get_conn() as conn:
        cur = conn.cursor()
        build_id = latest_build_id(cur)
        result = select_shortlist(cur, build_id, n=12, n_preselect=6)
        return result


@app.get("/api/title/{tconst}")
def api_title(tconst: str):
    with get_conn() as conn:
        cur = conn.cursor()
        return title_display(cur, tconst)


@app.get("/api/title/{tconst}/deaths")
def api_title_deaths(tconst: str):
    """Spoiler-gated: only the actual death_content_vector value and
    what it means, fetched separately from the main title display."""
    with get_conn() as conn:
        cur = conn.cursor()
        build_id = latest_build_id(cur)
        cur.execute(
            "SELECT available, reason FROM features.coverage_masks WHERE build_id=%s AND tconst=%s "
            "AND component='death_content_vector'", (build_id, tconst),
        )
        mask = cur.fetchone()
        if mask is None or not mask[0]:
            return {"available": False, "reason": mask[1] if mask else "no_coverage_mask_row"}
        cur.execute(
            "SELECT vector FROM features.title_vectors WHERE build_id=%s AND tconst=%s "
            "AND component='death_content_vector'", (build_id, tconst),
        )
        vector = cur.fetchone()[0]
        return {
            "available": True,
            "total_deaths": vector[0], "male": vector[1], "female": vector[2],
            "unknown_sex": vector[3], "film_sourced": vector[4], "artist_sourced": vector[5],
        }


@app.get("/api/recommendations/{tconst}")
def api_recommendations(tconst: str, top_n: int = 10):
    with get_conn() as conn:
        cur = conn.cursor()
        build_id = latest_build_id(cur)
        cur.execute("SELECT tconst FROM core.titles")
        pool_tconsts = [r[0] for r in cur.fetchall()]
        if tconst not in pool_tconsts:
            raise HTTPException(404, f"{tconst} is not a watched title.")

        engine = SimilarityEngine(cur, build_id, pool_tconsts)
        raw_results = engine.recommend(tconst, top_n=top_n * 2)  # extra headroom for dedup

        # Exclude the anchor itself (already excluded inside
        # recommend()) and any duplicate-title candidates -- same
        # primary_title + start_year as the anchor, a real possibility
        # in a personal catalog (a rewatch entry, a remake/original
        # pair mistakenly treated as the same film).
        cur.execute(
            "SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)",
            ([tconst] + [r["tconst"] for r in raw_results],),
        )
        key_by_tconst = {t: (title, year) for t, title, year in cur.fetchall()}
        deduped = exclude_anchor_and_duplicate_titles(
            key_by_tconst[tconst], raw_results, key_by_tconst.get,
        )[:top_n]

        results = []
        for r in deduped:
            shared = shared_features(cur, tconst, r["tconst"])
            display = title_display(cur, r["tconst"])
            results.append({
                "tconst": r["tconst"], "display": display,
                "score": r["score"], "n_components_used": r["n_components_used"],
                "component_scores": r["component_scores"],
                "explanation": explanation_text(shared), "shared": shared,
            })
        return {
            "anchor": title_display(cur, tconst),
            "candidate_pool_note": "Watched-only similarity: these are films you've already watched, ranked by how similar they are to the anchor -- not new films to watch.",
            "results": results,
        }


class ReactionIn(BaseModel):
    label: str | None = None
    note: str | None = None


@app.get("/api/reaction/{tconst}")
def api_get_reaction(tconst: str):
    with get_conn() as conn:
        cur = conn.cursor()
        return {"reaction": get_reaction(cur, tconst), "valid_labels": sorted(LABEL_TO_FEELING)}


@app.post("/api/reaction/{tconst}")
def api_save_reaction(tconst: str, body: ReactionIn):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            save_reaction(cur, tconst, body.label, body.note)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except LookupError as e:
            raise HTTPException(404, str(e))
        return {"reaction": get_reaction(cur, tconst)}

"""Read-only recommendation pilot -- a completely separate FastAPI app
from server.py, on its own port, talking directly to film_completion_v2
via the `film_completion_app` role. Never imports recommender.py or
server.py. Write paths: personal.watch_reactions (via pilot/reactions.py)
and personal.manual_death_observations (via pilot/manual_enrichment.py)
-- both pre-existing/dedicated stores, never death_content_vector or
any other feature/recommendation input.

Run with: uvicorn pilot.app:app --port 8100
"""
from __future__ import annotations

import os
from contextlib import contextmanager

import psycopg2
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from pilot.actor_filmography import OUTCOME_LABELS, classify_event, filter_filmography, get_actor_filmography
from pilot.character_evidence import (
    CharacterEvidenceError,
    add_portrayal,
    create_character,
    get_characters_for_title,
    get_current_assessments_for_actor,
    get_protagonist_set_review,
    save_assessment,
    set_protagonist_set_review,
    undo_assessment,
)
from pilot.characteristic_search import CharacteristicSearchError, SOURCED_SUBTYPES, search_titles
from pilot.effective_outcome import effective_outcome_for_pair
from pilot.identity_queue import build_identity_queue, decision_ledger_stats, list_current_decisions
from pilot.media import ANY_MEDIA, FILMS, MediaError, TV_TYPE_ORDER, check_media, media_counts, media_of, type_label, types_for
from pilot.identity_review import (
    IdentityReviewError,
    get_current_correction,
    apply_reconciliation,
    confirm_identity,
    get_mention_review_context,
    import_and_confirm_identity,
    inspect_pinned_nconst,
    leave_unresolved,
    list_mentions_for_review,
    search_pinned_name_basics,
    undo_correction,
)
from pilot.manual_enrichment import (
    edit_observation,
    get_current_observations,
    get_current_observations_for_actor,
    get_unresolved_mentions_for_title,
    save_observation,
    search_actors,
    undo_observation,
)
from pilot.reactions import LABEL_TO_FEELING, PILOT_USER_ID, get_reaction, save_reaction
from pilot.recommendation_service import get_recommendations
from pilot.shortlist import build_review_shortlist
from pilot.watch_entry import InvalidImdbReferenceError, TitleNotYetAcquiredError, add_watched_title, resolve_watch_entry_input
from pilot.enrichment_field_matrix import title_field_detail
from pilot.watched_cohort_progress import build_watched_cohort_progress
from pilot.watched_membership import ALL, UNWATCHED, VALID_STATUSES, WATCHED

app = FastAPI(title="Film Completion -- Recommendation Pilot (read-only)")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
# The one pinned, sha256-verified IMDb snapshot (see
# provenance.imdb_snapshot_files) every identity-review lookup and
# import reads against -- never a live/unpinned IMDb source.
PINNED_IMDB_SNAPSHOT_ID = "2026-09-17"
PINNED_NAME_BASICS_PATH = os.path.join(
    os.path.dirname(__file__), "..", "data", "raw",
    f"imdb_snapshot_{PINNED_IMDB_SNAPSHOT_ID}", "name.basics.tsv.gz",
)
# Derived, rebuildable index (name_basics_index.py) -- never checked
# into git (data/*.db is gitignored). Built lazily on first use; after
# that, a search is an indexed SQLite lookup instead of a ~13M-row
# gzip scan (~0.5ms vs. ~22s, measured against the real pinned file).
PINNED_NAME_BASICS_INDEX_PATH = os.path.join(
    os.path.dirname(__file__), "..", "data", f"name_basics_index_{PINNED_IMDB_SNAPSHOT_ID}.db",
)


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


def episode_parent(cur, tconst: str) -> dict | None:
    """IMDb's own episode->series link (core.title_episodes), if the catalog holds it. An
    episode's evidence stays attached to the EPISODE's own tconst; this only says which series
    it belongs to. None means the parent series is simply not in the catalog."""
    cur.execute(
        "SELECT e.parent_tconst, t.primary_title, e.season_number, e.episode_number "
        "FROM core.title_episodes e LEFT JOIN core.titles t ON t.tconst = e.parent_tconst WHERE e.tconst=%s",
        (tconst,),
    )
    row = cur.fetchone()
    return None if row is None else {
        "series_tconst": row[0], "series_title": row[1], "season": row[2], "episode": row[3],
    }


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

    # death_data_available gates whether the "Reveal death details"
    # button (-> /api/title/{tconst}/deaths, which reads LIVE evidence)
    # even appears -- real bug fixed this round: this used to be gated
    # on the FROZEN feature-build coverage mask, so newly-imported
    # evidence (e.g. Young and Innocent, Diabolique, #Alive) had no way
    # to be reached from the UI at all until the feature build was
    # rebuilt, which stays paused by standing instruction. Gated on
    # live Cinemorgue status instead, same rule
    # /api/title/{tconst}/deaths itself uses.
    death_data_available = cinemorgue_status not in ("not_checked", "source_absent")
    unavailable_reason = None if death_data_available else (
        "cinemorgue_source_absent" if cinemorgue_status == "source_absent" else "cinemorgue_not_checked"
    )

    # release_status (migration 042): TMDB's own field verbatim, or
    # None meaning "not yet checked" -- never inferred from other
    # fields being null. A confirmed real case: tt32094399 ("Gods
    # Unknown") and tt1667308 ("Sugar Bandits") both have null
    # start_year/runtime and zero votes everywhere, which looked
    # identical to "a real but obscure released film" before this
    # field existed -- they are in fact Canceled and Planned.
    cur.execute("SELECT release_status FROM enrichment.tmdb_detail WHERE tconst=%s", (tconst,))
    rs_row = cur.fetchone()
    release_status = rs_row[0] if rs_row else None

    from pilot.watched_membership import get_watched_tconsts
    is_watched = tconst in get_watched_tconsts(cur)

    return {
        "tconst": tconst, "primary_title": primary_title, "start_year": start_year,
        "runtime_minutes": runtime_minutes, "title_type": title_type,
        "title_type_label": type_label(title_type), "media": media_of(title_type),
        "episode_of": episode_parent(cur, tconst) if title_type == "tvEpisode" else None,
        "imdb_genres": imdb_genres, "directors": directors,
        "extended_genres": extended_genres, "themes": themes,
        "is_watched": is_watched,
        "release_status": release_status,
        "is_confirmed_unreleased": release_status is not None and release_status != "Released",
        "cinemorgue": {
            "status": cinemorgue_status,
            "death_data_available": death_data_available,
            "unavailable_reason": unavailable_reason,
        },
    }


@app.get("/")
def index():
    # no-cache = the browser must revalidate (cheap, ETag-based) on every load, so a tab can never keep
    # running an older copy of the page after the app is updated (a stale tab made fixed buttons look dead)
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/media/counts")
def api_media_counts():
    """Titles by media view and canonical IMDb type, each split watched / unwatched."""
    with get_conn() as conn:
        return media_counts(conn.cursor())


@app.get("/api/tv/cinemorgue-leads")
def api_tv_cinemorgue_leads():
    """TV series whose Cinemorgue page exists in the pinned dump but is deliberately NOT linked:
    guest deaths are listed per episode, and evidence must stay attached to the right episode.
    They remain review leads until that attachment exists. Read from the audit ledger."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT l.tconst, t.primary_title, t.start_year, t.title_type, l.evidence, l.snapshot_id "
            "FROM cinemorgue.source_absent_audit_log l JOIN core.titles t ON t.tconst = l.tconst "
            "WHERE l.evidence ->> 'unsupported_reason' = 'episodic_tv_series_page_not_importable' ORDER BY t.primary_title"
        )
        leads = [{
            "tconst": tconst, "title": title, "start_year": year, "title_type": ttype, "title_type_label": type_label(ttype),
            "cinemorgue_pages": sorted(set((ev.get("title_pages_confirmed") or []) + (ev.get("title_pages_unconfirmed") or []))),
            "snapshot_id": snap,
            "why_not_linked": "The page lists guest deaths per episode. Each death must be attached to its own "
                              "episode before the page can be linked; until then this stays a review lead.",
        } for tconst, title, year, ttype, ev, snap in cur.fetchall()]
        return {"leads": leads}


@app.get("/api/review/content-comparison/{tconst}")
def api_content_comparison(
    tconst: str, status: str = UNWATCHED, media: str = FILMS, include_unreleased: bool = False, top_n: int = 5,
):
    """READ-ONLY: the live top results next to a content-focused ranking (plot, genres, keywords,
    themes) over the SAME eligible candidates, with per-result signal coverage. Changes nothing."""
    from pilot.content_comparison import compare_rankings

    with get_conn() as conn:
        try:
            return compare_rankings(conn.cursor(), tconst, status=status, media=media,
                                    include_unreleased=include_unreleased, top_n=max(1, min(top_n, 20)))
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))


class BlindStartIn(BaseModel):
    review_set: str | None = None
    anchors: list[str] | None = None


class BlindLabelIn(BaseModel):
    label: str
    note: str | None = None


@app.post("/api/review/blind/start")
def api_blind_start(body: BlindStartIn | None = None):
    """Creates the frozen blind set the first time (idempotent) and returns what the reviewer sees --
    which carries no ranking information."""
    from pilot import blind_review as br

    body = body or BlindStartIn()
    review_set = body.review_set or br.REVIEW_SET_ID
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            br.ensure_set(cur, review_set, tuple(body.anchors) if body.anchors else None)
        except (LookupError, ValueError) as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return br.blind_payload(cur, review_set)


@app.get("/api/review/blind")
def api_blind_get(review_set: str | None = None):
    from pilot import blind_review as br

    with get_conn() as conn:
        return br.blind_payload(conn.cursor(), review_set or br.REVIEW_SET_ID)


@app.post("/api/review/blind/items/{item_id}/label")
def api_blind_label(item_id: int, body: BlindLabelIn):
    from pilot import blind_review as br

    with get_conn() as conn:
        try:
            br.save_label(conn.cursor(), item_id, body.label, body.note)
        except LookupError as e:
            raise HTTPException(404, str(e))
        except br.BlindReviewError as e:
            raise HTTPException(409 if "locked" in str(e) else 400, str(e))
        conn.commit()
        return {"item_id": item_id, "label": body.label}


@app.post("/api/review/blind/{anchor}/reveal")
def api_blind_reveal(anchor: str, review_set: str | None = None):
    from pilot import blind_review as br

    with get_conn() as conn:
        try:
            result = br.reveal(conn.cursor(), review_set or br.REVIEW_SET_ID, anchor)
        except LookupError as e:
            raise HTTPException(404, str(e))
        except br.BlindReviewError as e:
            raise HTTPException(409, str(e))
        conn.commit()
        return result


@app.get("/api/review/blind/outcomes")
def api_blind_outcomes(review_set: str | None = None):
    from pilot import blind_review as br

    with get_conn() as conn:
        return br.outcomes(conn.cursor(), review_set or br.REVIEW_SET_ID)


@app.get("/api/shortlist")
def api_shortlist(media: str = FILMS):
    try:
        check_media(media)
    except MediaError as e:
        raise HTTPException(400, str(e))
    with get_conn() as conn:
        cur = conn.cursor()
        build_id = latest_build_id(cur)
        return build_review_shortlist(cur, build_id, n=12, media=media)


@app.get("/api/title/{tconst}")
def api_title(tconst: str):
    with get_conn() as conn:
        cur = conn.cursor()
        return title_display(cur, tconst)


@app.get("/api/related/{tconst}")
def api_related(tconst: str):
    """Documented relationships (with sources) and viewing access, separately. {"available": false} where the relationship
    table does not exist (production), so the page hides the section there."""
    from pilot.related import related_payload

    with get_conn() as conn:
        try:
            return related_payload(conn.cursor(), tconst)
        except LookupError as e:
            raise HTTPException(404, str(e))


@app.get("/api/title/{tconst}/deaths")
def api_title_deaths(tconst: str):
    """Spoiler-gated death/survival detail -- CURRENT Cinemorgue
    evidence, read live and independently of any feature build's own
    coverage mask. Real bug fixed this round: the previous version
    returned {"available": False} whenever the FROZEN
    death_content_vector mask was unavailable, before ever looking at
    cinemorgue.death_events -- hiding newly-imported evidence (e.g.
    Young and Innocent, Diabolique, #Alive) from this view entirely
    until the feature build was rebuilt, which this round's standing
    rule keeps paused. And its 'available' path mixed the FROZEN
    vector's aggregate counts with a freshly-queried event list, which
    can disagree the moment live data changes after the build.

    current_* fields below are always computed live, from
    reporting.cinemorgue_feature_evidence (the same settled/disputed/
    possible/uncertain evidence_class policy
    pipeline.postgres.build_features.build_death_content_vector itself
    is built from -- reused, not re-derived, so the two can't drift
    apart in what counts as "settled"). frozen_feature_build is kept as
    its own, clearly separate section for comparison, never merged
    into current_*."""
    with get_conn() as conn:
        cur = conn.cursor()

        cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (tconst,))
        row = cur.fetchone()
        cinemorgue_status = row[0] if row else None

        # Per-character detail -- a reversed death (finality='reversed':
        # the character dies, then comes back) is labeled as exactly
        # that, never collapsed into "survives" or omitted as if no
        # death were depicted. `presentation` (on_screen/off_screen/
        # archival/mentioned, or None when the source doesn't say) is
        # passed through too -- the UI must say "on-screen" only when
        # the parsed text actually supports it, never assume depiction
        # from a bare death claim. This is Cinemorgue's own in-story
        # classification; it says nothing about narrative_role/
        # ending_state (personal.character_assessments), which stays
        # the only source for protagonist/ending-survival claims.
        # Several characters can share the same crowd-scene label (e.g.
        # "Hebrew at Golden Calf" in The Ten Commandments) -- nconst
        # and the actor's own IMDb-canonical name are included so each
        # event is actually distinguishable, not just a repeated
        # character label with no way to tell the records apart.
        cur.execute(
            "SELECT de.event_id, de.nconst, p.primary_name, de.character_name, de.canonical_outcome, "
            "de.finality, de.certainty, de.presentation, de.death_depiction FROM cinemorgue.death_events de "
            "LEFT JOIN core.persons p ON p.nconst = de.nconst "
            "WHERE de.tconst=%s ORDER BY p.primary_name NULLS LAST, de.character_name", (tconst,),
        )
        events = []
        for r in cur.fetchall():
            event = {
                "canonical_outcome": r[4], "finality": r[5], "certainty": r[6], "presentation": r[7],
                "death_depiction": r[8],
            }
            events.append({
                "event_id": r[0], "nconst": r[1], "actor_name": r[2], "character_name": r[3],
                **event, "tags": sorted(classify_event(event)),
            })

        # Same evidence_class policy the frozen vector is built from
        # (migration 038), read live -- settled_death is the only class
        # that counts as a confirmed, undisputed death; disputed/
        # possible/uncertain/identity_unresolved stay visible as their
        # own distinct counts, never folded into "no deaths".
        cur.execute(
            "SELECT evidence_class, evidence_source_type FROM reporting.cinemorgue_feature_evidence WHERE tconst=%s",
            (tconst,),
        )
        evidence_rows = cur.fetchall()
        by_class: dict[str, list[str]] = {}
        for evidence_class, source_type in evidence_rows:
            by_class.setdefault(evidence_class, []).append(source_type)
        settled_deaths = by_class.get("settled_death", [])

        if cinemorgue_status in (None, "not_checked", "source_absent"):
            current_available = False
            current_reason = "cinemorgue_not_matched_or_not_yet_processed"
        elif not evidence_rows:
            # A fully-checked page with literally nothing claimed for
            # anyone (e.g. 12 Angry Men -- a real Cinemorgue page,
            # category tags only, no Male/Female Deaths section at
            # all) is a genuine, checked result -- "no death
            # information documented", never read as "confirmed nobody
            # dies" or "protagonists survive". Character/ending survival
            # is personal.character_assessments' claim alone, never this
            # endpoint's.
            current_available = True
            current_reason = "no_death_information_documented"
        else:
            current_available = True
            current_reason = None

        current = {
            "cinemorgue_status": cinemorgue_status,
            "settled_death_count": len(settled_deaths),
            "settled_death_film_sourced": sum(1 for s in settled_deaths if s == "film"),
            "settled_death_artist_sourced": sum(1 for s in settled_deaths if s == "artist"),
            "settled_survives_count": len(by_class.get("settled_survives", [])),
            "disputed_count": len(by_class.get("disputed", [])),
            "possible_count": len(by_class.get("possible", [])),
            "uncertain_count": len(by_class.get("uncertain", [])),
            "identity_unresolved_count": len(by_class.get("identity_unresolved", [])),
            "events": events,
        }

        # Frozen feature-build section -- what recommendation scoring
        # ACTUALLY has today, kept separate, never merged into current_*.
        build_id = latest_build_id(cur)
        cur.execute(
            "SELECT available, reason FROM features.coverage_masks WHERE build_id=%s AND tconst=%s "
            "AND component='death_content_vector'", (build_id, tconst),
        )
        mask = cur.fetchone()
        frozen = {"build_id": build_id, "available": bool(mask and mask[0]),
                  "reason": mask[1] if mask else "no_coverage_mask_row"}
        if frozen["available"]:
            cur.execute(
                "SELECT vector FROM features.title_vectors WHERE build_id=%s AND tconst=%s "
                "AND component='death_content_vector'", (build_id, tconst),
            )
            vector = cur.fetchone()[0]
            frozen.update({
                "total_deaths": vector[0], "male": vector[1], "female": vector[2],
                "unknown_sex": vector[3], "film_sourced": vector[4], "artist_sourced": vector[5],
            })

        return {
            "tconst": tconst, "available": current_available, "reason": current_reason,
            "current": current, "frozen_feature_build": frozen,
        }


@app.get("/api/recommendations/{tconst}")
def api_recommendations(
    tconst: str, top_n: int = 10, status: str = UNWATCHED, include_unreleased: bool = False, media: str = FILMS,
):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM core.titles WHERE tconst=%s", (tconst,))
        if cur.fetchone() is None:
            raise HTTPException(404, f"{tconst} is not a known title.")

        try:
            service_result = get_recommendations(
                cur, tconst, status=status, top_n=top_n, include_unreleased=include_unreleased, media=media,
            )
        except ValueError as e:
            raise HTTPException(400, str(e))

        results = []
        for r in service_result["results"]:
            display = title_display(cur, r["tconst"])
            results.append({
                "tconst": r["tconst"], "display": display,
                "score": r["score"], "n_components_used": r["n_components_used"],
                "component_scores": r["component_scores"],
                "component_breakdown": r["component_breakdown"],
                "explanation": r["explanation"], "ranking_drivers": r["ranking_drivers"],
                "supporting_context": r["supporting_context"], "shared": r["shared"],
            })

        noun = "films" if media == FILMS else "TV titles"
        pool_notes = {
            WATCHED: f"Watched-only similarity: these are {noun} you've already watched, ranked by how similar they are to the anchor -- not new {noun} to watch.",
            UNWATCHED: f"Unwatched candidates: {noun} you haven't watched yet, ranked by similarity to the anchor.",
            ALL: f"All candidates ({noun}, watched + unwatched), ranked by similarity to the anchor.",
        }
        unreleased_note = (
            " Includes Planned/Canceled projects (each still labeled with its real status)." if include_unreleased
            else " Confirmed Planned/Canceled projects are excluded by default."
        )
        return {
            "anchor": title_display(cur, tconst),
            "status": service_result["status"],
            "candidate_pool_size": service_result["candidate_pool_size"],
            "candidate_pool_breakdown": service_result["candidate_pool_breakdown"],
            "empty": service_result["empty"],
            "empty_reason": service_result["empty_reason"],
            "build_id": service_result["build_id"],
            "include_unreleased": include_unreleased,
            "media": service_result["media"], "anchor_outside_media": service_result["anchor_outside_media"],
            "candidate_pool_note": pool_notes.get(status, "") + unreleased_note,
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


class WatchEntryResolveIn(BaseModel):
    input: str


class WatchEntryConfirmIn(BaseModel):
    tconst: str


@app.post("/api/watch-entry/resolve")
def api_watch_entry_resolve(body: WatchEntryResolveIn):
    """Step 1 of 2 -- resolves (and imports from the pinned snapshot if
    needed) but does NOT save anything. The caller displays the
    returned film and gets explicit confirmation before calling
    /confirm; this endpoint alone never creates a watch_sessions row."""
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            tconst = resolve_watch_entry_input(conn, body.input)
        except InvalidImdbReferenceError as e:
            raise HTTPException(400, str(e))
        except TitleNotYetAcquiredError as e:
            raise HTTPException(404, str(e))
        return {"tconst": tconst, "display": title_display(cur, tconst)}


@app.post("/api/watch-entry/confirm")
def api_watch_entry_confirm(body: WatchEntryConfirmIn):
    """Step 2 of 2 -- the one call that actually writes a
    watch_sessions row, only ever reached after an explicit confirm.
    Watched eligibility reflects this immediately on the next read (no
    caching anywhere in pilot.watched_membership)."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM core.titles WHERE tconst=%s", (body.tconst,))
        if cur.fetchone() is None:
            raise HTTPException(404, f"{body.tconst} is not a known title -- call /resolve first.")
        session = add_watched_title(conn, body.tconst)
        return {"session": session, "display": title_display(cur, body.tconst)}


class CharacterIn(BaseModel):
    name: str
    note: str | None = None


class PortrayalIn(BaseModel):
    nconst: str | None = None
    unresolved_actor_name: str | None = None
    note: str | None = None


class AssessmentIn(BaseModel):
    narrative_role: str
    ending_state: str
    evidence: str | None = None
    source: str | None = None
    review_status: str = "unreviewed"
    supersedes_assessment_id: int | None = None


class ProtagonistReviewIn(BaseModel):
    is_complete: bool
    note: str | None = None


@app.get("/api/title/{tconst}/characters")
def api_get_characters(tconst: str):
    with get_conn() as conn:
        cur = conn.cursor()
        return {
            "characters": get_characters_for_title(cur, tconst),
            "protagonist_set_review": get_protagonist_set_review(cur, tconst),
        }


@app.post("/api/title/{tconst}/characters")
def api_create_character(tconst: str, body: CharacterIn):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM core.titles WHERE tconst=%s", (tconst,))
        if cur.fetchone() is None:
            raise HTTPException(404, f"{tconst} is not a known title.")
        character_id = create_character(cur, tconst, body.name, body.note)
        conn.commit()
        return {"character_id": character_id}


@app.post("/api/title/{tconst}/protagonist-review")
def api_set_protagonist_review(tconst: str, body: ProtagonistReviewIn):
    with get_conn() as conn:
        cur = conn.cursor()
        set_protagonist_set_review(cur, tconst, body.is_complete, body.note)
        conn.commit()
        return get_protagonist_set_review(cur, tconst)


@app.post("/api/characters/{character_id}/portrayals")
def api_add_portrayal(character_id: int, body: PortrayalIn):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            portrayal_id = add_portrayal(
                cur, character_id, nconst=body.nconst, unresolved_actor_name=body.unresolved_actor_name,
                note=body.note,
            )
        except CharacterEvidenceError as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return {"portrayal_id": portrayal_id}


@app.post("/api/characters/{character_id}/assessments")
def api_save_assessment(character_id: int, body: AssessmentIn):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            assessment_id = save_assessment(
                cur, character_id, body.narrative_role, body.ending_state,
                evidence=body.evidence, source=body.source, review_status=body.review_status,
                supersedes_assessment_id=body.supersedes_assessment_id,
            )
        except CharacterEvidenceError as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return {"assessment_id": assessment_id}


@app.post("/api/assessments/{assessment_id}/undo")
def api_undo_assessment(assessment_id: int):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            new_id = undo_assessment(cur, assessment_id)
        except CharacterEvidenceError as e:
            raise HTTPException(404, str(e))
        conn.commit()
        return {"assessment_id": new_id}


@app.get("/api/search/titles")
def api_search_titles(q: str, limit: int = 20, media: str = FILMS):
    """Find a title by name. `media` is "films" (default) or "tv" to search within that view,
    or "any" for an explicitly catalog-wide search across both. Independent of the watched
    status selector. Every result carries its canonical IMDb title type, so a TV movie, a
    series, a miniseries and an episode are never indistinguishable from a film."""
    try:
        check_media(media, allow_any=True)
    except MediaError as e:
        raise HTTPException(400, str(e))
    with get_conn() as conn:
        cur = conn.cursor()
        params: list = [f"%{q}%"]
        type_filter = ""
        if media != ANY_MEDIA:
            type_filter = "AND title_type = ANY(%s) "
            params.append(list(types_for(media)))
        params.append(limit)
        cur.execute(
            "SELECT tconst, primary_title, start_year, title_type FROM core.titles "
            f"WHERE primary_title ILIKE %s {type_filter}ORDER BY start_year LIMIT %s", params,
        )
        return {"media": media, "scope": "whole catalog (films and TV)" if media == ANY_MEDIA else media,
                "results": [{"tconst": t, "primary_title": p, "start_year": y, "title_type": tt,
                             "title_type_label": type_label(tt), "media": media_of(tt)}
                            for t, p, y, tt in cur.fetchall()]}


@app.get("/api/search/persons")
def api_search_persons(q: str, limit: int = 20):
    """Broad core.persons name search, reused for characteristic
    search's person filter -- a name (e.g. "Carole Lombard") must be
    resolved to a real nconst before it can be used as a filter."""
    with get_conn() as conn:
        cur = conn.cursor()
        return {"results": search_actors(cur, q, limit=limit)}


@app.get("/api/characteristic-search/subtypes")
def api_characteristic_search_subtypes():
    """The sourced-subtype registry, for the UI to render as visible,
    editable filter options -- never a hardcoded, uneditable list
    baked into the frontend."""
    return {"subtypes": [{"key": k, **v} for k, v in SOURCED_SUBTYPES.items()]}


@app.get("/api/characteristic-search")
def api_characteristic_search(
    person_nconst: str | None = None, person_roles: str | None = None,
    imdb_genres: str | None = None, sourced_subtypes: str | None = None,
    decade: int | None = None, language: str | None = None, ending_survives: bool = False,
    reveal_spoilers: bool = False, status: str = ALL, limit: int = 50, media: str = FILMS,
    offset: int = 0, non_match_offset: int = 0, unresolved_offset: int = 0,
):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            result = search_titles(
                cur, person_nconst=person_nconst,
                person_roles=person_roles.split(",") if person_roles else None,
                imdb_genres=imdb_genres.split(",") if imdb_genres else None,
                sourced_subtypes=sourced_subtypes.split(",") if sourced_subtypes else None,
                decade=decade, language=language, ending_survives=ending_survives,
                reveal_spoilers=reveal_spoilers, status=status, limit=limit, media=media,
                offset=offset, non_match_offset=non_match_offset, unresolved_offset=unresolved_offset,
            )
        except CharacteristicSearchError as e:
            raise HTTPException(400, str(e))
        for r in result["results"]:
            r["display"] = title_display(cur, r["tconst"])
        for r in result.get("documented_non_matches", []):
            r["display"] = title_display(cur, r["tconst"])
        for r in result.get("unresolved_possibilities", []):
            r["display"] = title_display(cur, r["tconst"])
        return result


@app.get("/api/title/{tconst}/actors")
def api_search_actors(tconst: str, q: str = ""):
    with get_conn() as conn:
        cur = conn.cursor()
        return {"results": search_actors(cur, q, tconst=tconst)}


@app.get("/api/title/{tconst}/unresolved-mentions")
def api_unresolved_mentions(tconst: str):
    with get_conn() as conn:
        cur = conn.cursor()
        return {"mentions": get_unresolved_mentions_for_title(cur, tconst)}


@app.get("/api/cohort/watched-progress")
def api_watched_cohort_progress(unresolved_queue_limit: int = 200, media: str = "all"):
    """Point 5 of the 4th-round instructions: current status of every
    watched title, by source (TMDB/Wikidata/DDD/Cinemorgue), separating
    identity resolution, Cinemorgue page-processing completion, actually
    available claim/event data, and the detailed unresolved-mentions
    queue -- see pilot.watched_cohort_progress for why these are kept
    apart rather than collapsed into one "done" flag."""
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            if media != "all":
                check_media(media)
        except MediaError as e:
            raise HTTPException(400, str(e))
        return build_watched_cohort_progress(cur, unresolved_queue_limit=unresolved_queue_limit, media=media)


@app.get("/api/title/{tconst}/field-detail")
def api_title_field_detail(tconst: str):
    """The per-title drill-down behind /api/cohort/watched-progress's
    aggregate enrichment_field_matrix -- actual content, missing-field
    reasons, and provenance for ONE title, not just a count."""
    with get_conn() as conn:
        cur = conn.cursor()
        result = title_field_detail(cur, tconst)
        if not result["found"]:
            raise HTTPException(404, f"Unknown tconst {tconst}")
        return result


@app.get("/api/identity-review/queue")
def api_identity_review_queue_all(limit: int = 10):
    """Cohort-wide identity review queue: every unresolved watched-cohort
    mention classified into exactly one tier (summary), plus the `limit`
    most actionable cases with excerpts and candidate evidence. Read-only
    -- decisions go through the per-mention confirm / leave-unresolved /
    undo endpoints below."""
    limit = max(1, min(limit, 25))
    with get_conn() as conn:
        cur = conn.cursor()
        return build_identity_queue(
            cur, lambda name: search_pinned_name_basics(PINNED_NAME_BASICS_PATH, PINNED_NAME_BASICS_INDEX_PATH, name),
            limit=limit,
        )


@app.get("/api/title/{tconst}/identity-review")
def api_identity_review_queue(tconst: str):
    """The manual review queue for this title's unresolved Cinemorgue
    actor-name mentions -- each with its stored candidate evidence (if
    any, from the automated knownForTitles/title.principals resolvers)
    and current correction status. Kept separate from
    /unresolved-mentions above, which is the read-only listing the
    manual observation editor already uses; this one is for the
    identity-specific confirm/leave-unresolved decision."""
    with get_conn() as conn:
        cur = conn.cursor()
        return {"mentions": list_mentions_for_review(cur, [tconst])}


class IdentityPairIn(BaseModel):
    mentioned_name: str
    tconst: str
    nconst: str | None = None
    note: str | None = None
    supersedes_correction_id: int | None = None


# Pair-keyed variants of confirm / import-and-confirm / leave-unresolved. A
# decision attaches to (mentioned name, film), not to an unresolved_mentions
# row id: reconciling a film deletes and re-creates its mention rows, so an id
# captured before the first decision is stale for the second (undo then defer).
@app.post("/api/identity-review/pair/confirm")
def api_identity_review_pair_confirm(body: IdentityPairIn):
    if not body.nconst:
        raise HTTPException(400, "nconst is required")
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            correction_id = confirm_identity(
                cur, body.mentioned_name, body.tconst, body.nconst,
                note=body.note, supersedes_correction_id=body.supersedes_correction_id,
            )
        except IdentityReviewError as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return {"correction_id": correction_id}


@app.post("/api/identity-review/pair/import-and-confirm")
def api_identity_review_pair_import_and_confirm(body: IdentityPairIn):
    if not body.nconst:
        raise HTTPException(400, "nconst is required")
    with get_conn() as conn:
        try:
            result = import_and_confirm_identity(
                conn, PINNED_NAME_BASICS_PATH, PINNED_NAME_BASICS_INDEX_PATH, body.mentioned_name, body.tconst,
                body.nconst, PINNED_IMDB_SNAPSHOT_ID, note=body.note,
                supersedes_correction_id=body.supersedes_correction_id,
            )
        except IdentityReviewError as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return result


@app.post("/api/identity-review/pair/leave-unresolved")
def api_identity_review_pair_leave_unresolved(body: IdentityPairIn):
    with get_conn() as conn:
        cur = conn.cursor()
        correction_id = leave_unresolved(
            cur, body.mentioned_name, body.tconst, note=body.note,
            supersedes_correction_id=body.supersedes_correction_id,
        )
        conn.commit()
        return {"correction_id": correction_id}


@app.get("/api/identity-review/decisions")
def api_identity_review_decisions(limit: int = 100):
    """The identity decisions that currently stand, newest first (read-only)."""
    with get_conn() as conn:
        cur = conn.cursor()
        decisions, total = list_current_decisions(cur, max(1, min(limit, 1000)), with_total=True)
        return {"decisions": decisions, "total": total, "ledger": decision_ledger_stats(cur)}


@app.get("/api/identity-review/current-correction")
def api_identity_review_current_correction(mentioned_name: str, tconst: str):
    """The current human decision for a (mentioned name, film) pair, read
    from the correction ledger -- unlike the per-mention context this still
    answers after reconciliation has resolved the mention and removed its
    unresolved_mentions row."""
    with get_conn() as conn:
        return {"current_correction": get_current_correction(conn.cursor(), mentioned_name, tconst)}


@app.get("/api/identity-review/mention/{mention_id}")
def api_identity_review_mention(mention_id: int):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            return get_mention_review_context(cur, mention_id)
        except IdentityReviewError as e:
            raise HTTPException(404, str(e))


class IdentityConfirmIn(BaseModel):
    nconst: str
    note: str | None = None
    supersedes_correction_id: int | None = None


class IdentityLeaveUnresolvedIn(BaseModel):
    note: str | None = None
    supersedes_correction_id: int | None = None


@app.post("/api/identity-review/mention/{mention_id}/confirm")
def api_identity_review_confirm(mention_id: int, body: IdentityConfirmIn):
    """Explicitly confirms the mentioned name is this nconst -- a
    durable, revision-tracked human decision (personal.
    identity_corrections), synced into cinemorgue.
    person_identity_candidates so the existing claims-reconciliation
    pipeline picks it up automatically. Never a guess: nconst must be
    a real core.persons identity."""
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            context = get_mention_review_context(cur, mention_id)
        except IdentityReviewError as e:
            raise HTTPException(404, str(e))
        try:
            correction_id = confirm_identity(
                cur, context["mentioned_name"], context["tconst"], body.nconst,
                note=body.note, supersedes_correction_id=body.supersedes_correction_id,
            )
        except IdentityReviewError as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return {"correction_id": correction_id}


@app.post("/api/identity-review/mention/{mention_id}/leave-unresolved")
def api_identity_review_leave_unresolved(mention_id: int, body: IdentityLeaveUnresolvedIn):
    """Records an explicit "reviewed, no identifiable match" decision
    -- distinct from never having been reviewed at all -- without
    marking the operational candidate cache resolved."""
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            context = get_mention_review_context(cur, mention_id)
        except IdentityReviewError as e:
            raise HTTPException(404, str(e))
        correction_id = leave_unresolved(
            cur, context["mentioned_name"], context["tconst"],
            note=body.note, supersedes_correction_id=body.supersedes_correction_id,
        )
        conn.commit()
        return {"correction_id": correction_id}


@app.post("/api/identity-review/correction/{correction_id}/undo")
def api_identity_review_undo(correction_id: int):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            new_id = undo_correction(cur, correction_id)
        except IdentityReviewError as e:
            raise HTTPException(404, str(e))
        conn.commit()
        return {"correction_id": new_id}


@app.post("/api/identity-review/title/{tconst}/reconcile")
def api_identity_review_reconcile(tconst: str):
    """The working, explicit way to turn confirmed identity
    corrections into actual claims/events/coverage for one title --
    bounded to this single tconst, never a sweep. Confirming an
    identity alone never does this on its own; this is the separate
    step that applies it, with a before/after diff in the response so
    the UI never has to just take it on faith."""
    with get_conn() as conn:
        return apply_reconciliation(conn, [tconst])


@app.get("/api/identity-review/search-imdb-persons")
def api_identity_review_search_imdb_persons(name: str):
    """Searches the FULL pinned IMDb name.basics catalog (not just
    core.persons/this title's own cast) for a given name -- reaches
    people the automated knownForTitles/title.principals resolvers
    correctly reported as out of reach, without requiring a
    title.principals credit. Indexed (name_basics_index.py): the first
    call after a snapshot refresh pays a one-time ~30s build cost,
    every call after that is a sub-millisecond indexed lookup, not a
    13M-row scan."""
    return {"candidates": search_pinned_name_basics(PINNED_NAME_BASICS_PATH, PINNED_NAME_BASICS_INDEX_PATH, name)}


@app.get("/api/identity-review/imdb-person/{nconst}")
def api_identity_review_inspect_imdb_person(nconst: str):
    """Inspects one specific nconst against the pinned catalog before
    import -- never imports blind off an entered id string."""
    with get_conn() as conn:
        cur = conn.cursor()
        identity = inspect_pinned_nconst(cur, PINNED_NAME_BASICS_PATH, PINNED_NAME_BASICS_INDEX_PATH, nconst)
        if identity is None:
            raise HTTPException(404, f"{nconst} is not in the pinned IMDb name.basics snapshot.")
        return identity


class IdentityImportAndConfirmIn(BaseModel):
    nconst: str
    note: str | None = None
    supersedes_correction_id: int | None = None


@app.post("/api/identity-review/mention/{mention_id}/import-and-confirm")
def api_identity_review_import_and_confirm(mention_id: int, body: IdentityImportAndConfirmIn):
    """The missing-person counterpart to .../confirm: for a reviewer-
    verified nconst not yet in core.persons. Imports it through the
    existing provenance-aware path first, then confirms exactly like
    the plain confirm endpoint."""
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            context = get_mention_review_context(cur, mention_id)
        except IdentityReviewError as e:
            raise HTTPException(404, str(e))
        try:
            result = import_and_confirm_identity(
                conn, PINNED_NAME_BASICS_PATH, PINNED_NAME_BASICS_INDEX_PATH, context["mentioned_name"],
                context["tconst"], body.nconst, PINNED_IMDB_SNAPSHOT_ID,
                note=body.note, supersedes_correction_id=body.supersedes_correction_id,
            )
        except IdentityReviewError as e:
            raise HTTPException(400, str(e))
        conn.commit()
        return result


@app.get("/api/title/{tconst}/observations")
def api_get_observations(tconst: str):
    """Current manual observations for this title, each with its
    effective-outcome combination against any settled Cinemorgue
    evidence for the same actor -- so the UI can show a conflict badge
    without a second round trip."""
    with get_conn() as conn:
        cur = conn.cursor()
        observations = get_current_observations(cur, tconst)
        for obs in observations:
            if obs["nconst"]:
                obs["effective"] = effective_outcome_for_pair(cur, tconst, obs["nconst"])
                cur.execute("SELECT primary_name FROM core.persons WHERE nconst=%s", (obs["nconst"],))
                row = cur.fetchone()
                obs["actor_name"] = row[0] if row else obs["nconst"]
            else:
                obs["effective"] = None
                obs["actor_name"] = None
        return {"observations": observations}


class ObservationIn(BaseModel):
    nconst: str | None = None
    unresolved_actor_name: str | None = None
    character_name: str | None = None
    outcome: str | None = None
    narrative_detail: str | None = None
    note: str | None = None
    scene_timestamp: str | None = None
    source_link: str | None = None
    resolves_unresolved_mention_id: int | None = None


@app.post("/api/title/{tconst}/observations")
def api_save_observation(tconst: str, body: ObservationIn):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            observation_id = save_observation(
                cur, PILOT_USER_ID, tconst, nconst=body.nconst,
                unresolved_actor_name=body.unresolved_actor_name, character_name=body.character_name,
                outcome=body.outcome, narrative_detail=body.narrative_detail, note=body.note,
                scene_timestamp=body.scene_timestamp, source_link=body.source_link,
                resolves_unresolved_mention_id=body.resolves_unresolved_mention_id,
            )
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"observation_id": observation_id, "observations": get_current_observations(cur, tconst)}


@app.put("/api/observations/{observation_id}")
def api_edit_observation(observation_id: int, body: ObservationIn):
    with get_conn() as conn:
        cur = conn.cursor()
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        try:
            new_id = edit_observation(cur, observation_id, **fields)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except LookupError as e:
            raise HTTPException(404, str(e))
        cur.execute("SELECT tconst FROM personal.manual_death_observations WHERE observation_id=%s", (new_id,))
        tconst = cur.fetchone()[0]
        return {"observation_id": new_id, "observations": get_current_observations(cur, tconst)}


@app.post("/api/observations/{observation_id}/undo")
def api_undo_observation(observation_id: int):
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            undo_observation(cur, observation_id)
        except LookupError as e:
            raise HTTPException(404, str(e))
        cur.execute(
            "SELECT tconst FROM personal.manual_death_observations WHERE observation_id=%s", (observation_id,),
        )
        tconst = cur.fetchone()[0]
        return {"observations": get_current_observations(cur, tconst)}


@app.get("/api/person/{nconst}")
def api_person(nconst: str):
    """The actor page: this person's observations across every film
    they've been given one for, each with the film title/year for
    context and the same effective-outcome combination used on the
    film page. IMDb-canonical identity only -- 404s for anything not
    already a real core.persons row."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT primary_name, birth_year, death_year FROM core.persons WHERE nconst=%s", (nconst,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, f"Unknown person {nconst}")
        primary_name, birth_year, death_year = row

        observations = get_current_observations_for_actor(cur, nconst)
        for obs in observations:
            cur.execute("SELECT primary_title, start_year FROM core.titles WHERE tconst=%s", (obs["tconst"],))
            t = cur.fetchone()
            obs["film_title"], obs["film_year"] = (t[0], t[1]) if t else (obs["tconst"], None)
            obs["effective"] = effective_outcome_for_pair(cur, obs["tconst"], nconst)

        # Checkpoint C1/C3: character-level narrative-role/ending-state
        # evidence, kept visibly SEPARATE from `observations` above
        # (the existing manual_death_observations flow) -- a real
        # portrayal link, not a free-text character name, and each
        # entry states its own current_assessment status honestly
        # (None means never assessed, distinct from an assessment that
        # exists but says ending_state='not_reviewed').
        character_roles = get_current_assessments_for_actor(cur, nconst)

        # "Which films did this actor die in?" -- every sourced
        # Cinemorgue death_events row for this nconst, across every
        # film, kept visibly separate from `death_year` above (the
        # person's own real, biographical death) and from
        # `character_roles` (the separately human-assessed narrative-
        # role/ending-state layer, which this never substitutes for).
        # Each entry carries its film's current coverage status and
        # the actual source excerpt(s) the event was built from, so a
        # reader never has to take the certainty/finality fields on
        # faith.
        cur.execute(
            "SELECT de.event_id, de.tconst, t.primary_title, t.start_year, de.character_name, "
            "de.canonical_outcome, de.finality, de.certainty, de.presentation, de.death_depiction "
            "FROM cinemorgue.death_events de JOIN core.titles t ON t.tconst = de.tconst "
            "WHERE de.nconst = %s ORDER BY t.start_year NULLS LAST, t.primary_title", (nconst,),
        )
        film_outcome_rows = cur.fetchall()
        cinemorgue_film_outcomes = []
        for event_id, ev_tconst, title, year, char_name, outcome, finality, certainty, presentation, depiction in film_outcome_rows:
            cur.execute(
                "SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (ev_tconst,),
            )
            status_row = cur.fetchone()
            cur.execute(
                "SELECT DISTINCT oc.original_text_excerpt FROM cinemorgue.death_event_sources des "
                "JOIN cinemorgue.outcome_claims oc ON oc.claim_id = des.claim_id "
                "WHERE des.event_id = %s", (event_id,),
            )
            source_excerpts = [r[0] for r in cur.fetchall()]
            event = {
                "canonical_outcome": outcome, "finality": finality, "certainty": certainty,
                "presentation": presentation, "death_depiction": depiction,
            }
            cinemorgue_film_outcomes.append({
                "event_id": event_id, "tconst": ev_tconst, "film_title": title, "film_year": year,
                "character_name": char_name, "canonical_outcome": outcome, "finality": finality,
                "certainty": certainty, "presentation": presentation,
                "tags": sorted(classify_event(event)),
                "film_coverage_status": status_row[0] if status_row else "not_checked",
                "source_excerpts": source_excerpts,
            })

        return {
            "nconst": nconst, "primary_name": primary_name, "birth_year": birth_year, "death_year": death_year,
            "observations": observations,
            "character_roles": character_roles,
            "cinemorgue_film_outcomes": cinemorgue_film_outcomes,
        }


@app.get("/api/person/{nconst}/filmography")
def api_person_filmography(
    nconst: str, status: str = ALL, decade: int | None = None, year: int | None = None,
    genre: str | None = None, director: str | None = None, outcome_state: str | None = None,
):
    """The actor's full catalogued filmography -- "which films did
    this actor die in?" Base set is never IMDb title.principals alone:
    a confirmed identity-review resolution for this nconst also counts
    (see pilot/actor_filmography.py), each film tagged with which
    source(s) put it there. Every film gets exactly one outcome state;
    missing information and a death-then-revival are never read as
    survival at the ending."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT primary_name FROM core.persons WHERE nconst=%s", (nconst,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, f"Unknown person {nconst}")
        if status not in VALID_STATUSES:
            raise HTTPException(400, f"status must be one of {VALID_STATUSES}, got {status!r}")
        films = get_actor_filmography(cur, nconst)
        filtered = filter_filmography(
            films, status=status, decade=decade, year=year, genre=genre, director=director,
            outcome_state=outcome_state,
        )
        return {
            "nconst": nconst, "primary_name": row[0], "label": "catalogued filmography",
            "caveat": "IMDb title.principals alone is not an exhaustive cast list -- this set also includes "
                      "confirmed identity-review resolutions and identifier-verified Wikidata cast statements, "
                      "each labeled with its own source, but a film with none of these three can still be "
                      "missing from here even if the actor was genuinely in it.",
            "total_films": len(films), "returned": len(filtered),
            "outcome_labels": OUTCOME_LABELS, "films": filtered,
        }

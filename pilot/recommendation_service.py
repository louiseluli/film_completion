"""The shared PostgreSQL recommendation service -- the one canonical
ranking path the pilot's recommendations and (checkpoint B) search
both call. Never compares vectors across feature contracts: every
candidate scored here comes from the SAME features.title_vectors build
as the anchor, via SimilarityEngine. recommender.py's SQLite-based
legacy path is a structurally separate feature contract (9 components,
different vocabulary/model versions) and is never mixed with this one
-- see recommender.py's own docstring and RECOMMENDER_WEIGHTS for that
contract.
"""
from __future__ import annotations

from pilot.dedup import exclude_anchor_and_duplicate_titles
from pilot.explain import build_explanation
from pilot.media import FILMS, check_media, filter_tconsts_by_media, media_of, type_label
from pilot.similarity import SimilarityEngine
from pilot.watched_membership import ALL, UNWATCHED, VALID_STATUSES, WATCHED, filter_tconsts_by_status


def latest_build_id(cur) -> str:
    cur.execute(
        "SELECT build_id FROM features.feature_builds WHERE status='complete' ORDER BY completed_at DESC LIMIT 1",
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError("No complete feature build available.")
    return row[0]


# Statuses excluded from ordinary recommendations by default -- only
# ones TMDB has EXPLICITLY reported, never inferred from a missing
# year/runtime/votes (that inference is exactly the bug that let
# tt32094399 "Gods Unknown", status=Canceled, surface as an ordinary
# unwatched recommendation). A NULL release_status ("not yet checked")
# is never excluded -- unknown is not the same claim as confirmed
# unreleased.
DEFAULT_EXCLUDED_RELEASE_STATUSES = ("Planned", "Canceled")


def candidate_pool(cur, media: str, status: str, include_unreleased: bool, *, all_tconsts: list[str] | None = None) -> dict:
    """The ONE definition of "eligible candidates", shared by the recommendations and by any
    read-only comparison so both always rank exactly the same titles.

    Media view first (canonical IMDb title type), then watched status -- both before any ranking,
    so a film is never ranked against a TV series and "all" means all watch statuses within the
    selected view. Then, unless include_unreleased, titles TMDB itself reports as Planned/Canceled
    are dropped. The breakdown names every title dropped and the stored reason (read from
    enrichment.tmdb_detail.release_status at request time -- never assumed from the default setting),
    so "233 in the catalog, 231 eligible" is always explained by listed titles."""
    if all_tconsts is None:
        cur.execute("SELECT tconst FROM core.titles")
        all_tconsts = [r[0] for r in cur.fetchall()]
    in_view_and_status = filter_tconsts_by_status(cur, filter_tconsts_by_media(cur, all_tconsts, media), status)
    excluded: list[dict] = []
    eligible = list(in_view_and_status)
    if not include_unreleased:
        cur.execute(
            "SELECT d.tconst, t.primary_title, t.start_year, d.release_status FROM enrichment.tmdb_detail d "
            "JOIN core.titles t ON t.tconst = d.tconst WHERE d.tconst = ANY(%s) AND d.release_status = ANY(%s) "
            "ORDER BY t.primary_title", (in_view_and_status, list(DEFAULT_EXCLUDED_RELEASE_STATUSES)),
        )
        excluded = [
            {"tconst": t, "primary_title": title, "start_year": year, "release_status": rs,
             "reason": f"TMDB reports its release status as {rs}"}
            for t, title, year, rs in cur.fetchall()
        ]
        dropped = {e["tconst"] for e in excluded}
        eligible = [t for t in in_view_and_status if t not in dropped]
    return {
        "eligible": eligible,
        "breakdown": {
            "in_catalog_for_view_and_status": len(in_view_and_status), "excluded": excluded,
            "excluded_count": len(excluded), "eligible": len(eligible), "include_unreleased": include_unreleased,
            "excluded_statuses": list(DEFAULT_EXCLUDED_RELEASE_STATUSES),
        },
    }


def get_recommendations(
    cur, anchor_tconst: str, status: str = UNWATCHED, top_n: int = 10, include_unreleased: bool = False,
    media: str = FILMS,
) -> dict:
    """Applies the watched-status selector to the candidate pool BEFORE
    ranking -- a candidate excluded by the selector is never scored,
    not merely hidden from the final list. Returns an honest empty
    state (distinct from "scored zero matches") when the selected
    status has no eligible candidates at all, e.g. 'unwatched' before
    checkpoint A2 has imported anything.

    include_unreleased=False (the default) additionally excludes titles
    with a confirmed non-released TMDB status (Planned/Canceled) from
    the CANDIDATE side only -- the anchor itself is never excluded by
    this, matching the same "selector governs results, not the anchor"
    rule as watched-status. Passing include_unreleased=True restores
    them, each still carrying its real release_status so the UI can
    keep labeling it, never silently presenting it as an ordinary
    released film."""
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {VALID_STATUSES}, got {status!r}")
    check_media(media)

    build_id = latest_build_id(cur)
    cur.execute("SELECT tconst FROM core.titles")
    all_tconsts = [r[0] for r in cur.fetchall()]

    # The anchor itself must always be scoreable even if it's excluded
    # by the selector from the CANDIDATE side (e.g. ranking an unwatched
    # film's neighbors should still work once A2 exists) -- the
    # selector governs what counts as a RESULT, not what the anchor is.
    pool = candidate_pool(cur, media, status, include_unreleased, all_tconsts=all_tconsts)
    eligible_candidates = pool["eligible"]
    pool_breakdown = pool["breakdown"]
    candidate_pool_size = len(eligible_candidates)
    cur.execute("SELECT title_type FROM core.titles WHERE tconst=%s", (anchor_tconst,))
    anchor_row = cur.fetchone()
    anchor_media = media_of(anchor_row[0]) if anchor_row else None
    media_info = {
        "media": media, "anchor_media": anchor_media, "anchor_type_label": type_label(anchor_row[0] if anchor_row else None),
        # The anchor is never excluded by the selector, but ranking it against another media
        # view's titles would be a cross-media comparison the page should say out loud.
        "anchor_outside_media": anchor_media is not None and anchor_media != media,
    }

    if anchor_tconst not in all_tconsts:
        raise LookupError(f"{anchor_tconst} is not a known title.")

    engine_pool = list({anchor_tconst, *eligible_candidates})
    engine = SimilarityEngine(cur, build_id, engine_pool)
    raw_results = engine.recommend(anchor_tconst, top_n=top_n * 2)
    raw_results = [r for r in raw_results if r["tconst"] in eligible_candidates]

    if not raw_results:
        return {
            "build_id": build_id, "status": status, "candidate_pool_size": candidate_pool_size,
            "candidate_pool_breakdown": pool_breakdown, **media_info,
            "results": [], "empty": True,
            "empty_reason": (
                f"No unwatched TV titles are in the catalog -- only films were imported as unwatched candidates."
                if status == UNWATCHED and candidate_pool_size == 0 and media != FILMS
                else f"No {status} titles exist in the candidate pool yet -- the candidate import "
                "(checkpoint A2) is the next step." if status in (UNWATCHED,) and candidate_pool_size == 0
                else "No candidates scored above the similarity floor for this anchor and status."
            ),
        }

    cur.execute(
        "SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)",
        ([anchor_tconst] + [r["tconst"] for r in raw_results],),
    )
    key_by_tconst = {t: (title, year) for t, title, year in cur.fetchall()}
    deduped = exclude_anchor_and_duplicate_titles(
        key_by_tconst[anchor_tconst], raw_results, key_by_tconst.get,
    )[:top_n]

    results = []
    for r in deduped:
        explanation = build_explanation(cur, anchor_tconst, r["tconst"], r["component_scores"])
        results.append({
            "tconst": r["tconst"], "score": r["score"], "n_components_used": r["n_components_used"],
            "component_scores": r["component_scores"], **explanation,
        })

    return {
        "build_id": build_id, "status": status, "candidate_pool_size": candidate_pool_size,
        "candidate_pool_breakdown": pool_breakdown, **media_info,
        "results": results, "empty": False, "empty_reason": None,
    }

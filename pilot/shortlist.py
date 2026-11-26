"""Shortlist selection for the recommendation pilot: a diverse sample
of watched titles good candidates can be meaningfully computed for
(real genre + quality coverage), spread across decades/genres/
directors/enrichment-coverage levels -- never selected by any signal
resembling a guess at preference."""
from __future__ import annotations

from pilot.media import FILMS, TV, TV_TYPE_ORDER, check_media, type_label, types_for

# The lower-coverage film anchor for the November review, chosen by the user: a feature film
# with partial (10 of 17) feature coverage, so its explanation shows how missing data matters.
LOWER_COVERAGE_REVIEW_FILM = "tt0056277"   # Night Creatures (1962)


def _decade(start_year: int | None) -> int | None:
    return (start_year // 10) * 10 if start_year is not None else None


def _coverage_level(available_components: int, total_components: int) -> str:
    ratio = available_components / total_components if total_components else 0.0
    if ratio >= 0.8:
        return "rich"
    if ratio >= 0.4:
        return "partial"
    return "sparse"


def build_candidate_pool(cur, build_id: str, media: str = FILMS) -> list[dict]:
    """Every WATCHED title with at least imdb_genre_vector and
    quality_vector available -- the floor for a recommendation that
    can say anything meaningful about shared genre or reception.
    Shortlist anchors are picks FROM what you've already watched, so
    this must stay ledger-scoped even though core.titles now also
    contains checkpoint A2's unwatched candidates (confirmed live: this
    query's pre-A2 'FROM core.titles' with no watched filter started
    surfacing unwatched candidates as shortlist anchors the moment
    candidates were imported -- the exact bug class the A2 correction
    flagged for watched_membership.py, which this module had not yet
    been updated to match)."""
    from pilot.watched_membership import get_watched_tconsts

    watched = get_watched_tconsts(cur)
    cur.execute(
        "SELECT t.tconst, t.primary_title, t.start_year, t.title_type "
        "FROM core.titles t "
        "JOIN features.coverage_masks g ON g.tconst = t.tconst AND g.build_id = %s "
        "  AND g.component = 'imdb_genre_vector' AND g.available = true "
        "JOIN features.coverage_masks q ON q.tconst = t.tconst AND q.build_id = %s "
        "  AND q.component = 'quality_vector' AND q.available = true "
        "WHERE t.tconst = ANY(%s) AND t.title_type = ANY(%s) "
        "ORDER BY t.tconst", (build_id, build_id, list(watched), list(types_for(media))),
    )
    rows = cur.fetchall()
    tconsts = [r[0] for r in rows]

    cur.execute(
        "SELECT tconst, genre FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (tconsts,),
    )
    genres_by_t: dict[str, list[str]] = {}
    for t, g in cur.fetchall():
        genres_by_t.setdefault(t, []).append(g)

    cur.execute(
        "SELECT tcm.tconst, p.primary_name FROM core.title_crew_members tcm "
        "JOIN core.persons p ON p.nconst = tcm.nconst "
        "WHERE tcm.role = 'director' AND tcm.tconst = ANY(%s)", (tconsts,),
    )
    directors_by_t: dict[str, list[str]] = {}
    for t, name in cur.fetchall():
        directors_by_t.setdefault(t, []).append(name)

    cur.execute(
        "SELECT tconst, count(*) FILTER (WHERE available) AS n_avail, count(*) AS n_total "
        "FROM features.coverage_masks WHERE build_id = %s AND tconst = ANY(%s) GROUP BY tconst",
        (build_id, tconsts),
    )
    coverage_by_t = {t: (n_avail, n_total) for t, n_avail, n_total in cur.fetchall()}

    # Of the stored components, only the similarity components feed the displayed score.
    from pilot.similarity import SIMILARITY_COMPONENTS
    cur.execute(
        "SELECT tconst, count(*) FILTER (WHERE available) FROM features.coverage_masks "
        "WHERE build_id = %s AND tconst = ANY(%s) AND component = ANY(%s) GROUP BY tconst",
        (build_id, tconsts, list(SIMILARITY_COMPONENTS)),
    )
    scored_by_t = {t: n for t, n in cur.fetchall()}

    pool = []
    for tconst, primary_title, start_year, title_type in rows:
        n_avail, n_total = coverage_by_t.get(tconst, (0, 1))
        pool.append({
            "tconst": tconst, "primary_title": primary_title, "start_year": start_year, "title_type": title_type,
            "title_type_label": type_label(title_type),
            "decade": _decade(start_year), "genres": sorted(genres_by_t.get(tconst, [])),
            "directors": sorted(directors_by_t.get(tconst, [])),
            "coverage_level": _coverage_level(n_avail, n_total),
            "n_components_available": n_avail, "n_components_total": n_total,
            "n_scored_available": scored_by_t.get(tconst, 0), "n_scored_total": len(SIMILARITY_COMPONENTS),
        })
    return pool


def select_shortlist(cur, build_id: str, n: int = 12, n_preselect: int = 6, media: str = FILMS, pool: list[dict] | None = None) -> dict:
    """Greedy round-robin diversity pick across decade, primary genre,
    director, and coverage level -- deterministic (sorted by tconst
    within each bucket), so the same inputs always produce the same
    shortlist and no run-to-run signal could be read as a preference.

    n_preselect are taken as the first n_preselect of the diversified
    list in selection order -- not a top-rated or most-similar
    subset -- precisely so the preselection carries no implied
    endorsement."""
    if pool is None:
        pool = build_candidate_pool(cur, build_id, media)
    pool_by_tconst = {p["tconst"]: p for p in pool}

    # Decade is the OUTER round-robin key, genre/coverage only break
    # ties WITHIN a decade -- the real spread this function exists for
    # is across decades, and a flat (decade, genre, coverage) key let
    # the many genre sub-buckets of the earliest decades alone fill
    # every slot in a single pass before later decades were ever
    # reached (a real bug: the shortlist came back as 12 films all
    # from 1913-1939). One bucket per decade, each internally ordered
    # by (primary genre, coverage level, tconst), fixes this.
    decade_buckets: dict[object, list[str]] = {}
    for p in pool:
        decade_buckets.setdefault(p["decade"], []).append(p["tconst"])
    for decade, tconsts in decade_buckets.items():
        decade_buckets[decade] = sorted(
            tconsts,
            key=lambda t: (pool_by_tconst[t]["genres"][0] if pool_by_tconst[t]["genres"] else "", pool_by_tconst[t]["coverage_level"], t),
        )

    decade_keys = sorted(decade_buckets.keys(), key=lambda d: d if d is not None else -1)
    selected: list[str] = []
    seen_directors: set[str] = set()
    round_robin_idx = {d: 0 for d in decade_keys}
    while len(selected) < n and any(round_robin_idx[d] < len(decade_buckets[d]) for d in decade_keys):
        for d in decade_keys:
            if len(selected) >= n:
                break
            idx = round_robin_idx[d]
            if idx >= len(decade_buckets[d]):
                continue
            candidate = decade_buckets[d][idx]
            round_robin_idx[d] += 1
            candidate_directors = set(pool_by_tconst[candidate]["directors"])
            # Prefer not to repeat a director already in the shortlist,
            # but don't block entirely if that's all a decade has left.
            if candidate_directors & seen_directors and idx + 1 < len(decade_buckets[d]):
                continue
            selected.append(candidate)
            seen_directors |= candidate_directors

    shortlist = [pool_by_tconst[t] for t in selected]
    return {
        "shortlist": shortlist,
        "preselected_tconsts": selected[:n_preselect],
        "preselection_method": "first n_preselect items in deterministic diversity order; no preference signal used",
    }


def pick_review_anchors(pool: list[dict], n_rich: int = 5, lower_coverage_tconst: str | None = None) -> list[dict]:
    """The suggested anchors for one recommendation-review sitting (Films view): `n_rich`
    watched feature films with the richest descriptive coverage, spread across decades and
    primary genres with distinct directors, plus ONE lower-coverage film so the review shows
    how missing data changes an explanation. Deterministic and preference-blind: coverage,
    decade, genre and director are the only inputs -- never a rating or a guess at taste --
    and ties break on tconst.

    The lower-coverage film is `lower_coverage_tconst` when it is in the pool (the user's own
    choice); otherwise the film with the fewest available components that adds a new decade
    and genre.

    Rich picks must be feature films (title_type 'movie'); decades are chosen evenly across the
    span the rich titles actually cover, then within a decade the title with the most available
    components that adds a new genre and director wins."""
    rich = [p for p in pool if p["coverage_level"] == "rich" and p.get("title_type") == "movie" and p["genres"]]
    decades = sorted({p["decade"] for p in rich if p["decade"] is not None})
    if not decades:
        chosen_decades: list[int] = []
    elif len(decades) <= n_rich:
        chosen_decades = decades
    else:
        chosen_decades = [decades[round(i * (len(decades) - 1) / (n_rich - 1))] for i in range(n_rich)]

    picked: list[dict] = []
    used_genres: set[str] = set()
    used_directors: set[str] = set()
    for decade in chosen_decades:
        options = sorted(
            (p for p in rich if p["decade"] == decade),
            key=lambda p: (
                p["genres"][0] in used_genres, bool(set(p["directors"]) & used_directors),
                -p["n_components_available"], p["tconst"],
            ),
        )
        if options:
            choice = dict(options[0], review_role="rich")
            picked.append(choice)
            used_genres.add(choice["genres"][0])
            used_directors |= set(choice["directors"])

    chosen = {p["tconst"] for p in picked}
    lower = next((p for p in pool if p["tconst"] == lower_coverage_tconst and p["tconst"] not in chosen), None)
    if lower is None:
        used_decades = {p["decade"] for p in picked}
        candidates = sorted(
            (p for p in pool if p["coverage_level"] != "rich" and p["genres"] and p["tconst"] not in chosen
             and p.get("title_type") == "movie"),
            key=lambda p: (p["decade"] in used_decades, p["genres"][0] in used_genres,
                           p["n_components_available"], p["tconst"]),
        )
        lower = candidates[0] if candidates else None
    if lower is not None:
        picked.append(dict(lower, review_role="lower_coverage"))
    return sorted(picked, key=lambda p: (p["start_year"] or 0, p["tconst"]))


def _tv_shortlist(pool: list[dict]) -> list[dict]:
    """The TV view's shortlist: every watched TV title, series first, then miniseries, then
    episodes (then by year), each carrying its type label. No suggested preselection -- the
    review set is a Films-view construct."""
    order = {t: i for i, t in enumerate(TV_TYPE_ORDER)}
    return sorted(pool, key=lambda p: (order.get(p["title_type"], len(order)), p["start_year"] or 0, p["tconst"]))


def component_summary(cur, build_id: str) -> dict:
    """What "17" and "11" mean on the page: how many feature components the build STORES per
    title, versus how many of them the similarity score actually USES."""
    from pilot.similarity import COMPONENT_LABELS, SIMILARITY_COMPONENTS

    cur.execute("SELECT DISTINCT component FROM features.coverage_masks WHERE build_id=%s ORDER BY component", (build_id,))
    stored = [r[0] for r in cur.fetchall()]
    not_scored = [c for c in stored if c not in SIMILARITY_COMPONENTS]
    return {
        "stored": len(stored), "scored": len([c for c in stored if c in SIMILARITY_COMPONENTS]),
        "stored_not_scored": [c.replace("_", " ") for c in not_scored],
    }


def build_review_shortlist(cur, build_id: str, n: int = 12, media: str = FILMS) -> dict:
    """The pilot's shortlist for the selected media view.

    Films: the suggested review anchors first (preselected), then the usual diversity-ordered
    watched films up to `n`. Each review anchor carries its coverage and which similarity
    components are missing for it, so the page can say how that affects its explanation.
    TV: every watched TV title grouped series / miniseries / episode, nothing preselected."""
    from pilot.similarity import COMPONENT_LABELS, SIMILARITY_COMPONENTS

    check_media(media)
    pool = build_candidate_pool(cur, build_id, media)
    if media == TV:
        shortlist = _tv_shortlist(pool)
        return {
            "media": TV, "components": component_summary(cur, build_id), "shortlist": shortlist, "preselected_tconsts": [],
            "preselection_method": "no preselection in the TV view -- pick up to six TV titles as anchors",
        }

    base = select_shortlist(cur, build_id, n=n, n_preselect=0, media=media, pool=pool)
    review = pick_review_anchors(pool, lower_coverage_tconst=LOWER_COVERAGE_REVIEW_FILM)
    review_tconsts = [p["tconst"] for p in review]

    cur.execute(
        "SELECT tconst, component FROM features.coverage_masks WHERE build_id=%s AND tconst = ANY(%s) "
        "AND component = ANY(%s) AND NOT available", (build_id, review_tconsts, list(SIMILARITY_COMPONENTS)),
    )
    missing: dict[str, list[str]] = {}
    for tconst, component in cur.fetchall():
        missing.setdefault(tconst, []).append(COMPONENT_LABELS.get(component, component))
    cur.execute("SELECT tconst FROM enrichment.tmdb_detail WHERE tconst = ANY(%s)", (review_tconsts,))
    has_tmdb = {r[0] for r in cur.fetchall()}
    for p in review:
        p["missing_components"] = sorted(missing.get(p["tconst"], []))
        p["n_similarity_components"] = len(SIMILARITY_COMPONENTS)
        # TMDB detail exists now but a frozen build that predates it cannot use it
        p["tmdb_detail_exists_but_unused_by_frozen_build"] = bool(
            p["tconst"] in has_tmdb and any(c.startswith("TMDB") or "plot" in c for c in p["missing_components"])
        )

    rest = [s for s in base["shortlist"] if s["tconst"] not in set(review_tconsts)]
    shortlist = review + rest[: max(0, n - len(review))]
    return {
        "media": FILMS, "components": component_summary(cur, build_id), "shortlist": shortlist,
        "preselected_tconsts": review_tconsts,
        "preselection_method": (
            "suggested review set: five films with the richest descriptive coverage spread across decades, genres "
            "and directors, plus one chosen lower-coverage film; picked from coverage and spread only -- no rating or "
            "preference signal"
        ),
    }

"""Shortlist selection for the recommendation pilot: a diverse sample
of watched titles good candidates can be meaningfully computed for
(real genre + quality coverage), spread across decades/genres/
directors/enrichment-coverage levels -- never selected by any signal
resembling a guess at preference."""
from __future__ import annotations


def _decade(start_year: int | None) -> int | None:
    return (start_year // 10) * 10 if start_year is not None else None


def _coverage_level(available_components: int, total_components: int) -> str:
    ratio = available_components / total_components if total_components else 0.0
    if ratio >= 0.8:
        return "rich"
    if ratio >= 0.4:
        return "partial"
    return "sparse"


def build_candidate_pool(cur, build_id: str) -> list[dict]:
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
        "SELECT t.tconst, t.primary_title, t.start_year "
        "FROM core.titles t "
        "JOIN features.coverage_masks g ON g.tconst = t.tconst AND g.build_id = %s "
        "  AND g.component = 'imdb_genre_vector' AND g.available = true "
        "JOIN features.coverage_masks q ON q.tconst = t.tconst AND q.build_id = %s "
        "  AND q.component = 'quality_vector' AND q.available = true "
        "WHERE t.tconst = ANY(%s) "
        "ORDER BY t.tconst", (build_id, build_id, list(watched)),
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

    pool = []
    for tconst, primary_title, start_year in rows:
        n_avail, n_total = coverage_by_t.get(tconst, (0, 1))
        pool.append({
            "tconst": tconst, "primary_title": primary_title, "start_year": start_year,
            "decade": _decade(start_year), "genres": sorted(genres_by_t.get(tconst, [])),
            "directors": sorted(directors_by_t.get(tconst, [])),
            "coverage_level": _coverage_level(n_avail, n_total),
            "n_components_available": n_avail, "n_components_total": n_total,
        })
    return pool


def select_shortlist(cur, build_id: str, n: int = 12, n_preselect: int = 6) -> dict:
    """Greedy round-robin diversity pick across decade, primary genre,
    director, and coverage level -- deterministic (sorted by tconst
    within each bucket), so the same inputs always produce the same
    shortlist and no run-to-run signal could be read as a preference.

    n_preselect are taken as the first n_preselect of the diversified
    list in selection order -- not a top-rated or most-similar
    subset -- precisely so the preselection carries no implied
    endorsement."""
    pool = build_candidate_pool(cur, build_id)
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

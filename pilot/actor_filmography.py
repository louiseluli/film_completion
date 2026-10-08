"""An actor's full catalogued filmography with Cinemorgue outcome
state per film -- the "which films did this actor die in?" view the
plain /api/person observations/character_roles lists never answered,
since those only cover films someone has manually annotated.

The base filmography is never IMDb title.principals alone: a
confirmed personal.identity_corrections resolution (this nconst
matched to a Cinemorgue mention for a tconst) is included too, each
film tagged with which source(s) put it there -- a missing
title.principals credit must never silently drop a film a human
reviewer has already confirmed this actor appeared in.

Every film gets exactly one of seven outcome states, in priority
order when more than one death_events row exists for this (nconst,
tconst) pair (e.g. a dual role): a disputed certainty always wins
(don't hide a real disagreement behind a single resolved-looking
state), then a documented reversal, then a documented death, then
explicit survival, then (no event at all for this actor) whatever the
TITLE's own coverage state says about why. Missing information and a
revival are never read as survival at the ending -- that is the one
invariant every state below preserves."""
from __future__ import annotations

OUTCOME_LABELS = {
    "documented_death": "Documented death",
    "death_then_revival": "Documented death, then revival (not evidence of survival at the ending)",
    "explicit_survival": "Explicit survival evidence",
    "checked_no_death_info": "Checked -- no death information for this actor",
    "not_checked": "Not checked",
    "unresolved_identity": "Unresolved identity -- this title's own cast/mentions aren't fully checked",
    "conflicting_evidence": "Conflicting evidence (disputed)",
}


def classify_film_outcome(film_coverage_status: str, events: list[dict]) -> str:
    if any(e.get("certainty") == "disputed" for e in events):
        return "conflicting_evidence"
    if any(e.get("finality") == "reversed" for e in events):
        return "death_then_revival"
    if any(e.get("canonical_outcome") == "dies" for e in events):
        return "documented_death"
    if any(e.get("canonical_outcome") == "survives" for e in events):
        return "explicit_survival"
    if film_coverage_status in ("incomplete_unresolved_people", "manual_review"):
        return "unresolved_identity"
    if film_coverage_status in ("complete", "page_matched_no_death_information"):
        return "checked_no_death_info"
    return "not_checked"   # not_checked, source_absent, or no coverage row at all


def get_actor_filmography(cur, nconst: str) -> list[dict]:
    """Every film in this actor's base filmography (title.principals
    actor/actress credits, UNION any film a confirmed identity
    correction ties this nconst to -- see module docstring), each with
    its outcome classification, the underlying event detail, and the
    provenance of why the film is in scope at all."""
    cur.execute(
        "SELECT tp.tconst FROM core.title_principals tp "
        "WHERE tp.nconst = %s AND tp.category IN ('actor', 'actress')", (nconst,),
    )
    principal_tconsts = {r[0] for r in cur.fetchall()}

    cur.execute(
        "SELECT DISTINCT tconst FROM personal.identity_corrections WHERE nconst = %s AND resolution='confirmed'",
        (nconst,),
    )
    corrected_tconsts = {r[0] for r in cur.fetchall()}
    # Only CURRENT (not superseded/undone) confirmations count -- cheap
    # enough at this scale to just ask the identity_review module
    # directly rather than re-deriving the reduce-to-current logic here.
    if corrected_tconsts:
        from pilot.identity_review import get_current_correction

        confirmed_now = set()
        for tconst in corrected_tconsts:
            cur.execute(
                "SELECT DISTINCT mentioned_name FROM personal.identity_corrections "
                "WHERE nconst=%s AND tconst=%s AND resolution='confirmed'", (nconst, tconst),
            )
            for (mentioned_name,) in cur.fetchall():
                current = get_current_correction(cur, mentioned_name, tconst)
                if current and current["resolution"] == "confirmed" and current["nconst"] == nconst:
                    confirmed_now.add(tconst)
        corrected_tconsts = confirmed_now

    all_tconsts = principal_tconsts | corrected_tconsts
    if not all_tconsts:
        return []

    cur.execute(
        "SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)",
        (list(all_tconsts),),
    )
    title_info = {r[0]: {"primary_title": r[1], "start_year": r[2]} for r in cur.fetchall()}

    cur.execute(
        "SELECT tconst, genre FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (list(all_tconsts),),
    )
    genres_by_t: dict[str, list[str]] = {}
    for t, g in cur.fetchall():
        genres_by_t.setdefault(t, []).append(g)

    cur.execute(
        "SELECT tcm.tconst, p.primary_name FROM core.title_crew_members tcm "
        "JOIN core.persons p ON p.nconst = tcm.nconst "
        "WHERE tcm.role = 'director' AND tcm.tconst = ANY(%s)", (list(all_tconsts),),
    )
    directors_by_t: dict[str, list[str]] = {}
    for t, name in cur.fetchall():
        directors_by_t.setdefault(t, []).append(name)

    cur.execute(
        "SELECT tconst, status FROM reporting.title_cinemorgue_status WHERE tconst = ANY(%s)",
        (list(all_tconsts),),
    )
    status_by_t = dict(cur.fetchall())

    cur.execute(
        "SELECT de.event_id, de.tconst, de.character_name, de.canonical_outcome, de.finality, "
        "de.certainty, de.presentation FROM cinemorgue.death_events de WHERE de.nconst = %s AND de.tconst = ANY(%s)",
        (nconst, list(all_tconsts)),
    )
    events_by_t: dict[str, list[dict]] = {}
    for event_id, t, char_name, outcome, finality, certainty, presentation in cur.fetchall():
        events_by_t.setdefault(t, []).append({
            "event_id": event_id, "character_name": char_name, "canonical_outcome": outcome,
            "finality": finality, "certainty": certainty, "presentation": presentation,
        })

    from pilot.watched_membership import get_watched_tconsts

    watched = get_watched_tconsts(cur)

    results = []
    for tconst in all_tconsts:
        info = title_info.get(tconst)
        if info is None:
            continue
        provenance = []
        if tconst in principal_tconsts:
            provenance.append("imdb_title_principals")
        if tconst in corrected_tconsts:
            provenance.append("confirmed_identity_correction")
        events = events_by_t.get(tconst, [])
        coverage_status = status_by_t.get(tconst, "not_checked")
        results.append({
            "tconst": tconst, "primary_title": info["primary_title"], "start_year": info["start_year"],
            "genres": sorted(genres_by_t.get(tconst, [])), "directors": sorted(directors_by_t.get(tconst, [])),
            "is_watched": tconst in watched, "film_coverage_status": coverage_status,
            "provenance": provenance, "events": events,
            "outcome_state": classify_film_outcome(coverage_status, events),
        })
    results.sort(key=lambda r: (r["start_year"] or 0, r["primary_title"]))
    return results


def filter_filmography(
    films: list[dict], *, status: str = "all", decade: int | None = None, year: int | None = None,
    genre: str | None = None, director: str | None = None, outcome_state: str | None = None,
) -> list[dict]:
    out = films
    if status == "watched":
        out = [f for f in out if f["is_watched"]]
    elif status == "unwatched":
        out = [f for f in out if not f["is_watched"]]
    if decade is not None:
        out = [f for f in out if f["start_year"] is not None and decade <= f["start_year"] < decade + 10]
    if year is not None:
        out = [f for f in out if f["start_year"] == year]
    if genre:
        out = [f for f in out if genre in f["genres"]]
    if director:
        out = [f for f in out if any(director.lower() in d.lower() for d in f["directors"])]
    if outcome_state:
        out = [f for f in out if f["outcome_state"] == outcome_state]
    return out

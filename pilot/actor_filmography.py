"""An actor's full catalogued filmography with Cinemorgue outcome
facts per film -- the "which films did this actor die in?" view the
plain /api/person observations/character_roles lists never answered,
since those only cover films someone has manually annotated.

Membership in the filmography is independent of death coverage: the
base set is IMDb title.principals credits, UNION any film a CONFIRMED
personal.identity_corrections resolution ties this nconst to, UNION
any film an identifier-verified Wikidata cast statement (P345 IMDb-ID
crosslink directly on this nconst, enrichment.wikidata_cast_statements)
documents -- each film tagged with which source(s) put it there. None
of these requires a documented death; an appearance with zero
death_events rows still belongs in the filmography, correctly showing
as "checked, nothing documented" / "not checked" / "unresolved
identity" rather than being silently absent. A missing title.principals
credit, or nobody having manually confirmed a Cinemorgue identity
match, must never make a film disappear.

Outcome facts are never collapsed into one lossy bucket. A character
who dies on screen and is later revived is BOTH a documented death and
a death-then-revival -- not "revival instead of death". A disputed
certainty is a fact about that specific character, not the whole film.
An actor playing two different characters keeps their two outcomes
separate; nothing here infers chronology from event/claim ordering or
database ids, and nothing reads a revival or missing information as
survival at the film's ending."""
from __future__ import annotations

OUTCOME_LABELS = {
    "documented_death": "Documented death (occurred, regardless of what happens afterward)",
    "death_then_revival": "Revived after a documented death (not evidence of survival at the ending)",
    "explicit_survival": "Explicit survival evidence (no death depicted at all)",
    "checked_no_death_info": "Checked -- no death information for this actor",
    "not_checked": "Not checked",
    "unresolved_identity": "Unresolved identity -- this title's own cast/mentions aren't fully checked",
    "conflicting_evidence": "Conflicting evidence (disputed)",
}

# Priority order for choosing ONE tag to show in a compact summary --
# this never hides the others: the full set is always available
# alongside it (film["outcome_tags"], each event's own ["tags"]).
_PRIMARY_PRIORITY = [
    "conflicting_evidence", "death_then_revival", "documented_death",
    "explicit_survival", "unresolved_identity", "checked_no_death_info", "not_checked",
]

_DEATH_DEPICTED = {"permanent_death", "apparent_death", "temporary_or_reversed_death"}


def classify_event(event: dict) -> set[str]:
    """Every fact that applies to ONE character's documented outcome
    -- a set, not a single bucket. death_depiction (was anything
    actually depicted) and finality (did a depicted death stick) are
    independent axes: a reversed death is simultaneously a documented
    death AND a revival, never one OR the other. canonical_outcome
    alone is not used to decide "a death occurred", because a reversed
    death's own canonical_outcome is already 'survives' (what happens
    by the story's end) -- using it here would make "documented_death"
    silently stop matching a death that was later reversed."""
    tags = set()
    if event.get("death_depiction") in _DEATH_DEPICTED:
        tags.add("documented_death")
    if event.get("finality") == "reversed":
        tags.add("death_then_revival")
    if event.get("canonical_outcome") == "survives" and event.get("death_depiction") not in _DEATH_DEPICTED:
        tags.add("explicit_survival")
    if event.get("certainty") == "disputed":
        tags.add("conflicting_evidence")
    return tags


def classify_film_outcome(film_coverage_status: str, events: list[dict]) -> dict:
    """Aggregates across every event (= every distinct character this
    actor played in this film) by UNION, never by one event's fact
    overriding another's. Returns {'tags': sorted list of every
    applicable fact across all characters, 'primary': one tag chosen
    only for compact display, 'per_character': each event with its
    own independent tag set attached}. With zero events, falls back to
    what the TITLE's own coverage state says about why nothing is
    recorded for this actor specifically -- these three fallback tags
    remain mutually exclusive since there is no event data to union."""
    if not events:
        if film_coverage_status in ("incomplete_unresolved_people", "manual_review"):
            fallback = "unresolved_identity"
        elif film_coverage_status in ("complete", "page_matched_no_death_information"):
            fallback = "checked_no_death_info"
        else:
            fallback = "not_checked"
        return {"tags": [fallback], "primary": fallback, "per_character": []}

    per_character = []
    all_tags: set[str] = set()
    for e in events:
        event_tags = classify_event(e)
        per_character.append({**e, "tags": sorted(event_tags)})
        all_tags |= event_tags

    primary = next((t for t in _PRIMARY_PRIORITY if t in all_tags), sorted(all_tags)[0])
    return {"tags": sorted(all_tags), "primary": primary, "per_character": per_character}


def get_actor_filmography(cur, nconst: str) -> list[dict]:
    """Every film in this actor's base filmography -- IMDb
    title.principals, UNION a currently-confirmed identity correction,
    UNION an identifier-verified Wikidata cast statement (see module
    docstring) -- each with its outcome facts, the underlying
    per-character event detail, and the provenance of why the film is
    in scope. A film with zero death_events rows is still included."""
    cur.execute(
        "SELECT tp.tconst FROM core.title_principals tp "
        "WHERE tp.nconst = %s AND tp.category IN ('actor', 'actress')", (nconst,),
    )
    principal_tconsts = {r[0] for r in cur.fetchall()}

    cur.execute(
        "SELECT DISTINCT tconst FROM personal.identity_corrections WHERE nconst = %s AND resolution='confirmed'",
        (nconst,),
    )
    corrected_candidate_tconsts = {r[0] for r in cur.fetchall()}
    # Only CURRENT (not superseded/undone) confirmations count -- cheap
    # enough at this scale to just ask the identity_review module
    # directly rather than re-deriving the reduce-to-current logic here.
    corrected_tconsts: set[str] = set()
    if corrected_candidate_tconsts:
        from pilot.identity_review import get_current_correction

        for tconst in corrected_candidate_tconsts:
            cur.execute(
                "SELECT DISTINCT mentioned_name FROM personal.identity_corrections "
                "WHERE nconst=%s AND tconst=%s AND resolution='confirmed'", (nconst, tconst),
            )
            for (mentioned_name,) in cur.fetchall():
                current = get_current_correction(cur, mentioned_name, tconst)
                if current and current["resolution"] == "confirmed" and current["nconst"] == nconst:
                    corrected_tconsts.add(tconst)

    # Identifier-verified supplemental evidence: a Wikidata cast
    # statement whose person item carries P345 = this exact nconst,
    # most-recent fetch per (tconst, person_qid). This never requires
    # a Cinemorgue mention or a human-confirmed identity_corrections
    # row to have existed at all -- Wikidata's own P345 crosslink IS
    # the identity verification.
    cur.execute(
        "SELECT DISTINCT ON (tconst, person_qid) tconst, person_qid, person_label, character_label "
        "FROM enrichment.wikidata_cast_statements WHERE nconst = %s ORDER BY tconst, person_qid, retrieved_at DESC",
        (nconst,),
    )
    wikidata_tconsts: dict[str, dict] = {}
    for tconst, person_qid, person_label, character_label in cur.fetchall():
        wikidata_tconsts[tconst] = {"person_qid": person_qid, "character_label": character_label}

    all_tconsts = principal_tconsts | corrected_tconsts | set(wikidata_tconsts)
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
        "de.certainty, de.presentation, de.death_depiction FROM cinemorgue.death_events de "
        "WHERE de.nconst = %s AND de.tconst = ANY(%s)",
        (nconst, list(all_tconsts)),
    )
    events_by_t: dict[str, list[dict]] = {}
    for event_id, t, char_name, outcome, finality, certainty, presentation, depiction in cur.fetchall():
        events_by_t.setdefault(t, []).append({
            "event_id": event_id, "character_name": char_name, "canonical_outcome": outcome,
            "finality": finality, "certainty": certainty, "presentation": presentation,
            "death_depiction": depiction,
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
        if tconst in wikidata_tconsts:
            provenance.append("wikidata_cast_statement")
        events = events_by_t.get(tconst, [])
        coverage_status = status_by_t.get(tconst, "not_checked")
        classification = classify_film_outcome(coverage_status, events)
        results.append({
            "tconst": tconst, "primary_title": info["primary_title"], "start_year": info["start_year"],
            "genres": sorted(genres_by_t.get(tconst, [])), "directors": sorted(directors_by_t.get(tconst, [])),
            "is_watched": tconst in watched, "film_coverage_status": coverage_status,
            "provenance": provenance, "events": classification["per_character"],
            "outcome_tags": classification["tags"], "outcome_primary": classification["primary"],
        })
    results.sort(key=lambda r: (r["start_year"] or 0, r["primary_title"]))
    return results


def filter_filmography(
    films: list[dict], *, status: str = "all", decade: int | None = None, year: int | None = None,
    genre: str | None = None, director: str | None = None, outcome_state: str | None = None,
) -> list[dict]:
    """outcome_state matches if the tag is ANY of a film's applicable
    facts (film['outcome_tags']), not just its single 'primary' pick --
    a documented death that was later reversed must still be found by
    the documented_death filter, not only by death_then_revival."""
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
        out = [f for f in out if outcome_state in f["outcome_tags"]]
    return out

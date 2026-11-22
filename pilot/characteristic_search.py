"""Checkpoint B: characteristic search over the current bounded
catalog (watched + checkpoint A2 candidates) -- find titles by actor/
director identity, IMDb core genre, a sourced extended subtype/theme,
year/decade, and language, filtered by watched status. Deliberately
NOT a similarity ranking: every result carries the concrete, checkable
reason it matched EACH requested filter, independent of any score.

Checkpoint C2 adds ending_survives -- "all protagonists demonstrably
survive the canonical ending," evaluated by pilot.survival_evidence and
combinable with every other filter here (e.g. Horror + ending_survives).
Results split into THREE categories when this filter is used: `results`
(confirmed survive), `documented_non_matches` (a reviewed, evidenced,
undisputed protagonist is confirmed dead -- a real, documented verdict,
never conflated with "we don't know"), and `unresolved_possibilities`
(review incomplete, stale, unreviewed, disputed, or genuinely unclear).
A title can also be silently absent because it fails some OTHER filter
entirely -- that's unrelated to these three categories. reveal_spoilers
controls whether the per-protagonist evidence detail (which character,
what happens) is included; the headline reasons never name a character
or describe the evidence, by default. Ending/death evidence never
affects any similarity score -- this module and the recommendation
service are structurally separate.

SOURCED_SUBTYPES is the one place a subtype/theme claim is allowed to
narrow a search -- each entry is a Wikidata genre QID (wdt:P136), the
same evidence checkpoint A2's candidate manifest used to find these
titles in the first place. A title never qualifies for a subtype
filter from its broad IMDb genre alone (e.g. "Comedy" does not imply
"screwball comedy"; "Sci-Fi" does not imply "time travel") -- only a
real Wikidata genre claim does.
"""
from __future__ import annotations

from pilot.survival_evidence import filter_protagonists_survive
from pilot.media import FILMS, MediaError, check_media, filter_tconsts_by_media, type_label
from pilot.watched_membership import ALL, VALID_STATUSES, filter_tconsts_by_status

SOURCED_SUBTYPES = {
    "screwball_comedy": {
        "label": "Screwball comedy",
        "wikidata_genre_qids": ["Q248583"],
    },
    "time_travel": {
        "label": "Time travel",
        "wikidata_genre_qids": ["Q104765957", "Q182154"],
    },
}

PRINCIPAL_CATEGORIES = {"actor", "actress", "director", "producer", "writer", "self", "archive_footage"}
CREW_ROLES = {"director", "writer"}


class CharacteristicSearchError(ValueError):
    pass


def _person_match(cur, nconst: str, roles: list[str] | None) -> tuple[set[str], list[dict]]:
    """Returns (matching tconsts, per-tconst evidence). Distinguishes
    the role actually credited -- e.g. 'Carole Lombard as actress' is a
    different claim from 'Carole Lombard as director', and a caller can
    ask for one specifically rather than getting every credit type
    merged together."""
    wanted_principal = {r for r in (roles or PRINCIPAL_CATEGORIES) if r in PRINCIPAL_CATEGORIES}
    wanted_crew = {r for r in (roles or CREW_ROLES) if r in CREW_ROLES}

    evidence: dict[str, list[str]] = {}
    if wanted_principal:
        cur.execute(
            "SELECT tconst, category FROM core.title_principals WHERE nconst = %s AND category = ANY(%s)",
            (nconst, sorted(wanted_principal)),
        )
        for t, category in cur.fetchall():
            evidence.setdefault(t, []).append(f"credited as {category} (IMDb title.principals)")
    if wanted_crew:
        cur.execute(
            "SELECT tconst, role FROM core.title_crew_members WHERE nconst = %s AND role = ANY(%s)",
            (nconst, sorted(wanted_crew)),
        )
        for t, role in cur.fetchall():
            evidence.setdefault(t, []).append(f"credited as {role} (IMDb title.crew)")
    return set(evidence), evidence


def _subtype_match(cur, subtype_keys: list[str]) -> tuple[set[str], dict[str, list[str]]]:
    all_qids = []
    for key in subtype_keys:
        if key not in SOURCED_SUBTYPES:
            raise CharacteristicSearchError(f"Unknown sourced subtype {key!r}; must be one of {sorted(SOURCED_SUBTYPES)}")
        all_qids.extend(SOURCED_SUBTYPES[key]["wikidata_genre_qids"])
    cur.execute(
        "SELECT tconst, genre_qid, genre_label FROM enrichment.wikidata_genres WHERE genre_qid = ANY(%s)",
        (all_qids,),
    )
    evidence: dict[str, list[str]] = {}
    for t, qid, label in cur.fetchall():
        evidence.setdefault(t, []).append(f"Wikidata-sourced {label} (wdt:P136=wd:{qid})")
    return set(evidence), evidence


def _genre_match(cur, genres: list[str]) -> tuple[set[str], dict[str, list[str]]]:
    cur.execute(
        "SELECT tconst, genre FROM core.title_genres_imdb WHERE genre = ANY(%s)", (genres,),
    )
    evidence: dict[str, list[str]] = {}
    for t, g in cur.fetchall():
        evidence.setdefault(t, []).append(f"IMDb genre: {g}")
    return set(evidence), evidence


def _decade_match(cur, decade: int) -> tuple[set[str], dict[str, list[str]]]:
    cur.execute(
        "SELECT tconst, start_year FROM core.titles WHERE start_year >= %s AND start_year < %s",
        (decade, decade + 10),
    )
    evidence: dict[str, list[str]] = {}
    for t, year in cur.fetchall():
        evidence.setdefault(t, []).append(f"From the {decade}s (start_year={year})")
    return set(evidence), evidence


def _language_match(cur, language: str) -> tuple[set[str], dict[str, list[str]]]:
    cur.execute(
        "SELECT tconst, original_language FROM enrichment.tmdb_detail WHERE original_language = %s", (language,),
    )
    evidence: dict[str, list[str]] = {}
    for t, lang in cur.fetchall():
        evidence.setdefault(t, []).append(f"Original language: {lang}")
    return set(evidence), evidence


def search_titles(
    cur, *,
    person_nconst: str | None = None, person_roles: list[str] | None = None,
    imdb_genres: list[str] | None = None, sourced_subtypes: list[str] | None = None,
    decade: int | None = None, language: str | None = None, ending_survives: bool = False,
    reveal_spoilers: bool = False, status: str = ALL, limit: int = 50, media: str = FILMS,
    offset: int = 0, non_match_offset: int = 0, unresolved_offset: int = 0,
) -> dict:
    """offset / non_match_offset / unresolved_offset page the THREE result lists independently
    (confirmed matches, documented non-matches, unassessed endings), each over a stable sorted
    order, so every result is reachable and a page never repeats or skips one."""
    if status not in VALID_STATUSES:
        raise CharacteristicSearchError(f"status must be one of {VALID_STATUSES}, got {status!r}")
    if limit < 1 or min(offset, non_match_offset, unresolved_offset) < 0:
        raise CharacteristicSearchError("limit must be at least 1 and offsets cannot be negative")
    try:
        check_media(media)
    except MediaError as e:
        raise CharacteristicSearchError(str(e))
    if not any([person_nconst, imdb_genres, sourced_subtypes, decade, language, ending_survives]):
        raise CharacteristicSearchError("at least one filter is required -- a filterless search would return the whole catalog")
    # A shorthand like 30 (meaning "the 1930s") silently matches
    # start_year 30-39 AD -- always empty, never an error, so the
    # wrong input looked like "no matches" instead of "invalid input."
    if decade is not None and (decade < 1800 or decade % 10 != 0):
        raise CharacteristicSearchError(
            f"decade must be a four-digit decade start year (e.g. 1930), got {decade!r}"
        )

    candidate: set[str] | None = None
    evidence_by_filter: list[dict[str, list[str]]] = []

    def apply(matched: set[str], ev: dict[str, list[str]]):
        nonlocal candidate
        candidate = matched if candidate is None else candidate & matched
        evidence_by_filter.append(ev)

    if person_nconst:
        apply(*_person_match(cur, person_nconst, person_roles))
    if imdb_genres:
        apply(*_genre_match(cur, imdb_genres))
    if sourced_subtypes:
        apply(*_subtype_match(cur, sourced_subtypes))
    if decade is not None:
        apply(*_decade_match(cur, decade))
    if language:
        apply(*_language_match(cur, language))

    if candidate is None:
        # ending_survives was the only filter given -- its own base
        # population is "every title," narrowed by the survival check
        # itself below, not by any of the filters above (none ran).
        cur.execute("SELECT tconst FROM core.titles")
        candidate = {r[0] for r in cur.fetchall()}
    # Media view (canonical IMDb title type) first, then watch status -- both before the survival
    # check, the limit and any counting, so every displayed count follows the selected view.
    media_filtered = filter_tconsts_by_media(cur, sorted(candidate), media)
    status_filtered = sorted(filter_tconsts_by_status(cur, media_filtered, status))

    survival_detail: dict = {}
    documented_non_match_tconsts: list[str] = []
    unresolved_survival_tconsts: list[str] = []
    if ending_survives:
        survival = filter_protagonists_survive(cur, status_filtered)
        survival_detail = survival["detail_by_tconst"]
        confirmed_set = set(survival["confirmed"])
        documented_non_match_tconsts = sorted(survival["documented_non_matches"])
        unresolved_survival_tconsts = sorted(survival["unresolved"])
        status_filtered = [t for t in status_filtered if t in confirmed_set]

    total_matched = len(status_filtered)
    page = status_filtered[offset:offset + limit]

    def _build_results(tconsts: list[str], reveal_spoilers: bool = False) -> list[dict]:
        if not tconsts:
            return []
        cur.execute(
            "SELECT tconst, primary_title, start_year, title_type FROM core.titles WHERE tconst = ANY(%s)",
            (tconsts,),
        )
        display = {t: (title, year, ttype) for t, title, year, ttype in cur.fetchall()}
        out = []
        for t in tconsts:
            title, year, ttype = display.get(t, (None, None, None))
            match_reasons = [r for ev in evidence_by_filter for r in ev.get(t, [])]
            entry = {
                "tconst": t, "primary_title": title, "start_year": year, "title_type": ttype,
                "title_type_label": type_label(ttype), "match_reasons": match_reasons,
            }
            if t in survival_detail:
                # The headline reason (e.g. "confirmed dead at the
                # canonical ending") never names a character -- genuine
                # spoiler detail (which character, what evidence) only
                # goes in survival_evidence when explicitly requested,
                # mirroring how death details are already gated behind
                # a reveal elsewhere in the pilot.
                entry["match_reasons"] = match_reasons + survival_detail[t]["reasons"]
                entry["survival_verdict"] = survival_detail[t]["verdict"]
                if reveal_spoilers:
                    entry["survival_evidence"] = survival_detail[t]["protagonists"]
            out.append(entry)
        return out

    results = _build_results(page, reveal_spoilers=reveal_spoilers)

    response = {
        "status": status, "media": media, "total_matched": total_matched, "returned": len(results),
        "offset": offset, "limit": limit,
        "results": results,
        "coverage_caveat": (
            "This search covers only the currently imported catalog and whatever classifications have "
            "actually been documented for it. A title absent from these results may genuinely lack this "
            "characteristic, or may simply not have been checked/imported yet -- absence here is unknown "
            "coverage, never proof of absence."
        ),
    }
    if ending_survives:
        non_match_page = documented_non_match_tconsts[non_match_offset:non_match_offset + limit]
        response["documented_non_matches"] = _build_results(non_match_page, reveal_spoilers=reveal_spoilers)
        response["documented_non_matches_total"] = len(documented_non_match_tconsts)
        response["documented_non_matches_offset"] = non_match_offset

        unresolved_page = unresolved_survival_tconsts[unresolved_offset:unresolved_offset + limit]
        response["unresolved_possibilities"] = _build_results(unresolved_page, reveal_spoilers=reveal_spoilers)
        response["unresolved_possibilities_total"] = len(unresolved_survival_tconsts)
        response["unresolved_possibilities_offset"] = unresolved_offset
    return response

"""Point 2 of this round's second correction: real field-presence
measurement for every watched title, replacing the cohort-progress
panel's prior "enrichment fields populated" card -- which actually
just re-displayed source-level PROCESSING statuses (tmdb_identity.
resolution_state etc.), never whether the fields the recommender and
discovery UI actually read came back populated.

Scope is deliberately the fields something downstream actually reads
(grep-verified against pilot/explain.py, pilot/app.py, pilot/
characteristic_search.py, pipeline/postgres/build_features.py), not
every enrichment table that happens to exist -- enrichment.omdb_facts,
for example, has zero rows in this database and nothing reads it, so
it is correctly out of scope here.

Automated-source fields (plot_text, keywords, extended_themes,
ddd_data, and the two supplemental_genres fields) are reported in
exactly one of six states (never a bare True/False):
  populated           -- the field has real content.
  source_returned_empty -- the identity resolved successfully, but the
                           source genuinely had nothing for this field
                           (a valid, successfully-acquired result, NOT
                           a gap).
  identity_unresolved -- the upstream identity match itself failed
                         (e.g. tmdb_identity.resolution_state='no_match'),
                         so this field was never reachable.
  processing_failed   -- resolution is flagged for another pass
                         (resolution_state='needs_reevaluation').
  not_applicable       -- this field doesn't apply to this title at all
                         (e.g. Wikidata resolution_state='not_applicable').
  unavailable          -- never attempted at all (no row in the
                         identity/resolution table whatsoever).

cinemorgue_evidence and character_ending_assessments/protagonist_set_review
do NOT use that six-state vocabulary -- a real bug this round's second
correction found and fixed was exactly this vocabulary being forced
onto fields it didn't fit: cinemorgue_evidence used to collapse into
identity_unresolved/processing_failed whenever identity resolution was
incomplete, hiding real recorded evidence for 556 watched titles that
have BOTH unresolved cast mentions and already-recorded death events.
It now reports source_assertions/canonical_events (evidence presence,
independent of identity status) and identity_resolution (Cinemorgue's
own six-state status) as separate fields, plus a disputed-events count
that is evidence needing review, never a processing failure.
character_ending_assessments used to label every title with zero
characters defined as 'not_applicable' -- wrong, since any watched
title COULD be reviewed; it is simply not done yet. It now reports
unreviewed (no characters) / pending_review (characters exist, no
CURRENT assessment -- respecting undo/supersession via the same
reduction rule as pilot.character_evidence.get_current_assessment,
not a raw non-undo row count, which a real create-then-undo
reproduction proved could still count as populated) / populated (a
current assessment exists). protagonist_set_review (set-completeness,
pilot.character_evidence.get_protagonist_set_review) is its own,
separate field, never conflated with per-character assessment presence.

IMDb canonical fields (identity, credits, core genres) are reported
separately from supplemental classifications (TMDB/Wikidata genres,
Wikidata themes) which are always labeled with their own source -- the
supplemental fields never substitute for or override the IMDb-sourced
ones. Having at least one credit row establishes AVAILABLE canonical
records, never a claim of exhaustive cast coverage.

Current (live) enrichment coverage is computed fresh against the
enrichment schema every call. The FROZEN feature build's own coverage
(features.coverage_masks, scoped to the exact build_id
pilot.recommendation_service.latest_build_id actually selects for
production recommendations) is reported separately -- the whole point
being that enrichment done after that build completed has NOT entered
recommendation scoring yet, and this view must never imply otherwise.

title_field_detail(cur, tconst) is the per-title drill-down behind
this aggregate matrix -- actual content, missing-field reasons, and
provenance for ONE title, not just a count."""
from __future__ import annotations

_STATUSES = (
    "populated", "source_returned_empty", "identity_unresolved",
    "processing_failed", "not_applicable", "unavailable",
)


def _empty_counts() -> dict[str, int]:
    return dict.fromkeys(_STATUSES, 0)


def _imdb_canonical_status(cur, tconsts: list[str]) -> dict:
    """Base IMDb catalog fields -- identity, credits (principals +
    crew), and core genres. These are the pinned-snapshot catalog every
    watched title was imported from, so 'unavailable' here would mean
    the title itself doesn't properly exist, not a normal enrichment
    gap -- verified these are 100% populated for the current watched
    cohort, but computed live rather than assumed."""
    out = {}
    for field, query in (
        ("identity", "SELECT tconst FROM core.titles WHERE tconst = ANY(%s)"),
        ("credits", "SELECT DISTINCT tconst FROM core.title_principals WHERE tconst = ANY(%s)"),
        ("crew", "SELECT DISTINCT tconst FROM core.title_crew_members WHERE tconst = ANY(%s)"),
        ("core_genres", "SELECT DISTINCT tconst FROM core.title_genres_imdb WHERE tconst = ANY(%s)"),
    ):
        cur.execute(query, (tconsts,))
        populated = {r[0] for r in cur.fetchall()}
        counts = _empty_counts()
        counts["populated"] = len(populated)
        counts["unavailable"] = len(tconsts) - len(populated)
        out[field] = counts
    return out


def _resolution_gated_field(
    cur, tconsts: list[str], *, resolution_table: str, content_exists_query: str,
    no_match_states: set[str], needs_review_states: set[str], not_applicable_states: set[str],
    success_states: set[str],
) -> dict[str, int]:
    """Shared classifier for any field gated by a (tconst, resolution_state)
    table: unavailable if no row at all, identity_unresolved/
    processing_failed/not_applicable per the source's own vocabulary,
    else populated or source_returned_empty depending on whether the
    content query actually found anything for that tconst."""
    cur.execute(f"SELECT tconst, resolution_state FROM {resolution_table} WHERE tconst = ANY(%s)", (tconsts,))
    state_by_tconst = dict(cur.fetchall())
    cur.execute(content_exists_query, (tconsts,))
    has_content = {r[0] for r in cur.fetchall()}

    counts = _empty_counts()
    for tconst in tconsts:
        state = state_by_tconst.get(tconst)
        if state is None:
            counts["unavailable"] += 1
        elif state in no_match_states:
            counts["identity_unresolved"] += 1
        elif state in needs_review_states:
            counts["processing_failed"] += 1
        elif state in not_applicable_states:
            counts["not_applicable"] += 1
        elif state in success_states:
            counts["populated" if tconst in has_content else "source_returned_empty"] += 1
        else:
            counts["unavailable"] += 1
    return counts


def _tmdb_gated(cur, tconsts, content_exists_query):
    return _resolution_gated_field(
        cur, tconsts, resolution_table="enrichment.tmdb_identity", content_exists_query=content_exists_query,
        no_match_states={"no_match"}, needs_review_states={"needs_reevaluation"},
        not_applicable_states=set(), success_states={"matched"},
    )


def _wikidata_gated(cur, tconsts, content_exists_query):
    return _resolution_gated_field(
        cur, tconsts, resolution_table="enrichment.wikidata_facts", content_exists_query=content_exists_query,
        no_match_states=set(), needs_review_states=set(),
        not_applicable_states={"not_applicable"}, success_states={"full_success_with_data", "full_success_empty"},
    )


def _ddd_gated(cur, tconsts, content_exists_query):
    return _resolution_gated_field(
        cur, tconsts, resolution_table="enrichment.ddd_content", content_exists_query=content_exists_query,
        no_match_states={"no_match"}, needs_review_states=set(),
        not_applicable_states=set(), success_states={"matched"},
    )


def _plot_text_status(cur, tconsts: list[str]) -> dict:
    return _tmdb_gated(
        cur, tconsts,
        "SELECT tconst FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND overview IS NOT NULL AND overview != ''",
    )


def _tmdb_keywords_status(cur, tconsts: list[str]) -> dict:
    return _tmdb_gated(cur, tconsts, "SELECT DISTINCT tconst FROM enrichment.tmdb_keywords WHERE tconst = ANY(%s)")


def _wikidata_themes_status(cur, tconsts: list[str]) -> dict:
    return _wikidata_gated(cur, tconsts, "SELECT DISTINCT tconst FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)")


def _ddd_data_status(cur, tconsts: list[str]) -> dict:
    return _ddd_gated(cur, tconsts, "SELECT DISTINCT tconst FROM enrichment.ddd_triggers WHERE tconst = ANY(%s)")


def _supplemental_genres(cur, tconsts: list[str]) -> dict:
    """Supplemental genre CLASSIFICATIONS -- always reported with their
    own source label, never merged into or presented as IMDb's core
    genres (see _imdb_canonical_status's 'core_genres' field, which is
    the only canonical one)."""
    return {
        "tmdb_genres": _tmdb_gated(cur, tconsts, "SELECT DISTINCT tconst FROM enrichment.tmdb_genres WHERE tconst = ANY(%s)"),
        "wikidata_genres": _wikidata_gated(cur, tconsts, "SELECT DISTINCT tconst FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)"),
    }


def _cinemorgue_evidence_status(cur, tconsts: list[str]) -> dict:
    """Real bug fixed this round: the old version forced EVERY title
    with status='incomplete_unresolved_people' (or 'manual_review')
    into identity_unresolved/processing_failed regardless of whether
    cinemorgue.outcome_claims/death_events actually had rows for it --
    silently hiding real evidence for the 556 watched titles that have
    BOTH unresolved cast mentions AND already-recorded death events
    (confirmed live before this fix). Evidence presence and identity-
    resolution completeness are now two INDEPENDENT axes, neither one
    gating the other:

      source_assertions / canonical_events: whether this title has any
        outcome_claims / death_events row at all, computed the SAME way
        regardless of identity-resolution status -- a title can be
        'populated' here while still being 'incomplete_unresolved_people'
        in identity_resolution below. Documented survival and disputed-
        but-recorded claims both count as evidence present; a disputed
        event is evidence needing review, not a processing failure, so
        it is reported in disputed_events_pending_review_count, never
        folded into a 'processing_failed' evidence state.
      identity_resolution: reporting.title_cinemorgue_status's own
        status, kept as its own field -- never used here to decide
        whether evidence counts as present."""
    cur.execute("SELECT tconst, status FROM reporting.title_cinemorgue_status WHERE tconst = ANY(%s)", (tconsts,))
    status_by_tconst = dict(cur.fetchall())
    cur.execute("SELECT DISTINCT tconst FROM cinemorgue.outcome_claims WHERE tconst = ANY(%s)", (tconsts,))
    has_claims = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT DISTINCT tconst FROM cinemorgue.death_events WHERE tconst = ANY(%s)", (tconsts,))
    has_events = {r[0] for r in cur.fetchall()}
    cur.execute(
        "SELECT DISTINCT tconst FROM cinemorgue.death_events WHERE tconst = ANY(%s) AND certainty = 'disputed'",
        (tconsts,),
    )
    has_disputed = {r[0] for r in cur.fetchall()}

    source_assertions = _empty_counts()
    canonical_events = _empty_counts()
    identity_resolution = {
        "complete": 0, "incomplete_unresolved_people": 0, "manual_review_disputed": 0,
        "not_applicable_source_absent": 0, "not_checked": 0,
    }
    disputed_count = 0
    for tconst in tconsts:
        status = status_by_tconst.get(tconst)
        if status is None or status in ("not_checked", "source_absent"):
            source_assertions["unavailable"] += 1
            canonical_events["unavailable"] += 1
        else:
            source_assertions["populated" if tconst in has_claims else "source_returned_empty"] += 1
            canonical_events["populated" if tconst in has_events else "source_returned_empty"] += 1

        if status is None or status == "not_checked":
            identity_resolution["not_checked"] += 1
        elif status == "source_absent":
            identity_resolution["not_applicable_source_absent"] += 1
        elif status == "incomplete_unresolved_people":
            identity_resolution["incomplete_unresolved_people"] += 1
        elif status == "manual_review":
            identity_resolution["manual_review_disputed"] += 1
        else:
            identity_resolution["complete"] += 1

        if tconst in has_disputed:
            disputed_count += 1

    return {
        "source_assertions": source_assertions, "canonical_events": canonical_events,
        "identity_resolution": identity_resolution, "disputed_events_pending_review_count": disputed_count,
    }


def _character_ending_assessment_status(cur, tconsts: list[str]) -> dict:
    """Real bug fixed this round, found by the controller with a direct
    create-then-undo reproduction: the old COUNT(...) FILTER (WHERE
    action != 'undo') matched any character with ANY non-undo row in
    its history, including a 'create' row that was LATER undone -- an
    assessment followed by an undo still counted as populated. Fixed
    to use the bulk equivalent of pilot.character_evidence._reduce_to_current
    (the existing current-assessment reducer): the highest
    assessment_id per character_id can never itself be superseded
    (nothing newer exists to point back at it), so DISTINCT ON ...
    ORDER BY assessment_id DESC per character, excluding action='undo',
    reproduces that reducer's result in bulk -- verified to agree with
    it (see tests/test_enrichment_field_matrix.py).

    Also fixed per this round's correction: zero characters defined is
    'unreviewed', never 'not_applicable' -- every watched title COULD
    have characters defined and assessed; nothing here is conceptually
    inapplicable to any of them, it is simply not yet done. A title
    with characters but no CURRENT assessment is 'pending_review', not
    'source_returned_empty' (that status implies a source was queried
    and came back empty, which doesn't describe a personal review step
    nobody has started)."""
    cur.execute(
        "SELECT c.tconst, c.character_id, latest.action FROM personal.characters c "
        "LEFT JOIN (SELECT DISTINCT ON (character_id) character_id, action FROM personal.character_assessments "
        "ORDER BY character_id, assessment_id DESC) latest ON latest.character_id = c.character_id "
        "WHERE c.tconst = ANY(%s)",
        (tconsts,),
    )
    actions_by_title: dict[str, list[str | None]] = {}
    for tconst, _character_id, action in cur.fetchall():
        actions_by_title.setdefault(tconst, []).append(action)

    counts = {"unreviewed": 0, "pending_review": 0, "populated": 0}
    for tconst in tconsts:
        actions = actions_by_title.get(tconst)
        if not actions:
            counts["unreviewed"] += 1
        elif any(a is not None and a != "undo" for a in actions):
            counts["populated"] += 1
        else:
            counts["pending_review"] += 1
    return counts


def _protagonist_set_review_status(cur, tconsts: list[str]) -> dict:
    """Protagonist-SET completeness (pilot.character_evidence.
    get_protagonist_set_review) kept as its OWN field, separate from
    individual character/ending assessment presence above -- a title
    can have every character assessed yet never have had its set
    reviewed as complete, and vice versa is meaningless but the two
    questions are still answered independently, never inferred from
    each other."""
    cur.execute(
        "SELECT tconst, is_complete FROM personal.title_protagonist_set_review WHERE tconst = ANY(%s)", (tconsts,),
    )
    reviewed = dict(cur.fetchall())
    counts = {"reviewed_complete": 0, "reviewed_incomplete": 0, "not_reviewed": 0}
    for tconst in tconsts:
        if tconst not in reviewed:
            counts["not_reviewed"] += 1
        elif reviewed[tconst]:
            counts["reviewed_complete"] += 1
        else:
            counts["reviewed_incomplete"] += 1
    return counts


def build_enrichment_field_matrix(cur, tconsts: list[str]) -> dict:
    return {
        "imdb_canonical": _imdb_canonical_status(cur, tconsts),
        "plot_text": _plot_text_status(cur, tconsts),
        "keywords": _tmdb_keywords_status(cur, tconsts),
        "extended_themes": _wikidata_themes_status(cur, tconsts),
        "ddd_data": _ddd_data_status(cur, tconsts),
        "cinemorgue_evidence": _cinemorgue_evidence_status(cur, tconsts),
        "character_ending_assessments": _character_ending_assessment_status(cur, tconsts),
        "protagonist_set_review": _protagonist_set_review_status(cur, tconsts),
        "supplemental_genres": _supplemental_genres(cur, tconsts),
        "note": (
            "imdb_canonical reports the available canonical IMDb principals/crew/genre RECORDS this "
            "catalog has -- having at least one credit row does not by itself establish exhaustive cast "
            "coverage for a title; IMDb simply stays the canonical source for whatever names/credits/core "
            "genres it does carry, never a claim that the list is complete. supplemental_genres (TMDB- and "
            "Wikidata-sourced) are always shown with their own source label and never override or merge "
            "into imdb_canonical.core_genres. cinemorgue_evidence.source_assertions/canonical_events are "
            "independent of cinemorgue_evidence.identity_resolution -- a title can have real recorded "
            "evidence AND incomplete identity resolution at the same time; neither hides the other. "
            "character_ending_assessments and protagonist_set_review are both personal review steps: "
            "'unreviewed'/'not_reviewed' means not yet done, never 'not applicable' -- every watched title "
            "could in principle be reviewed. Every field here is this title's CURRENT, live enrichment "
            "state -- see frozen_feature_build_coverage for what the ACTIVE recommendation feature build "
            "actually has, which can lag behind this."
        ),
    }


def frozen_feature_build_coverage(cur, tconsts: list[str]) -> dict:
    """features.coverage_masks for the build_id the recommendation
    service itself actually selects right now -- reuses
    pilot.recommendation_service.latest_build_id directly (the exact
    same function pilot/app.py's live endpoints call), rather than
    re-deriving an equivalent query that could silently drift from
    what production actually uses. Never conflate this with
    build_enrichment_field_matrix above, which reflects live enrichment
    state that may be newer than the last completed build."""
    from pilot.recommendation_service import latest_build_id

    try:
        build_id = latest_build_id(cur)
    except RuntimeError:
        return {"build_id": None, "components": {}}
    cur.execute(
        "SELECT component, available, COUNT(*) FROM features.coverage_masks "
        "WHERE build_id = %s AND tconst = ANY(%s) GROUP BY component, available",
        (build_id, tconsts),
    )
    components: dict[str, dict[str, int]] = {}
    for component, available, count in cur.fetchall():
        components.setdefault(component, {"available_true": 0, "available_false": 0})
        components[component]["available_true" if available else "available_false"] = count
    return {"build_id": build_id, "components": components}


def title_field_detail(cur, tconst: str) -> dict:
    """The per-title drill-down behind the aggregate matrix: actual
    content (or the specific reason it's missing) and provenance for
    ONE title, so a gap found in the aggregate counts can actually be
    inspected rather than only counted."""
    cur.execute("SELECT primary_title, start_year FROM core.titles WHERE tconst=%s", (tconst,))
    row = cur.fetchone()
    if row is None:
        return {"tconst": tconst, "found": False}
    primary_title, start_year = row

    cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst=%s ORDER BY rank", (tconst,))
    core_genres = [r[0] for r in cur.fetchall()]
    cur.execute(
        "SELECT p.primary_name, tp.category FROM core.title_principals tp "
        "JOIN core.persons p ON p.nconst = tp.nconst WHERE tp.tconst=%s ORDER BY tp.ordering", (tconst,),
    )
    credits = [{"name": name, "category": category} for name, category in cur.fetchall()]
    cur.execute(
        "SELECT p.primary_name, tcm.role FROM core.title_crew_members tcm "
        "JOIN core.persons p ON p.nconst = tcm.nconst WHERE tcm.tconst=%s", (tconst,),
    )
    crew = [{"name": name, "role": role} for name, role in cur.fetchall()]

    cur.execute(
        "SELECT ti.resolution_state, td.overview, td.tagline FROM enrichment.tmdb_identity ti "
        "LEFT JOIN enrichment.tmdb_detail td ON td.tconst = ti.tconst WHERE ti.tconst=%s", (tconst,),
    )
    tmdb_row = cur.fetchone()
    cur.execute("SELECT keyword FROM enrichment.tmdb_keywords WHERE tconst=%s", (tconst,))
    keywords = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT genre FROM enrichment.tmdb_genres WHERE tconst=%s", (tconst,))
    tmdb_genres = [r[0] for r in cur.fetchall()]

    cur.execute("SELECT resolution_state FROM enrichment.wikidata_facts WHERE tconst=%s", (tconst,))
    wikidata_row = cur.fetchone()
    cur.execute("SELECT theme_label, theme_source FROM enrichment.wikidata_themes WHERE tconst=%s", (tconst,))
    themes = [{"label": label, "source": source} for label, source in cur.fetchall()]
    cur.execute("SELECT genre_label FROM enrichment.wikidata_genres WHERE tconst=%s", (tconst,))
    wikidata_genres = [r[0] for r in cur.fetchall()]

    cur.execute("SELECT resolution_state FROM enrichment.ddd_content WHERE tconst=%s", (tconst,))
    ddd_row = cur.fetchone()
    cur.execute("SELECT topic_name, category, result FROM enrichment.ddd_triggers WHERE tconst=%s", (tconst,))
    ddd_triggers = [{"topic": t, "category": c, "result": r} for t, c, r in cur.fetchall()]

    cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (tconst,))
    cinemorgue_row = cur.fetchone()
    cur.execute(
        "SELECT character_name, original_text_excerpt, outcome_claimed FROM cinemorgue.outcome_claims "
        "WHERE tconst=%s", (tconst,),
    )
    claims = [{"character_name": c, "excerpt": e, "outcome_claimed": o} for c, e, o in cur.fetchall()]
    cur.execute(
        "SELECT character_name, canonical_outcome, finality, certainty, death_depiction FROM "
        "cinemorgue.death_events WHERE tconst=%s", (tconst,),
    )
    events = [
        {"character_name": c, "canonical_outcome": o, "finality": f, "certainty": ce, "death_depiction": d}
        for c, o, f, ce, d in cur.fetchall()
    ]
    cur.execute(
        "SELECT DISTINCT um.mentioned_name, um.character_name FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id WHERE tm.tconst=%s", (tconst,),
    )
    unresolved_mentions = [{"mentioned_name": n, "character_name": c} for n, c in cur.fetchall()]

    from pilot.character_evidence import get_characters_for_title, get_protagonist_set_review

    characters = get_characters_for_title(cur, tconst)
    protagonist_review = get_protagonist_set_review(cur, tconst)

    return {
        "tconst": tconst, "found": True, "primary_title": primary_title, "start_year": start_year,
        "imdb_canonical": {"core_genres": core_genres, "credits": credits, "crew": crew},
        "plot_text": {
            "resolution_state": tmdb_row[0] if tmdb_row else None,
            "overview": tmdb_row[1] if tmdb_row else None, "tagline": tmdb_row[2] if tmdb_row else None,
        },
        "keywords": {"resolution_state": tmdb_row[0] if tmdb_row else None, "keywords": keywords},
        "extended_themes": {"resolution_state": wikidata_row[0] if wikidata_row else None, "themes": themes},
        "ddd_data": {"resolution_state": ddd_row[0] if ddd_row else None, "triggers": ddd_triggers},
        "cinemorgue_evidence": {
            "identity_resolution_status": cinemorgue_row[0] if cinemorgue_row else None,
            "source_assertions": claims, "canonical_events": events, "unresolved_mentions": unresolved_mentions,
        },
        "character_ending_assessments": characters,
        "protagonist_set_review": protagonist_review,
        "supplemental_genres": {
            "tmdb": {"resolution_state": tmdb_row[0] if tmdb_row else None, "genres": tmdb_genres},
            "wikidata": {"resolution_state": wikidata_row[0] if wikidata_row else None, "genres": wikidata_genres},
        },
    }

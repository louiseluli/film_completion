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

Every field is reported in exactly one of six states (never a bare
True/False):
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
                         (e.g. character/ending assessments before any
                         character has been manually defined for it --
                         a personal review step, not an automated
                         enrichment gap).
  unavailable          -- never attempted at all (no row in the
                         identity/resolution table whatsoever).

IMDb canonical fields (identity, credits, core genres) are reported
separately from supplemental classifications (TMDB/Wikidata genres,
Wikidata themes) which are always labeled with their own source -- the
supplemental fields never substitute for or override the IMDb-sourced
ones.

Current (live) enrichment coverage is computed fresh against the
enrichment schema every call. The FROZEN feature build's own coverage
(features.coverage_masks, from whichever build is currently
features.feature_builds.status='complete') is reported separately --
the whole point being that enrichment done after that build completed
has NOT entered recommendation scoring yet, and this view must never
imply otherwise."""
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
    """Gated by reporting.title_cinemorgue_status's own six-state
    vocabulary (migration 031) rather than a resolution_state column --
    Cinemorgue coverage already has its own, richer status model
    (see pilot.watched_cohort_progress), mapped onto the shared
    six-state vocabulary here so it sits in the same matrix as every
    other field."""
    cur.execute(
        "SELECT tconst, status FROM reporting.title_cinemorgue_status WHERE tconst = ANY(%s)", (tconsts,),
    )
    status_by_tconst = dict(cur.fetchall())
    cur.execute(
        "SELECT DISTINCT tconst FROM cinemorgue.death_events WHERE tconst = ANY(%s)", (tconsts,),
    )
    has_events = {r[0] for r in cur.fetchall()}

    counts = _empty_counts()
    for tconst in tconsts:
        status = status_by_tconst.get(tconst)
        if status is None or status == "not_checked":
            counts["unavailable"] += 1
        elif status == "source_absent":
            counts["unavailable"] += 1
        elif status == "incomplete_unresolved_people":
            counts["identity_unresolved"] += 1
        elif status == "manual_review":
            counts["processing_failed"] += 1
        elif status in ("complete", "page_matched_no_death_information"):
            counts["populated" if tconst in has_events else "source_returned_empty"] += 1
        else:
            counts["unavailable"] += 1
    return counts


def _character_ending_assessment_status(cur, tconsts: list[str]) -> dict:
    """not_applicable when zero characters have been manually defined
    for this title -- this is a deliberate personal review step the
    user opts into per film, never an automated enrichment gap."""
    cur.execute(
        "SELECT c.tconst, COUNT(DISTINCT c.character_id), "
        "COUNT(DISTINCT ca.character_id) FILTER (WHERE ca.action != 'undo') "
        "FROM personal.characters c LEFT JOIN personal.character_assessments ca ON ca.character_id = c.character_id "
        "WHERE c.tconst = ANY(%s) GROUP BY c.tconst",
        (tconsts,),
    )
    rows = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    counts = _empty_counts()
    for tconst in tconsts:
        char_count, assessed_count = rows.get(tconst, (0, 0))
        if char_count == 0:
            counts["not_applicable"] += 1
        elif assessed_count > 0:
            counts["populated"] += 1
        else:
            counts["source_returned_empty"] += 1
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
        "supplemental_genres": _supplemental_genres(cur, tconsts),
        "note": (
            "IMDb canonical fields (identity, credits, crew, core_genres) are the only ones treated as "
            "canonical names/credits/genres anywhere in this app. supplemental_genres (TMDB- and "
            "Wikidata-sourced) are always shown with their own source label and never override or merge "
            "into the IMDb core_genres field. Every field below is this title's CURRENT, live enrichment "
            "state -- see frozen_feature_build_coverage for what the ACTIVE recommendation feature build "
            "actually has, which can lag behind this."
        ),
    }


def frozen_feature_build_coverage(cur, tconsts: list[str]) -> dict:
    """features.coverage_masks for the current build_id, scoped to
    these tconsts -- this is what recommendation scoring ACTUALLY has
    today. Never conflate this with build_enrichment_field_matrix
    above, which reflects live enrichment state that may be newer than
    the last completed build."""
    cur.execute(
        "SELECT build_id FROM features.feature_builds WHERE status='complete' ORDER BY completed_at DESC LIMIT 1",
    )
    row = cur.fetchone()
    if row is None:
        return {"build_id": None, "components": {}}
    build_id = row[0]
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

"""Checkpoint C1: character-level narrative-role and ending-state
evidence (migration 043/044) -- a new evidence layer, entirely separate
from personal.watch_reactions (a reaction to the FILM), the existing
personal.manual_death_observations (untouched, no stable character
identity), and imported cinemorgue.* death events.

Characters are scoped to ONE film (character_id never spans films, even
for a recast role -- see the migration's own docstring). Portrayals are
many-to-many: one character can have more than one portrayal (recast,
young/old, flashback actor), and one actor can portray more than one
character in the same film (dual roles). Assessments are append-only,
the same create/edit/undo pattern as manual_death_observations.
"""
from __future__ import annotations

NARRATIVE_ROLES = ("protagonist", "supporting", "unresolved")
ENDING_STATES = ("alive", "dead", "unclear", "not_reviewed")
REVIEW_STATUSES = ("unreviewed", "reviewed", "disputed")


class CharacterEvidenceError(ValueError):
    pass


def create_character(cur, tconst: str, name: str, note: str | None = None) -> int:
    cur.execute(
        "INSERT INTO personal.characters (tconst, name, note) VALUES (%s, %s, %s) RETURNING character_id",
        (tconst, name, note),
    )
    return cur.fetchone()[0]


def add_portrayal(
    cur, character_id: int, *, nconst: str | None = None, unresolved_actor_name: str | None = None,
    note: str | None = None,
) -> int:
    if nconst is None and unresolved_actor_name is None:
        raise CharacterEvidenceError("Either nconst or unresolved_actor_name is required.")
    if nconst is not None:
        cur.execute("SELECT 1 FROM core.persons WHERE nconst = %s", (nconst,))
        if cur.fetchone() is None:
            raise CharacterEvidenceError(f"Unknown nconst {nconst!r} -- must be a real core.persons identity.")
    cur.execute(
        "INSERT INTO personal.character_portrayals (character_id, nconst, unresolved_actor_name, note) "
        "VALUES (%s, %s, %s, %s) RETURNING portrayal_id",
        (character_id, nconst, unresolved_actor_name, note),
    )
    return cur.fetchone()[0]


def save_assessment(
    cur, character_id: int, narrative_role: str, ending_state: str, *,
    evidence: str | None = None, source: str | None = None, review_status: str = "unreviewed",
    supersedes_assessment_id: int | None = None,
) -> int:
    """Draft entry stays simple: narrative_role/ending_state alone, with
    review_status defaulting to 'unreviewed', is a valid save -- useful
    for jotting down a guess or a half-formed note. But review_status=
    'reviewed' is an explicit confirmation action, not a dropdown
    default, and REQUIRES a real evidence basis -- a bare role/ending
    selection with no evidence text is indistinguishable from a guess,
    and must never be accepted as 'reviewed'. Personal viewing notes
    count as evidence; no external URL is required. Confirmed live bug
    this guards against: an 'unreviewed', evidence-less assessment
    ('Dorothy Gale', alive, no evidence/source) still passed the
    strict survival filter once the protagonist-set-complete checkbox
    was set, because the filter only checked for review_status=
    'disputed' -- never required review_status=='reviewed' at all. That
    filter-side gap is fixed in pilot.survival_evidence; this is the
    save-side half: 'reviewed' cannot even be recorded without
    evidence, so the two checks reinforce each other instead of only
    one of them mattering."""
    if narrative_role not in NARRATIVE_ROLES:
        raise CharacterEvidenceError(f"narrative_role must be one of {NARRATIVE_ROLES}, got {narrative_role!r}")
    if ending_state not in ENDING_STATES:
        raise CharacterEvidenceError(f"ending_state must be one of {ENDING_STATES}, got {ending_state!r}")
    if review_status not in REVIEW_STATUSES:
        raise CharacterEvidenceError(f"review_status must be one of {REVIEW_STATUSES}, got {review_status!r}")
    if review_status == "reviewed" and not (evidence and evidence.strip()):
        raise CharacterEvidenceError(
            "review_status='reviewed' requires a non-empty evidence basis (a personal viewing note is "
            "sufficient -- no external URL is required). Save as review_status='unreviewed' for a draft "
            "entry with no evidence yet."
        )
    # Same bug class caught in manual_enrichment.py's save_observation:
    # action must reflect whether this supersedes a prior row, never
    # hardcoded.
    action = "edit" if supersedes_assessment_id is not None else "create"
    cur.execute(
        "INSERT INTO personal.character_assessments "
        "(character_id, narrative_role, ending_state, evidence, source, review_status, action, supersedes_assessment_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING assessment_id",
        (character_id, narrative_role, ending_state, evidence, source, review_status, action, supersedes_assessment_id),
    )
    return cur.fetchone()[0]


def undo_assessment(cur, assessment_id: int) -> int:
    cur.execute("SELECT character_id FROM personal.character_assessments WHERE assessment_id = %s", (assessment_id,))
    row = cur.fetchone()
    if row is None:
        raise CharacterEvidenceError(f"No assessment {assessment_id}")
    character_id = row[0]
    cur.execute(
        "INSERT INTO personal.character_assessments (character_id, action, supersedes_assessment_id) "
        "VALUES (%s, 'undo', %s) RETURNING assessment_id",
        (character_id, assessment_id),
    )
    return cur.fetchone()[0]


def _reduce_to_current(rows: list[dict]) -> list[dict]:
    """Same reduction rule as manual_enrichment.py's own
    _reduce_to_current: the "current" state per character_id is the
    latest row in insertion order that is not itself superseded and
    whose latest-in-chain action isn't 'undo'."""
    superseded_ids = {r["supersedes_assessment_id"] for r in rows if r["supersedes_assessment_id"]}
    latest_by_character: dict[int, dict] = {}
    for r in rows:
        if r["assessment_id"] in superseded_ids:
            continue
        latest_by_character[r["character_id"]] = r
    return [r for r in latest_by_character.values() if r["action"] != "undo"]


_ASSESSMENT_COLUMNS = [
    "assessment_id", "character_id", "narrative_role", "ending_state", "evidence",
    "source", "review_status", "action", "supersedes_assessment_id", "created_at",
]


def get_current_assessment(cur, character_id: int) -> dict | None:
    cur.execute(
        f"SELECT {', '.join(_ASSESSMENT_COLUMNS)} FROM personal.character_assessments "
        "WHERE character_id = %s ORDER BY assessment_id", (character_id,),
    )
    rows = [dict(zip(_ASSESSMENT_COLUMNS, row, strict=True)) for row in cur.fetchall()]
    current = _reduce_to_current(rows)
    return current[0] if current else None


def get_characters_for_title(cur, tconst: str) -> list[dict]:
    """Every character for this title, each with its portrayals and
    current assessment (None if never assessed -- a character can
    exist with zero assessments, e.g. just added and not yet reviewed)."""
    cur.execute(
        "SELECT character_id, name, note FROM personal.characters WHERE tconst = %s ORDER BY character_id", (tconst,),
    )
    characters = [{"character_id": cid, "name": name, "note": note, "portrayals": [], "current_assessment": None}
                  for cid, name, note in cur.fetchall()]
    if not characters:
        return characters
    by_id = {c["character_id"]: c for c in characters}
    character_ids = list(by_id)

    cur.execute(
        "SELECT cp.portrayal_id, cp.character_id, cp.nconst, p.primary_name, cp.unresolved_actor_name, cp.note "
        "FROM personal.character_portrayals cp LEFT JOIN core.persons p ON p.nconst = cp.nconst "
        "WHERE cp.character_id = ANY(%s) ORDER BY cp.portrayal_id", (character_ids,),
    )
    for portrayal_id, character_id, nconst, actor_name, unresolved_name, note in cur.fetchall():
        by_id[character_id]["portrayals"].append({
            "portrayal_id": portrayal_id, "nconst": nconst,
            "actor_name": actor_name or unresolved_name, "is_resolved": nconst is not None, "note": note,
        })

    cur.execute(
        f"SELECT {', '.join(_ASSESSMENT_COLUMNS)} FROM personal.character_assessments "
        "WHERE character_id = ANY(%s) ORDER BY assessment_id", (character_ids,),
    )
    rows = [dict(zip(_ASSESSMENT_COLUMNS, row, strict=True)) for row in cur.fetchall()]
    for current in _reduce_to_current(rows):
        by_id[current["character_id"]]["current_assessment"] = current

    return characters


def get_current_assessments_for_actor(cur, nconst: str) -> list[dict]:
    """Actor-page aggregation (the 'Vincent Price query' use case):
    every character this actor is linked to via a REAL, resolved
    portrayal, across every title, with each character's current
    assessment -- never inferring an outcome from the actor's billing
    or filmography alone."""
    cur.execute(
        "SELECT cp.character_id, c.tconst, c.name, t.primary_title, t.start_year "
        "FROM personal.character_portrayals cp "
        "JOIN personal.characters c ON c.character_id = cp.character_id "
        "JOIN core.titles t ON t.tconst = c.tconst "
        "WHERE cp.nconst = %s ORDER BY t.start_year NULLS LAST, c.character_id", (nconst,),
    )
    rows = cur.fetchall()
    if not rows:
        return []
    character_ids = [r[0] for r in rows]
    cur.execute(
        f"SELECT {', '.join(_ASSESSMENT_COLUMNS)} FROM personal.character_assessments "
        "WHERE character_id = ANY(%s) ORDER BY assessment_id", (character_ids,),
    )
    assessment_rows = [dict(zip(_ASSESSMENT_COLUMNS, row, strict=True)) for row in cur.fetchall()]
    current_by_character = {a["character_id"]: a for a in _reduce_to_current(assessment_rows)}

    out = []
    for character_id, tconst, name, primary_title, start_year in rows:
        out.append({
            "character_id": character_id, "tconst": tconst, "title": primary_title, "start_year": start_year,
            "character_name": name, "current_assessment": current_by_character.get(character_id),
        })
    return out


def _character_fingerprint(cur, tconst: str) -> list[list]:
    """Snapshot of exactly which (character_id, current assessment_id)
    pairs exist right now for this title -- the review's real claim is
    "I looked at the full cast AS IT STOOD," and this is what lets a
    later read detect that the cast or an assessment has since changed
    underneath an is_complete=True row, without ever mutating that row
    itself (the review's own history is preserved; staleness is
    computed at read time, not written back)."""
    characters = get_characters_for_title(cur, tconst)
    return sorted(
        [c["character_id"], c["current_assessment"]["assessment_id"] if c["current_assessment"] else None]
        for c in characters
    )


def set_protagonist_set_review(cur, tconst: str, is_complete: bool, note: str | None = None) -> None:
    import psycopg2.extras

    fingerprint = psycopg2.extras.Json(_character_fingerprint(cur, tconst))
    cur.execute(
        "INSERT INTO personal.title_protagonist_set_review (tconst, is_complete, note, reviewed_at, reviewed_fingerprint) "
        "VALUES (%s, %s, %s, now(), %s) ON CONFLICT (tconst) DO UPDATE SET "
        "is_complete = EXCLUDED.is_complete, note = EXCLUDED.note, reviewed_at = now(), "
        "reviewed_fingerprint = EXCLUDED.reviewed_fingerprint",
        (tconst, is_complete, note, fingerprint),
    )


def get_protagonist_set_review(cur, tconst: str) -> dict | None:
    """is_stale=True means a character was added, removed, or had its
    current assessment change since this review was recorded -- the
    stored is_complete value is returned as-is (never silently
    overwritten) but callers (see pilot.survival_evidence) must treat a
    stale review as NOT a valid 'reviewed as complete' claim."""
    cur.execute(
        "SELECT is_complete, note, reviewed_at, reviewed_fingerprint FROM personal.title_protagonist_set_review "
        "WHERE tconst = %s", (tconst,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    is_complete, note, reviewed_at, stored_fingerprint = row
    current_fingerprint = _character_fingerprint(cur, tconst)
    is_stale = (stored_fingerprint or []) != current_fingerprint
    return {"is_complete": is_complete, "note": note, "reviewed_at": reviewed_at, "is_stale": is_stale}

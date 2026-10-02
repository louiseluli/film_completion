"""Manual death/survival observations -- human-entered evidence, kept
entirely separate from imported Cinemorgue data (cinemorgue.*) and
from personal.watch_reactions (a reaction to the FILM, never a fact
about what happens in it). Append-only: edit = a new row superseding
the previous one, undo = a new row with action='undo'. Nothing is ever
modified or deleted in place -- see migration 039.

Identity is always IMDb-canonical: nconst must already exist in
core.persons (picked via search), or the actor is saved unresolved
(free-text name, nconst NULL) for later review -- this module never
creates a new core.persons row from a free-text entry."""
from __future__ import annotations

NARRATIVE_DETAILS = ("dream", "apparent_death", "reversal", "alternate_timeline")
OUTCOMES = ("dies", "survives", "unclear")


def get_unresolved_mentions_for_title(cur, tconst: str) -> list[dict]:
    """Cinemorgue's own unresolved cast mentions for this title's
    matched title page -- the original, un-identified text, shown so a
    human correction can reference exactly what it's resolving. This
    never writes anything; cinemorgue.unresolved_mentions itself is
    only ever changed by the automated reconciliation pipeline."""
    cur.execute(
        "SELECT um.id, um.mentioned_name, um.character_name FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE tm.tconst = %s AND tm.match_status = 'matched' ORDER BY um.mentioned_name", (tconst,),
    )
    return [{"mention_id": r[0], "mentioned_name": r[1], "character_name": r[2]} for r in cur.fetchall()]


def search_actors(cur, query: str, tconst: str | None = None, limit: int = 20) -> list[dict]:
    """IMDb-canonical actor search against core.persons. If tconst is
    given, cast members of that title are returned first (most useful
    case: picking the right person for a specific film's observation),
    then a broader name search fills the remainder."""
    results, seen = [], set()
    if tconst:
        cur.execute(
            "SELECT p.nconst, p.primary_name, p.birth_year, p.death_year, tp.category "
            "FROM core.title_principals tp JOIN core.persons p ON p.nconst = tp.nconst "
            "WHERE tp.tconst = %s AND tp.category IN ('actor', 'actress') "
            "AND p.primary_name ILIKE %s ORDER BY tp.ordering LIMIT %s",
            (tconst, f"%{query}%", limit),
        )
        for nconst, name, birth, death, category in cur.fetchall():
            if nconst not in seen:
                results.append({
                    "nconst": nconst, "primary_name": name, "birth_year": birth,
                    "death_year": death, "is_cast_member": True, "category": category,
                })
                seen.add(nconst)
    if len(results) < limit:
        cur.execute(
            "SELECT nconst, primary_name, birth_year, death_year FROM core.persons "
            "WHERE primary_name ILIKE %s ORDER BY primary_name LIMIT %s",
            (f"%{query}%", limit - len(results)),
        )
        for nconst, name, birth, death in cur.fetchall():
            if nconst not in seen:
                results.append({
                    "nconst": nconst, "primary_name": name, "birth_year": birth,
                    "death_year": death, "is_cast_member": False, "category": None,
                })
                seen.add(nconst)
    return results


def save_observation(
    cur, user_id: int, tconst: str, *, nconst: str | None = None,
    unresolved_actor_name: str | None = None, character_name: str | None = None,
    outcome: str | None = None, narrative_detail: str | None = None, note: str | None = None,
    scene_timestamp: str | None = None, source_link: str | None = None,
    resolves_unresolved_mention_id: int | None = None, supersedes_observation_id: int | None = None,
) -> int:
    """Inserts one observation row. Validates against the pinned
    vocabularies (raising ValueError, never a raw constraint-violation
    for the caller to interpret) and that an identity was actually
    given one way or the other."""
    if nconst is None and unresolved_actor_name is None:
        raise ValueError("Either nconst or unresolved_actor_name is required.")
    if nconst is not None:
        cur.execute("SELECT 1 FROM core.persons WHERE nconst = %s", (nconst,))
        if cur.fetchone() is None:
            raise ValueError(f"{nconst!r} is not a known IMDb identity -- pick one from search_actors().")
    if outcome is not None and outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES} or None, got {outcome!r}")
    if narrative_detail is not None and narrative_detail not in NARRATIVE_DETAILS:
        raise ValueError(f"narrative_detail must be one of {NARRATIVE_DETAILS} or None, got {narrative_detail!r}")

    action = "edit" if supersedes_observation_id is not None else "create"
    cur.execute(
        "INSERT INTO personal.manual_death_observations "
        "(user_id, tconst, nconst, unresolved_actor_name, character_name, outcome, narrative_detail, "
        "note, scene_timestamp, source_link, action, resolves_unresolved_mention_id, supersedes_observation_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING observation_id",
        (user_id, tconst, nconst, unresolved_actor_name, character_name, outcome, narrative_detail,
         note, scene_timestamp, source_link, action, resolves_unresolved_mention_id, supersedes_observation_id),
    )
    observation_id = cur.fetchone()[0]
    cur.connection.commit()
    return observation_id


def edit_observation(cur, observation_id: int, **new_fields) -> int:
    """Creates a NEW row superseding the previous one, carrying over
    any field not explicitly overridden -- the original row is never
    modified."""
    cur.execute(
        "SELECT user_id, tconst, nconst, unresolved_actor_name, character_name, outcome, narrative_detail, "
        "note, scene_timestamp, source_link, resolves_unresolved_mention_id "
        "FROM personal.manual_death_observations WHERE observation_id = %s", (observation_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"No observation with id {observation_id}")
    fields = dict(zip(
        ["user_id", "tconst", "nconst", "unresolved_actor_name", "character_name", "outcome",
         "narrative_detail", "note", "scene_timestamp", "source_link", "resolves_unresolved_mention_id"],
        row, strict=True,
    ))
    fields.update(new_fields)
    user_id, tconst = fields.pop("user_id"), fields.pop("tconst")
    return save_observation(cur, user_id, tconst, supersedes_observation_id=observation_id, **fields)


def undo_observation(cur, observation_id: int) -> int:
    """Records an explicit 'undo' -- the observation lineage reads as
    absent afterward, but every prior row (including this undo marker)
    stays in the table forever."""
    cur.execute(
        "SELECT user_id, tconst FROM personal.manual_death_observations WHERE observation_id = %s",
        (observation_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"No observation with id {observation_id}")
    user_id, tconst = row
    cur.execute(
        "INSERT INTO personal.manual_death_observations (user_id, tconst, action, supersedes_observation_id) "
        "VALUES (%s, %s, 'undo', %s) RETURNING observation_id",
        (user_id, tconst, observation_id),
    )
    new_id = cur.fetchone()[0]
    cur.connection.commit()
    return new_id


_OBSERVATION_COLUMNS = [
    "observation_id", "tconst", "nconst", "unresolved_actor_name", "character_name", "outcome",
    "narrative_detail", "note", "scene_timestamp", "source_link", "action",
    "resolves_unresolved_mention_id", "created_at", "user_id",
]


def _reduce_to_current(rows: list[tuple], all_supersedes: set[int]) -> list[dict]:
    by_id = {r[0]: dict(zip(_OBSERVATION_COLUMNS, r, strict=True)) for r in rows}
    current = [obs for oid, obs in by_id.items() if oid not in all_supersedes]
    return [obs for obs in current if obs["action"] != "undo"]


def get_current_observations(cur, tconst: str) -> list[dict]:
    """Every distinct observation LINEAGE for this title, each reduced
    to its current (latest, non-superseded) state. An 'undo' lineage is
    excluded entirely -- it reads as if the observation were never
    made, not as a visible row with a cleared outcome."""
    cur.execute(
        "SELECT observation_id, tconst, nconst, unresolved_actor_name, character_name, outcome, "
        "narrative_detail, note, scene_timestamp, source_link, action, resolves_unresolved_mention_id, "
        "created_at, user_id FROM personal.manual_death_observations WHERE tconst = %s ORDER BY created_at",
        (tconst,),
    )
    rows = cur.fetchall()
    cur.execute(
        "SELECT supersedes_observation_id FROM personal.manual_death_observations "
        "WHERE tconst = %s AND supersedes_observation_id IS NOT NULL", (tconst,),
    )
    superseded_ids = {r[0] for r in cur.fetchall()}
    return _reduce_to_current(rows, superseded_ids)


def get_current_observations_for_actor(cur, nconst: str) -> list[dict]:
    """Every current observation about this actor, across ALL films --
    the actor-page view. Same reduction rule as get_current_observations,
    just keyed by nconst instead of tconst."""
    cur.execute(
        "SELECT observation_id, tconst, nconst, unresolved_actor_name, character_name, outcome, "
        "narrative_detail, note, scene_timestamp, source_link, action, resolves_unresolved_mention_id, "
        "created_at, user_id FROM personal.manual_death_observations WHERE nconst = %s ORDER BY created_at",
        (nconst,),
    )
    rows = cur.fetchall()
    cur.execute(
        "SELECT supersedes_observation_id FROM personal.manual_death_observations "
        "WHERE nconst = %s AND supersedes_observation_id IS NOT NULL", (nconst,),
    )
    superseded_ids = {r[0] for r in cur.fetchall()}
    return _reduce_to_current(rows, superseded_ids)

"""Thin pilot-facing wrapper over the EXISTING personal.watch_reactions
store (pipeline.postgres.watch_reactions) -- never a new table, never
a new write path. Resolves session_id from tconst for the single
pilot user, and maps the pilot's four simple labels onto the store's
existing overall_feeling vocabulary.

Watching a film is never treated as liking it: a session with no
reaction row at all is always reported as "no reaction recorded", and
nothing in this module infers a feeling from watch history."""
from __future__ import annotations

from pipeline.postgres.watch_reactions import correct_reaction, get_current_reaction, record_reaction

PILOT_USER_ID = 1  # the single real user row (personal.users); see personal.users for provenance

LABEL_TO_FEELING = {
    "loved_it": "loved",
    "liked_it": "liked",
    "mixed": "mixed",
    "didnt_like_it": "disliked",
}
FEELING_TO_LABEL = {v: k for k, v in LABEL_TO_FEELING.items()}


def _session_id_for(cur, tconst: str) -> int | None:
    """None (not an exception) for a title with no watch session --
    since checkpoint A2, a rendered title is not guaranteed to be
    watched (unwatched candidates are real, legitimate titles the UI
    displays), and "no session" is simply the correct, expected state
    for one of those, not an error. save_reaction still treats it as a
    hard failure (see below) -- you cannot save a reaction to a film
    you have not watched -- only the READ path treats it as "no
    reaction, honestly, because there is nothing to react to yet"."""
    cur.execute(
        "SELECT session_id FROM personal.watch_sessions WHERE user_id = %s AND tconst = %s "
        "ORDER BY session_id LIMIT 1", (PILOT_USER_ID, tconst),
    )
    row = cur.fetchone()
    return row[0] if row else None


def get_reaction(cur, tconst: str) -> dict | None:
    session_id = _session_id_for(cur, tconst)
    if session_id is None:
        return None
    current = get_current_reaction(cur.connection, session_id)
    if current is None or current.get("overall_feeling") is None:
        return None
    return {
        "label": FEELING_TO_LABEL.get(current["overall_feeling"], current["overall_feeling"]),
        "note": current.get("free_text"),
        "reaction_id": current["reaction_id"],
    }


def save_reaction(cur, tconst: str, label: str | None, note: str | None) -> int:
    """label is one of LABEL_TO_FEELING's keys, or None to clear. A
    clear is recorded as a new, all-empty reaction superseding the
    previous one -- the store is append-only, nothing is ever deleted
    or edited in place."""
    if label is not None and label not in LABEL_TO_FEELING:
        raise ValueError(f"Unknown reaction label {label!r}; must be one of {sorted(LABEL_TO_FEELING)} or None")
    feeling = LABEL_TO_FEELING.get(label) if label else None
    session_id = _session_id_for(cur, tconst)
    if session_id is None:
        raise LookupError(f"No watch_sessions row for {tconst} -- not a watched title, cannot record a reaction.")
    current = get_current_reaction(cur.connection, session_id)
    if current is not None:
        return correct_reaction(
            cur.connection, current["reaction_id"],
            overall_feeling=feeling, free_text=note, source="pilot_ui",
        )
    return record_reaction(
        cur.connection, session_id, PILOT_USER_ID, tconst,
        overall_feeling=feeling, free_text=note, source="pilot_ui",
    )

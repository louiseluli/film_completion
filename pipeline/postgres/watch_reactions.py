"""Qualitative watch reactions (migration 015, simplified revision): a
minimal, session-specific reaction -- never a 1-10/star score, but
also deliberately NOT the original five-field, seven-dimension design
(too elaborate for everyday use, per direct feedback after building
it -- reverted before any real reaction was ever saved).

The whole reaction is: one overall_feeling, up to three tags from a
small fixed vocabulary (personal.reaction_tag_definitions -- stable
ids only, no ad hoc spellings), an optional free-text note, and an
optional more_like_this. That's the complete schema -- no dormant
columns for a hypothetical future; add them back via a real migration
if that future need actually arrives.

Corrections version through supersedes_reaction_id, exactly as before
-- a correction never overwrites history. A rewatch gets its own
reaction tied to its own session.

The natural-language parser is a narrow keyword/phrase matcher, not
NLU -- it drafts an interpretation for confirmation and never saves
anything by itself.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

OVERALL_FEELING_VALUES = ("loved", "liked", "mixed", "not_for_me", "disliked", "unsure")
MORE_LIKE_THIS_VALUES = ("yes", "some_aspects", "no")
MAX_TAGS = 3

# tag_id -> (dimension, [phrases that map to it, longest/most specific first])
TAG_PATTERNS: dict[str, tuple[str, list[str]]] = {
    "moving": ("experience", ["moving", "moved me"]),
    "fun": ("experience", ["fun", "a blast", "enjoyable romp"]),
    "tense": ("experience", ["tense", "suspenseful"]),
    "unsettling": ("experience", ["unsettling"]),
    "comforting": ("experience", ["comforting", "cozy"]),
    "thought_provoking": ("experience", ["thought-provoking", "thought provoking", "made me think"]),
    "acting": ("strength", ["acting", "performances"]),
    "characters": ("strength", ["characters"]),
    "direction": ("strength", ["direction"]),
    "writing": ("strength", ["writing", "script", "dialogue"]),
    "atmosphere": ("strength", ["atmosphere", "mood"]),
    "visuals": ("strength", ["visuals", "cinematography", "visually stunning"]),
    "music": ("strength", ["music", "score", "soundtrack"]),
    "originality": ("strength", ["originality", "original", "fresh"]),
    "predictable": ("reservation", ["predictable"]),
    "slow": ("reservation", ["slow", "dragged"]),
    "confusing": ("reservation", ["confusing", "hard to follow"]),
    "shallow": ("reservation", ["shallow"]),
    "too_long": ("reservation", ["too long"]),
    "weak_ending": ("reservation", ["weak ending"]),
}
VALID_TAG_IDS = frozenset(TAG_PATTERNS)


@dataclass
class ReactionDraft:
    overall_feeling: str | None = None
    tags: list[str] = field(default_factory=list)   # up to MAX_TAGS tag_ids, in order of appearance
    more_like_this: str | None = None
    free_text: str | None = None
    unmatched_hint: str | None = None


def _first_match(text: str, patterns: list[tuple[str, str]]) -> str | None:
    for pattern, value in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return value
    return None


def parse_reaction_draft(text: str) -> ReactionDraft:
    """Best-effort structured draft from free text: one overall
    feeling, up to three tags, and an optional more_like_this. Always
    confirm before saving -- see record_reaction / the CLI's --save gate."""
    t = text.lower()
    draft = ReactionDraft(free_text=text)

    draft.overall_feeling = _first_match(t, [
        (r"\bloved it\b|\bi loved\b", "loved"),
        (r"\bliked it\b|\bi liked\b", "liked"),
        (r"\bmixed feelings\b|\bmixed\b", "mixed"),
        (r"\bnot for me\b", "not_for_me"),
        (r"\bdisliked it\b|\bdidn'?t like\b|\bhated\b", "disliked"),
        (r"\bunsure\b|\bnot sure how i feel\b|\bdon'?t know how i feel\b", "unsure"),
    ])

    draft.more_like_this = _first_match(t, [
        (r"\bsome aspects\b|\bcertain aspects\b", "some_aspects"),
        (r"\bnot?\b.{0,15}\bmore like (this|it)\b|\bwouldn'?t want more like (this|it)\b", "no"),
        (r"\bmore like (this|it)\b|\bmore (films?|movies?) like (this|it)\b", "yes"),
    ])

    found: list[tuple[int, str]] = []
    for tag_id, (_dimension, phrases) in TAG_PATTERNS.items():
        for phrase in phrases:
            m = re.search(re.escape(phrase), t)
            if m:
                found.append((m.start(), tag_id))
                break
    found.sort(key=lambda x: x[0])
    seen = set()
    for _pos, tag_id in found:
        if tag_id not in seen:
            seen.add(tag_id)
            draft.tags.append(tag_id)
        if len(draft.tags) == MAX_TAGS:
            break

    if draft.overall_feeling is None and not draft.tags and draft.more_like_this is None:
        draft.unmatched_hint = "Could not confidently extract a structured reaction from this text."
    return draft


def record_reaction(
    conn, session_id: int, user_id: int, tconst: str, *,
    overall_feeling: str | None = None, tags: list[str] | None = None,
    more_like_this: str | None = None, free_text: str | None = None,
    source: str = "manual_conversation", supersedes_reaction_id: int | None = None,
) -> int:
    """Inserts one reaction (and its tags). Every field is optional --
    a bare overall_feeling with nothing else is a complete, valid
    reaction. Raises ValueError for more than MAX_TAGS tags or a tag_id
    outside the controlled vocabulary, rather than silently truncating
    or letting the FK constraint surface a confusing raw error."""
    tags = tags or []
    if len(tags) > MAX_TAGS:
        raise ValueError(f"At most {MAX_TAGS} tags per reaction (got {len(tags)}).")
    unknown = set(tags) - VALID_TAG_IDS
    if unknown:
        raise ValueError(f"Unknown tag id(s): {sorted(unknown)}. Use only ids from reaction_tag_definitions.")

    cur = conn.cursor()
    cur.execute(
        "INSERT INTO personal.watch_reactions (session_id, user_id, tconst, overall_feeling, more_like_this, "
        "free_text, source, supersedes_reaction_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING reaction_id",
        (session_id, user_id, tconst, overall_feeling, more_like_this, free_text, source, supersedes_reaction_id),
    )
    reaction_id = cur.fetchone()[0]
    for tag_id in tags:
        cur.execute(
            "INSERT INTO personal.watch_reaction_tags (reaction_id, tag_id) VALUES (%s, %s)",
            (reaction_id, tag_id),
        )
    conn.commit()
    return reaction_id


def correct_reaction(conn, previous_reaction_id: int, **new_fields) -> int:
    """Creates a NEW reaction version superseding the previous one --
    the previous row is never modified or deleted."""
    cur = conn.cursor()
    cur.execute(
        "SELECT session_id, user_id, tconst FROM personal.watch_reactions WHERE reaction_id = %s",
        (previous_reaction_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"No reaction with id {previous_reaction_id}")
    session_id, user_id, tconst = row
    new_fields.setdefault("source", "manual_conversation")
    return record_reaction(
        conn, session_id, user_id, tconst, supersedes_reaction_id=previous_reaction_id, **new_fields,
    )


def get_reaction_history(conn, user_id: int, tconst: str) -> list[dict]:
    """Every reaction ever recorded for this (user, title) across all
    sessions and all correction versions, oldest first."""
    cur = conn.cursor()
    cur.execute(
        "SELECT reaction_id, session_id, overall_feeling, more_like_this, free_text, "
        "supersedes_reaction_id, created_at FROM personal.watch_reactions "
        "WHERE user_id = %s AND tconst = %s ORDER BY created_at", (user_id, tconst),
    )
    columns = ["reaction_id", "session_id", "overall_feeling", "more_like_this", "free_text",
               "supersedes_reaction_id", "created_at"]
    reactions = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
    for r in reactions:
        cur.execute(
            "SELECT t.tag_id, t.dimension, t.label FROM personal.watch_reaction_tags rt "
            "JOIN personal.reaction_tag_definitions t ON t.tag_id = rt.tag_id "
            "WHERE rt.reaction_id = %s", (r["reaction_id"],),
        )
        r["tags"] = [{"tag_id": tid, "dimension": dim, "label": label} for tid, dim, label in cur.fetchall()]
    return reactions


def get_current_reaction(conn, session_id: int) -> dict | None:
    """The latest (non-superseded) reaction for a specific session, if any."""
    cur = conn.cursor()
    cur.execute(
        "SELECT reaction_id FROM personal.watch_reactions r WHERE session_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM personal.watch_reactions r2 WHERE r2.supersedes_reaction_id = r.reaction_id) "
        "ORDER BY created_at DESC LIMIT 1", (session_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    cur.execute(
        "SELECT overall_feeling, more_like_this, free_text, created_at FROM personal.watch_reactions "
        "WHERE reaction_id = %s", (row[0],),
    )
    columns = ["overall_feeling", "more_like_this", "free_text", "created_at"]
    result = dict(zip(columns, cur.fetchone(), strict=True))
    result["reaction_id"] = row[0]
    cur.execute(
        "SELECT t.tag_id, t.dimension, t.label FROM personal.watch_reaction_tags rt "
        "JOIN personal.reaction_tag_definitions t ON t.tag_id = rt.tag_id WHERE rt.reaction_id = %s", (row[0],),
    )
    result["tags"] = [{"tag_id": tid, "dimension": dim, "label": label} for tid, dim, label in cur.fetchall()]
    return result

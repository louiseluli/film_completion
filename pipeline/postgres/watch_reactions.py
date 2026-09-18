"""Qualitative watch reactions (migration 015): a multidimensional
reaction profile per watch SESSION, never collapsed into one numerical
score. "Loved it but would never rewatch" and "admired it more than I
enjoyed it" are both valid, storable, non-contradictory combinations --
each dimension is independent.

Corrections are versioned via supersedes_reaction_id, exactly like
watch_events' 'corrected' type -- a correction never overwrites or
deletes the prior reaction.

The natural-language parser below is a deliberately narrow, documented
keyword/phrase matcher -- NOT an ML model, NOT full NLU. It exists to
turn "I admired it more than I enjoyed it..." into a structured draft
that gets shown back for confirmation (per the executor order's
"Display the parsed interpretation for confirmation when ambiguous"),
not to silently commit a guess. Anything it can't confidently map is
left as None / omitted, never fabricated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

OVERALL_RESPONSE_VALUES = (
    "new_favorite", "loved_it", "enjoyed_it", "admired_more_than_enjoyed", "mixed_feelings",
    "interesting_not_for_me", "disliked_it", "need_time_to_process", "unfair_to_judge",
)
ENGAGEMENT_VALUES = (
    "completely_absorbed", "consistently_engaged", "engaged_in_parts",
    "struggled_to_stay_interested", "bored", "stopped_watching",
)
MORE_LIKE_THIS_VALUES = ("yes_very_similar", "yes_certain_aspects", "maybe_right_mood", "no", "actively_avoid_similar")
REWATCH_INTENT_VALUES = (
    "rewatch_soon", "rewatch_someday", "rewatch_with_someone", "worth_seeing_once",
    "would_not_rewatch", "never_again",
)
RECOMMENDATION_INTENT_VALUES = (
    "recommend_enthusiastically", "recommend_to_right_person", "recommend_with_caveats",
    "would_not_recommend", "not_sure_yet",
)

TAG_VOCABULARY = {
    "emotion": ["moved", "comforted", "amused", "thrilled", "tense", "unsettled", "disturbed",
                "fascinated", "surprised", "nostalgic", "angry"],
    "strength": ["performances", "characters", "dialogue", "direction", "cinematography",
                 "editing", "music", "atmosphere", "concept", "themes", "ending"],
    "reservation": ["too slow", "uneven", "too long", "predictable", "confusing", "shallow",
                    "emotionally distant", "weak ending", "too intense", "problematic"],
    "personal_relationship": ["comfort movie", "formative", "guilty pleasure",
                               "culturally meaningful", "personally relatable", "great with friends"],
    "context": ["wrong mood", "distracted", "tired", "watched socially", "cinema experience",
                "background viewing"],
    "desired_more_of": ["director", "actor", "characters", "genre", "atmosphere", "visual style",
                         "historical period", "country", "language", "themes", "pacing", "humor",
                         "intensity", "ending"],
}


@dataclass
class ParsedReaction:
    overall_response: str | None = None
    engagement: str | None = None
    more_like_this: str | None = None
    rewatch_intent: str | None = None
    recommendation_intent: str | None = None
    tags: list[tuple[str, str, str]] = field(default_factory=list)  # (dimension, tag, stance)
    unmatched_hint: str | None = None  # set when input had content we couldn't confidently map


def _first_match(text: str, patterns: list[tuple[str, str]]) -> str | None:
    """patterns: [(regex, value), ...] in priority order -- first match wins."""
    for pattern, value in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return value
    return None


def parse_natural_language_reaction(text: str) -> ParsedReaction:
    """Best-effort structured draft from free text. Always review/confirm
    before saving -- this is a starting point, not a final answer."""
    t = text.lower()
    result = ParsedReaction()

    result.overall_response = _first_match(t, [
        (r"\bnew favorite\b", "new_favorite"),
        (r"\badmired it more than i (enjoyed|liked)\b", "admired_more_than_enjoyed"),
        (r"\bloved it\b|\bi loved\b", "loved_it"),
        (r"\benjoyed it\b|\bi enjoyed\b", "enjoyed_it"),
        (r"\bmixed feelings\b", "mixed_feelings"),
        (r"\bnot for me\b", "interesting_not_for_me"),
        (r"\bdisliked it\b|\bdidn'?t like\b", "disliked_it"),
        (r"\bneed (time|to process)\b", "need_time_to_process"),
        (r"\bunfair to judge\b|\bwrong mood\b.*\bjudge\b", "unfair_to_judge"),
    ])

    result.engagement = _first_match(t, [
        (r"\bcompletely absorbed\b|\bcouldn'?t look away\b", "completely_absorbed"),
        (r"\bconsistently engaged\b", "consistently_engaged"),
        (r"\bengaged in parts\b", "engaged_in_parts"),
        (r"\bstruggled to stay interested\b|\bhard to stay interested\b", "struggled_to_stay_interested"),
        (r"\bbored\b", "bored"),
        (r"\bstopped watching\b", "stopped_watching"),
    ])

    result.more_like_this = _first_match(t, [
        (r"\bvery similar\b", "yes_very_similar"),
        (r"\bcertain aspects\b|\bsome aspects\b", "yes_certain_aspects"),
        (r"\bactively avoid\b", "actively_avoid_similar"),
        (r"\bright mood\b|\bmaybe\b", "maybe_right_mood"),
    ])

    result.rewatch_intent = _first_match(t, [
        (r"\bnever want to (see|experience|watch) (it |this )?again\b|\bnever again\b", "never_again"),
        (r"\brewatch (it )?soon\b", "rewatch_soon"),
        (r"\brewatch (it )?someday\b|\brewatch again someday\b", "rewatch_someday"),
        (r"\brewatch (it )?with\b", "rewatch_with_someone"),
        (r"\bworth seeing once\b", "worth_seeing_once"),
        (r"\bwouldn'?t rewatch\b|\bwould not rewatch\b|\bwon'?t rewatch\b", "would_not_rewatch"),
    ])

    result.recommendation_intent = _first_match(t, [
        (r"\brecommend (it )?enthusiastically\b|\bhighly recommend\b", "recommend_enthusiastically"),
        (r"\brecommend (it )?to the right person\b", "recommend_to_right_person"),
        (r"\brecommend (it )?with caveats\b", "recommend_with_caveats"),
        (r"\bwouldn'?t recommend\b|\bwould not recommend\b", "would_not_recommend"),
        (r"\bnot sure\b", "not_sure_yet"),
    ])

    tags: list[tuple[str, str, str]] = []
    positive_context = bool(re.search(r"\bexcellent\b|\bgreat\b|\bloved\b|\bstrong\b|\bimpressive\b|\bgood\b", t))
    for phrase in TAG_VOCABULARY["reservation"]:
        if phrase in t:
            tags.append(("reservation", phrase.replace(" ", "_"), "negative"))
    remainder = t
    for phrase in TAG_VOCABULARY["reservation"]:
        remainder = remainder.replace(phrase, "")
    for word in TAG_VOCABULARY["strength"]:
        if word in remainder:
            tags.append(("strength", word, "positive" if positive_context else "descriptive"))
    for word in TAG_VOCABULARY["emotion"]:
        if word in t:
            tags.append(("emotion", word, "descriptive"))
    for word in TAG_VOCABULARY["context"]:
        if word in t:
            tags.append(("context", word, "descriptive"))
    for word in TAG_VOCABULARY["personal_relationship"]:
        if word in t:
            tags.append(("personal_relationship", word, "positive"))

    desired_more_match = re.search(
        r"(?:watch |see )?(?:another|more)\b[^.]*?\bby the (director|actor)\b", t,
    )
    if desired_more_match:
        tags.append(("desired_more_of", desired_more_match.group(1), "want_more"))
    else:
        for word in ("director", "actor"):
            if re.search(rf"\bmore {word}s?\b|\bsame {word}\b|\banother .* by the {word}\b", t):
                tags.append(("desired_more_of", word, "want_more"))

    result.tags = tags
    if result.overall_response is None and not tags:
        result.unmatched_hint = "Could not confidently extract a structured reaction from this text."
    return result


def record_reaction(
    conn, session_id: int, user_id: int, tconst: str, *,
    overall_response: str | None = None, engagement: str | None = None,
    more_like_this: str | None = None, rewatch_intent: str | None = None,
    recommendation_intent: str | None = None, free_text: str | None = None,
    tags: list[tuple[str, str, str]] | None = None,
    source: str = "manual_conversation", supersedes_reaction_id: int | None = None,
) -> int:
    """Inserts one reaction (and its tags). Every categorical field is
    optional -- a partial reaction is valid and complete on its own
    terms, not something to fill in with guesses."""
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO personal.watch_reactions (session_id, user_id, tconst, overall_response, engagement, "
        "more_like_this, rewatch_intent, recommendation_intent, free_text, source, supersedes_reaction_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING reaction_id",
        (session_id, user_id, tconst, overall_response, engagement, more_like_this, rewatch_intent,
         recommendation_intent, free_text, source, supersedes_reaction_id),
    )
    reaction_id = cur.fetchone()[0]

    controlled = {word for words in TAG_VOCABULARY.values() for word in words}
    for dimension, tag, stance in (tags or []):
        is_custom = tag.replace("_", " ") not in controlled and tag not in controlled
        cur.execute(
            "INSERT INTO personal.watch_reaction_tags (reaction_id, dimension, tag, stance, is_custom) "
            "VALUES (%s, %s, %s, %s, %s)", (reaction_id, dimension, tag, stance, is_custom),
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
        "SELECT reaction_id, session_id, overall_response, engagement, more_like_this, rewatch_intent, "
        "recommendation_intent, free_text, supersedes_reaction_id, created_at FROM personal.watch_reactions "
        "WHERE user_id = %s AND tconst = %s ORDER BY created_at", (user_id, tconst),
    )
    columns = ["reaction_id", "session_id", "overall_response", "engagement", "more_like_this",
               "rewatch_intent", "recommendation_intent", "free_text", "supersedes_reaction_id", "created_at"]
    reactions = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
    for r in reactions:
        cur.execute(
            "SELECT dimension, tag, stance, is_custom FROM personal.watch_reaction_tags WHERE reaction_id = %s",
            (r["reaction_id"],),
        )
        r["tags"] = [{"dimension": d, "tag": t, "stance": s, "is_custom": c} for d, t, s, c in cur.fetchall()]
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
        "SELECT overall_response, engagement, more_like_this, rewatch_intent, recommendation_intent, "
        "free_text, created_at FROM personal.watch_reactions WHERE reaction_id = %s", (row[0],),
    )
    columns = ["overall_response", "engagement", "more_like_this", "rewatch_intent",
               "recommendation_intent", "free_text", "created_at"]
    result = dict(zip(columns, cur.fetchone(), strict=True))
    result["reaction_id"] = row[0]
    return result

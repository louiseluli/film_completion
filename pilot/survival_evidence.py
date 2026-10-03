"""Checkpoint C2: "do the protagonists survive the ending" evaluation,
built entirely on top of checkpoint C1's character_evidence layer.
Deliberately a STRICT default: every one of the controller's required
conditions must hold, or the title is reported as unresolved rather
than a confirmed match. Reversals are handled explicitly: an earlier
death_event and a later confirmed-alive ending assessment can both be
true at once -- a character_assessments row describes the CANONICAL
ending state, which this module reads as-is, never re-deriving it from
cinemorgue.death_events (that table has no concept of "but they're
alive by the end" at all, and is never consulted here for that
reason -- it would either silently contradict or be silently ignored,
both worse than just not looking at it for this specific question)."""
from __future__ import annotations

from pilot.character_evidence import get_characters_for_title, get_protagonist_set_review

STRICT = "strict"
VALID_MODES = (STRICT,)


def evaluate_protagonist_survival(cur, tconst: str) -> dict:
    """Returns a dict with `verdict` in {"confirmed_survive", "unresolved"}
    and the concrete `reasons`/`protagonists` detail behind it. Never
    "confirmed_dies" or any other verdict -- this module answers exactly
    one strict question (do all protagonists demonstrably survive to
    the canonical ending), and anything short of that is unresolved,
    never a negative confirmation (the data doesn't support "no" any
    more confidently than it supports "yes" when evidence is thin)."""
    reasons: list[str] = []

    review = get_protagonist_set_review(cur, tconst)
    if review is None or not review["is_complete"]:
        reasons.append("Protagonist set has not been reviewed as complete.")
        return {"verdict": "unresolved", "reasons": reasons, "protagonists": []}

    characters = get_characters_for_title(cur, tconst)
    protagonists = [
        c for c in characters
        if c["current_assessment"] and c["current_assessment"]["narrative_role"] == "protagonist"
    ]
    if not protagonists:
        reasons.append("No protagonist has been identified for this title.")
        return {"verdict": "unresolved", "reasons": reasons, "protagonists": []}

    protagonist_detail = []
    all_alive = True
    any_disputed = False
    for c in protagonists:
        a = c["current_assessment"]
        detail = {
            "character_id": c["character_id"], "name": c["name"],
            "ending_state": a["ending_state"], "review_status": a["review_status"],
            "evidence": a["evidence"], "source": a["source"],
        }
        protagonist_detail.append(detail)
        if a["review_status"] == "disputed":
            any_disputed = True
        if a["ending_state"] != "alive":
            all_alive = False

    if any_disputed:
        reasons.append("At least one protagonist's ending state is disputed between sources.")
        return {"verdict": "unresolved", "reasons": reasons, "protagonists": protagonist_detail}
    if not all_alive:
        not_alive = [d["name"] for d in protagonist_detail if d["ending_state"] != "alive"]
        reasons.append(f"Not every protagonist has confirmed alive-at-ending evidence: {', '.join(not_alive)}.")
        return {"verdict": "unresolved", "reasons": reasons, "protagonists": protagonist_detail}

    reasons.append(
        f"All {len(protagonist_detail)} reviewed protagonist(s) have explicit, undisputed alive-at-ending evidence."
    )
    return {"verdict": "confirmed_survive", "reasons": reasons, "protagonists": protagonist_detail}


def filter_protagonists_survive(cur, tconsts: list[str]) -> dict:
    """Splits tconsts into confirmed-survive vs. unresolved -- never a
    single pass/fail list, so a caller can show "these are confirmed"
    separately from "these are still open questions" rather than
    collapsing an absence of evidence into a negative result."""
    confirmed, unresolved = [], []
    detail_by_tconst = {}
    for t in tconsts:
        result = evaluate_protagonist_survival(cur, t)
        detail_by_tconst[t] = result
        (confirmed if result["verdict"] == "confirmed_survive" else unresolved).append(t)
    return {"confirmed": confirmed, "unresolved": unresolved, "detail_by_tconst": detail_by_tconst}

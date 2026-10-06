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
both worse than just not looking at it for this specific question).

Confirmed real bug, fixed here: the original version only disqualified
a protagonist's assessment for review_status=='disputed', so an
'unreviewed' assessment (the default, requiring no evidence at all --
e.g. a bare dropdown selection with evidence=None) passed straight
through as valid "alive" evidence once the protagonist-set-complete
checkbox was set. Only review_status=='reviewed' counts now, and
character_evidence.save_assessment independently refuses to even
PERSIST a 'reviewed' row without evidence -- the two checks reinforce
each other rather than either alone being load-bearing."""
from __future__ import annotations

from pilot.character_evidence import get_characters_for_title, get_protagonist_set_review

STRICT = "strict"
VALID_MODES = (STRICT,)

CONFIRMED_SURVIVE = "confirmed_survive"
CONFIRMED_NOT_SURVIVE = "confirmed_not_survive"
UNRESOLVED = "unresolved"


def _is_valid_reviewed(assessment: dict) -> bool:
    """A protagonist's assessment counts as real, confirmable evidence
    only if it was explicitly reviewed (not merely drafted/defaulted)
    AND carries a real evidence basis. review_status=='reviewed' alone
    is not trusted here either -- character_evidence.save_assessment
    already refuses to persist 'reviewed' without evidence, but this
    function re-checks evidence directly rather than relying solely on
    that write-time guard, so the read side never silently trusts a
    row that could have been written by a different, less careful path."""
    return assessment["review_status"] == "reviewed" and bool(assessment.get("evidence") and assessment["evidence"].strip())


def evaluate_protagonist_survival(cur, tconst: str) -> dict:
    """Returns a dict with `verdict` in {CONFIRMED_SURVIVE,
    CONFIRMED_NOT_SURVIVE, UNRESOLVED}. CONFIRMED_NOT_SURVIVE is a
    real, documented verdict in its own right -- a reviewed, evidenced,
    undisputed DEAD protagonist is not "unresolved," it is a confirmed
    non-match for the survival predicate, and must be reported as such
    rather than lumped in with titles that genuinely have no evidence
    yet.

    Confirmed real bug, fixed here: an earlier version required the
    protagonist SET to be reviewed as complete before looking at any
    individual protagonist at all -- which meant a single confirmed-
    dead, undisputed, fully-evidenced protagonist was reported as
    merely "unresolved" whenever the rest of the cast hadn't been
    reviewed yet. That's backwards: completeness is a requirement for
    confirming the POSITIVE claim ("all protagonists survive" -- you
    cannot claim "all" without having looked at all of them), but a
    single counterexample is sufficient to confirm the NEGATIVE claim
    regardless of whether every other protagonist has been reviewed --
    "not all of them survive" is already proven true the moment one
    reviewed, evidenced, undisputed protagonist is confirmed dead. The
    dead-protagonist check now runs BEFORE the completeness check for
    exactly this reason."""
    characters = get_characters_for_title(cur, tconst)
    protagonists = [
        c for c in characters
        if c["current_assessment"] and c["current_assessment"]["narrative_role"] == "protagonist"
    ]
    if not protagonists:
        return {"verdict": UNRESOLVED, "reasons": ["No protagonist has been identified for this title."], "protagonists": []}

    protagonist_detail = []
    for c in protagonists:
        a = c["current_assessment"]
        protagonist_detail.append({
            "character_id": c["character_id"], "name": c["name"],
            "ending_state": a["ending_state"], "review_status": a["review_status"],
            "evidence": a["evidence"], "source": a["source"], "is_valid_reviewed": _is_valid_reviewed(a),
        })

    # Negative claim first, independent of set completeness: any ONE
    # valid (reviewed + evidenced + undisputed) dead protagonist
    # already falsifies "all protagonists survive," full stop.
    confirmed_dead = [d for d in protagonist_detail if d["is_valid_reviewed"] and d["ending_state"] == "dead"]
    if confirmed_dead:
        reasons = [
            f"At least one reviewed, evidenced, undisputed protagonist is confirmed dead at the canonical "
            f"ending ({len(confirmed_dead)} of {len(protagonist_detail)} identified protagonists) -- this "
            f"alone rules out \"all protagonists survive,\" regardless of whether the full protagonist set "
            f"has been reviewed as complete."
        ]
        return {"verdict": CONFIRMED_NOT_SURVIVE, "reasons": reasons, "protagonists": protagonist_detail}

    # Everything from here on is about confirming the POSITIVE claim,
    # which DOES require a complete, non-stale, reviewed set -- you
    # cannot say "all" survive without having looked at all of them.
    review = get_protagonist_set_review(cur, tconst)
    if review is None or not review["is_complete"]:
        return {"verdict": UNRESOLVED, "reasons": ["Protagonist set has not been reviewed as complete."], "protagonists": protagonist_detail}
    if review["is_stale"]:
        reasons = [
            "Protagonist set review is stale -- a character or assessment has changed since it was "
            "last reviewed as complete; it must be reviewed again."
        ]
        return {"verdict": UNRESOLVED, "reasons": reasons, "protagonists": protagonist_detail}

    not_valid = [d for d in protagonist_detail if not d["is_valid_reviewed"]]
    if not_valid:
        reasons = ["At least one protagonist's ending state lacks reviewed, evidenced, undisputed assessment."]
        return {"verdict": UNRESOLVED, "reasons": reasons, "protagonists": protagonist_detail}

    # Every protagonist has a valid assessment and none is dead. Two
    # outcomes remain: all "alive" -> confirmed survive; any
    # "unclear"/"not_reviewed" -> still genuinely unresolved, since
    # "unclear" is not a confident answer either way.
    states = {d["ending_state"] for d in protagonist_detail}
    if states == {"alive"}:
        reasons = [
            f"All {len(protagonist_detail)} reviewed protagonist(s) have explicit, undisputed alive-at-ending evidence."
        ]
        return {"verdict": CONFIRMED_SURVIVE, "reasons": reasons, "protagonists": protagonist_detail}

    reasons = ["At least one protagonist's ending state is reviewed but not confidently alive or dead (unclear)."]
    return {"verdict": UNRESOLVED, "reasons": reasons, "protagonists": protagonist_detail}


def filter_protagonists_survive(cur, tconsts: list[str]) -> dict:
    """Splits tconsts into THREE buckets -- confirmed, documented
    non-matches, and unresolved -- never collapsing a confirmed-dead
    protagonist into the same bucket as a title nobody has looked at
    yet."""
    confirmed, not_survive, unresolved = [], [], []
    detail_by_tconst = {}
    for t in tconsts:
        result = evaluate_protagonist_survival(cur, t)
        detail_by_tconst[t] = result
        if result["verdict"] == CONFIRMED_SURVIVE:
            confirmed.append(t)
        elif result["verdict"] == CONFIRMED_NOT_SURVIVE:
            not_survive.append(t)
        else:
            unresolved.append(t)
    return {
        "confirmed": confirmed, "documented_non_matches": not_survive, "unresolved": unresolved,
        "detail_by_tconst": detail_by_tconst,
    }

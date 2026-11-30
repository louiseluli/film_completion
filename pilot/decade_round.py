"""The `live-minus-decade@1` blind round: live ranking vs the same ranking with ONLY the decade component left out.

THIS PART OF THE MODULE (selection rule, reading rule, pinning) IS COMMITTED BEFORE ANY SCORING CODE EXISTS. Choosing
anchors never looks at a ranking, a score or a candidate; the reading rule is fixed here, before any mark exists.

Nothing here changes live scoring or the feature build. The round is created only by an explicit `build_round()`
call (CLI: `python -m pilot.decade_round build --apply`); the page and API can show a round that exists but never create one.
"""
from __future__ import annotations

import hashlib
import json

from pilot.media import FILM_TYPES
from pilot.recommendation_service import latest_build_id
from pilot.similarity import SIMILARITY_COMPONENTS
from pilot.watched_membership import get_watched_tconsts

ROUND_SET = "decade-2026-11"
SURFACE_LIVE, SURFACE_VARIANT = "live", "no_decade"
ANCHOR_COUNT = 3
MIN_SCORED_COMPONENTS = 10        # of the 11 scored components; the anchor must also have a decade (era_vector) vector

# Written down BEFORE scoring. Uses coverage only -- never a ranking, score, candidate or mark.
SELECTION_RULE = {
    "id": "decade-anchor-rule@1",
    "population": "watched films (IMDb title_type movie / tvMovie / video / short, in the watched set)",
    "exclude": "every anchor of any existing review set (Review 1, Review 2 and any other)",
    "require": f"a stored decade vector (era_vector) and at least {MIN_SCORED_COMPONENTS} of the {len(SIMILARITY_COMPONENTS)} "
               "scored components stored, in the latest complete feature build",
    "order": f"sha256('{ROUND_SET}:' + tconst) ascending (a fixed hash order, independent of any ranking)",
    "take": ANCHOR_COUNT,
    "anchors_are_kept": "an anchor is never replaced because its two top-five lists overlap a lot",
}

# Written down BEFORE any mark exists. Compares EXCLUSIVE picks only (shared picks cannot separate the two rankings).
READING_RULE = {
    "id": "decade-reading-rule@1",
    "per_anchor": "variant wins an anchor only with MORE Good and FEWER Poor than live among exclusive picks; live wins by the "
                  "same test the other way; otherwise no winner. An anchor whose lists are identical has no difference to judge.",
    "round": "the variant 'shows promise' only if it wins at least 2 of the 3 anchors (live promise is reported the same way).",
    "separate_counts": "Good, Maybe, Poor and Not sure are always reported separately; Maybe and Not sure are never merged or dropped.",
    "fragility": "a win is FRAGILE if counting the loser's Not sure marks as Good and the winner's Not sure marks as Poor "
                 "would remove it; a round verdict that depends on a fragile win is reported as fragile.",
    "consequence": "even a promising result earns another test, never a scoring change; live scoring stays as is.",
    "no_pooling": "no composite score, no pooled percentage across anchors, no significance claim.",
}


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def rules_fingerprint() -> str:
    return _sha({"selection": SELECTION_RULE, "reading": READING_RULE})


def select_anchors(cur, *, exclude: set[str] | None = None) -> list[dict]:
    """Deterministic anchor choice by the written coverage rule. Reads watched status and stored-component coverage only."""
    build_id = latest_build_id(cur)
    if exclude is None:
        cur.execute("SELECT DISTINCT anchor_tconst FROM personal.ranking_review_items")
        exclude = {r[0] for r in cur.fetchall()}
    watched = get_watched_tconsts(cur)
    cur.execute("SELECT tconst, primary_title FROM core.titles WHERE tconst = ANY(%s) AND title_type = ANY(%s)",
                (sorted(watched), list(FILM_TYPES)))
    films = {t: title for t, title in cur.fetchall() if t not in exclude}
    cur.execute("SELECT tconst, component FROM features.coverage_masks WHERE build_id=%s AND available AND tconst = ANY(%s)",
                (build_id, sorted(films)))
    have: dict[str, set] = {}
    for t, c in cur.fetchall():
        have.setdefault(t, set()).add(c)
    scored = set(SIMILARITY_COMPONENTS)
    ok = [t for t in films if "era_vector" in have.get(t, set()) and len(have.get(t, set()) & scored) >= MIN_SCORED_COMPONENTS]
    ok.sort(key=lambda t: hashlib.sha256(f"{ROUND_SET}:{t}".encode()).hexdigest())
    return [{"tconst": t, "title": films[t], "scored_components": len(have[t] & scored), "build_id": build_id}
            for t in ok[:ANCHOR_COUNT]]


def eligible_fingerprint(eligible: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(eligible)).encode()).hexdigest()

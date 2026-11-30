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


# ---- everything below needs scoring: it was added AFTER the rules above were committed ------------------------
import random  # noqa: E402

from pilot import decade_comparison as dc  # noqa: E402
from pilot.blind_review import BlindReviewError, LABELS, _drivers, _latest_labels, verify_anchors  # noqa: E402
from pilot.ranking_diagnostic import Scored  # noqa: E402
from pilot.recommendation_service import candidate_pool, get_recommendations  # noqa: E402
from pilot.watched_membership import UNWATCHED  # noqa: E402

TOP_N = dc.TOP_N
OMIT = dc.OMIT
GROUPS = ("shared", "live_only", "variant_only")


class RoundVerificationError(BlindReviewError):
    """Raised BEFORE anything is frozen when the comparison cannot be trusted (e.g. the baseline differs from the live endpoint)."""


def pin_inputs(cur) -> dict:
    pool = candidate_pool(cur, "films", UNWATCHED, False)
    return {"build_id": latest_build_id(cur), "eligible_count": len(pool["eligible"]),
            "eligible_fingerprint": eligible_fingerprint(pool["eligible"]), "excluded": pool["breakdown"]["excluded_count"]}


def _group(tconst: str, live_ids: set, variant_ids: set) -> str:
    return "shared" if tconst in live_ids and tconst in variant_ids else ("live_only" if tconst in live_ids else "variant_only")


def verify_round_anchor(cur, anchor: str) -> dict:
    """Checks one NEW anchor before anything is frozen. Raises RoundVerificationError if the baseline does not reproduce the
    live endpoint's top five. Returns the report plus the picks (candidate ids stay inside; the report that is stored or
    printed carries counts and ranks only)."""
    sc = Scored(cur, anchor, guard=False)                                   # new anchors are not revealed: the guard is for old ones
    live_rows, var_rows = sc.ranking(()), sc.ranking(OMIT)
    live5, var5 = live_rows[:TOP_N], var_rows[:TOP_N]
    endpoint = get_recommendations(cur, anchor, UNWATCHED, top_n=10, include_unreleased=False, media="films")["results"]
    endpoint_ids = [r["tconst"] for r in endpoint]
    base_ids = [r["tconst"] for r in live_rows[:len(endpoint_ids)]]
    tie = lambda rows: len(rows) > TOP_N and round(rows[TOP_N - 1]["score"], 12) == round(rows[TOP_N]["score"], 12)
    by_live = {r["tconst"]: r for r in live_rows}
    by_var = {r["tconst"]: r for r in var_rows}
    has_era = [t for t, r in by_live.items() if (r["component_scores"].get("era_vector") is not None) and t in by_var]
    no_era = [t for t in by_live if t not in set(has_era) and t in by_var]
    live_ids, var_ids = {r["tconst"] for r in live5}, {r["tconst"] for r in var5}
    pin = pin_inputs(cur)
    report = {
        "anchor": anchor, "build_id": sc.build_id, "eligible_count": len(sc.eligible),
        "eligible_fingerprint": eligible_fingerprint(sc.eligible),
        "pins_match_current_inputs": pin["build_id"] == sc.build_id and pin["eligible_fingerprint"] == eligible_fingerprint(sc.eligible),
        "same_candidate_set_in_both_runs": set(by_live) == set(by_var),
        "baseline_top5_matches_live_endpoint": [r["tconst"] for r in live5] == endpoint_ids[:TOP_N],
        "baseline_first_10_matches_live_endpoint": base_ids == endpoint_ids,
        "only_era_vector_omitted": list(OMIT) == ["era_vector"]
            and all(by_var[t]["n_used"] == by_live[t]["n_used"] - 1 for t in has_era)
            and all(abs(by_var[t]["score"] - by_live[t]["score"]) < 1e-12 for t in no_era),
        "candidates_with_decade_score": len(has_era), "candidates_without_decade_score": len(no_era),
        "exact_tie_at_cutoff": {"live": tie(live_rows), "without_decade": tie(var_rows)},
        "list_sizes": {"live": len(live5), "without_decade": len(var5)},
        "shared": len(live_ids & var_ids), "live_only": len(live_ids - var_ids), "variant_only": len(var_ids - live_ids),
        "lists_identical": live_ids == var_ids,
    }
    problems = []
    if not report["baseline_top5_matches_live_endpoint"]:
        problems.append("the baseline top five differs from the live endpoint"
                        + (" and an exact score tie sits at the cutoff" if report["exact_tie_at_cutoff"]["live"] else ""))
    if not report["only_era_vector_omitted"]:
        problems.append("something other than the decade component differs between the two runs")
    if not report["same_candidate_set_in_both_runs"]:
        problems.append("the two runs do not score the same candidates")
    if not report["pins_match_current_inputs"]:
        problems.append("the pinned build / eligible set differ from what was scored")
    report["warnings"] = [f"an exact score tie at the top-{TOP_N} cutoff in the {k} ranking (broken by film id, the same rule for both runs)"
                          for k, v in report["exact_tie_at_cutoff"].items() if v and report["baseline_top5_matches_live_endpoint"]]
    report["problems"] = problems
    if problems:
        raise RoundVerificationError(f"Verification failed for {anchor}: " + "; ".join(problems), )
    picks = {}
    for t in sorted(live_ids | var_ids):
        picks[t] = {"live": by_live[t], "variant": by_var[t], "group": _group(t, live_ids, var_ids)}
    return {"report": report, "picks": picks, "live_ids": live_ids, "var_ids": var_ids}


def plan_round(cur, review_set: str = ROUND_SET, anchors: list[str] | None = None, *, check_watched: bool = True) -> dict:
    """Everything the round would freeze, computed read-only. Raises before returning if any check fails."""
    cur.execute("SELECT DISTINCT anchor_tconst FROM personal.ranking_review_items WHERE review_set <> %s", (review_set,))
    other_anchors = {r[0] for r in cur.fetchall()}
    if anchors is None:
        chosen = [a["tconst"] for a in select_anchors(cur, exclude=other_anchors)]
        if len(chosen) < ANCHOR_COUNT:
            raise RoundVerificationError(f"Only {len(chosen)} anchors satisfy the coverage rule; {ANCHOR_COUNT} are needed.")
    else:
        chosen = list(anchors)
    if set(chosen) & other_anchors:
        raise RoundVerificationError("An anchor of an existing review set cannot be reused; Reviews 1 and 2 are preserved.")
    info = verify_anchors(cur, tuple(chosen))
    if check_watched and not all(i["watched"] for i in info):
        raise RoundVerificationError("Every anchor must be a watched film.")
    pins = pin_inputs(cur)
    plans = []
    for anchor in chosen:
        v = verify_round_anchor(cur, anchor)
        if v["report"]["build_id"] != pins["build_id"] or v["report"]["eligible_fingerprint"] != pins["eligible_fingerprint"]:
            raise RoundVerificationError("The inputs changed while the round was being verified; try again.")
        order = sorted(v["picks"])
        random.Random(f"{review_set}:{anchor}:{dc.VARIANT_ID}:order-v2").shuffle(order)
        items = []
        for position, t in enumerate(order, 1):
            p = v["picks"][t]
            cs = p["live"]["component_scores"]
            items.append({
                "candidate": t, "display_order": position,
                "surfaced_by": [n for n, ids in ((SURFACE_LIVE, v["live_ids"]), (SURFACE_VARIANT, v["var_ids"])) if t in ids],
                "snapshot": {
                    "variant": dc.VARIANT_ID, "group": p["group"],
                    "live_rank": p["live"]["rank"], "live_score": round(p["live"]["score"], 4), "live_components_used": p["live"]["n_used"],
                    "variant_rank": p["variant"]["rank"], "variant_score": round(p["variant"]["score"], 4),
                    "variant_components_used": p["variant"]["n_used"],
                    "decade_similarity": None if cs.get("era_vector") is None else round(cs["era_vector"], 4),
                    "live_reasons": _drivers(cur, anchor, t, cs),
                    "variant_reasons": _drivers(cur, anchor, t, {**cs, "era_vector": None}),
                },
            })
        plans.append({"anchor": anchor, "report": v["report"], "items": items})
    return {"review_set": review_set, "pins": pins, "anchors": chosen, "plans": plans,
            "selection_rule": SELECTION_RULE, "reading_rule": READING_RULE, "variant_fingerprint": dc.spec_fingerprint(),
            "rules_fingerprint": rules_fingerprint()}


def build_round(cur, review_set: str = ROUND_SET, anchors: list[str] | None = None, *, check_watched: bool = True) -> bool:
    """Freezes the round once (idempotent; an existing round is never changed). Verification happens first, so a failed
    check leaves nothing behind. Writes only the round's own rows."""
    cur.execute("SELECT 1 FROM personal.ranking_review_rounds WHERE review_set=%s UNION ALL "
                "SELECT 1 FROM personal.ranking_review_items WHERE review_set=%s LIMIT 1", (review_set, review_set))
    if cur.fetchone():
        return False
    plan = plan_round(cur, review_set, anchors, check_watched=check_watched)
    p = plan["pins"]
    cur.execute(
        "INSERT INTO personal.ranking_review_rounds (review_set, variant_id, variant_fingerprint, rules_fingerprint, build_id, "
        "eligible_count, eligible_fingerprint, anchors, selection_rule, reading_rule, verification) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (review_set, dc.VARIANT_ID, plan["variant_fingerprint"], plan["rules_fingerprint"], p["build_id"], p["eligible_count"],
         p["eligible_fingerprint"], plan["anchors"], json.dumps(SELECTION_RULE), json.dumps(READING_RULE),
         json.dumps([x["report"] for x in plan["plans"]])),
    )
    for x in plan["plans"]:
        for it in x["items"]:
            cur.execute(
                "INSERT INTO personal.ranking_review_items (review_set, anchor_tconst, candidate_tconst, display_order, surfaced_by, "
                "build_id, snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (review_set, x["anchor"], it["candidate"], it["display_order"], it["surfaced_by"], p["build_id"], json.dumps(it["snapshot"])),
            )
    return True




# ---- reading the marks -----------------------------------------------------------------------------------------
def _blank():
    return {**{k: 0 for k in LABELS}, "labelled": 0}


def _beats(w: dict, l: dict) -> bool:
    return w["good_match"] > l["good_match"] and w["poor_match"] < l["poor_match"]


def anchor_verdict(live: dict, variant: dict) -> dict:
    """The pre-declared per-anchor test on EXCLUSIVE picks. Pure function of the counts."""
    if live["labelled"] == 0 and variant["labelled"] == 0:
        return {"winner": None, "result": "no_difference_to_judge", "fragile": False}
    winner = "variant" if _beats(variant, live) else ("live" if _beats(live, variant) else None)
    if winner is None:
        return {"winner": None, "result": "no_winner", "fragile": False}
    w, l = (variant, live) if winner == "variant" else (live, variant)
    survives = w["good_match"] > l["good_match"] + l["not_sure"] and w["poor_match"] + w["not_sure"] < l["poor_match"]
    return {"winner": winner, "result": f"{winner}_wins", "fragile": not survives}


def round_verdict(anchor_verdicts: list[dict], total_anchors: int = ANCHOR_COUNT) -> dict:
    revealed = len(anchor_verdicts)
    out = {"anchors_read": revealed, "anchors_total": total_anchors, "consequence": READING_RULE["consequence"]}
    if revealed < total_anchors:
        return {**out, "status": "incomplete", "text": f"{revealed} of {total_anchors} anchors revealed; no round verdict yet."}
    for side in ("variant", "live"):
        wins = [v for v in anchor_verdicts if v["winner"] == side]
        if len(wins) >= 2:
            robust = [v for v in wins if not v["fragile"]]
            if len(robust) >= 2:
                return {**out, "status": f"{side}_shows_promise", "fragile": False,
                        "text": f"The {'variant (without decade)' if side == 'variant' else 'live ranking'} shows promise: it wins {len(wins)} of {total_anchors} anchors."}
            return {**out, "status": f"{side}_shows_promise", "fragile": True,
                    "text": f"The {'variant (without decade)' if side == 'variant' else 'live ranking'} wins {len(wins)} of {total_anchors} anchors, "
                            "but at least one win is FRAGILE: the Not sure marks could erase it."}
    return {**out, "status": "no_promise", "fragile": False, "text": "Neither ranking wins at least 2 of the 3 anchors on the pre-declared test."}


def round_outcomes(cur, review_set: str = ROUND_SET) -> dict:
    cur.execute("SELECT item_id, anchor_tconst, surfaced_by, revealed_at FROM personal.ranking_review_items WHERE review_set=%s", (review_set,))
    items = cur.fetchall()
    labels = _latest_labels(cur, [i[0] for i in items]) if items else {}
    anchors = sorted({i[1] for i in items})
    per: dict[str, dict] = {}
    for item_id, anchor, surfaced, revealed_at in items:
        slot = per.setdefault(anchor, {"revealed": True, **{g: _blank() for g in GROUPS}})
        if revealed_at is None:
            slot["revealed"] = False
            continue
        if item_id not in labels:
            continue
        g = "shared" if len(surfaced) == 2 else ("live_only" if surfaced == [SURFACE_LIVE] else "variant_only")
        slot[g][labels[item_id]["label"]] += 1
        slot[g]["labelled"] += 1
    out_anchors, verdicts = {}, []
    for anchor in anchors:
        s = per[anchor]
        if not s["revealed"]:
            out_anchors[anchor] = {"revealed": False}
            continue
        v = anchor_verdict(s["live_only"], s["variant_only"])
        verdicts.append(v)
        full = lambda own: {k: s["shared"][k] + s[own][k] for k in (*LABELS, "labelled")}
        out_anchors[anchor] = {"revealed": True, "groups": {g: s[g] for g in GROUPS}, "verdict": v,
                               "each_rankings_full_top5": {"live": full("live_only"), "without_decade": full("variant_only")}}
    return {"round": True, "review_set": review_set, "variant": dc.VARIANT_ID, "reading_rule": READING_RULE, "by_anchor": out_anchors,
            "round_verdict": round_verdict(verdicts, ANCHOR_COUNT),
            "caution": "Each group holds only a handful of films; this is a hint for a further test, never a scoring change."}


# ---- previews and the CLI ---------------------------------------------------------------------------------------
def masked_preview(cur, plan: dict) -> str:
    """What the round would look like with every candidate name hidden: the reviewer-facing facts as present/absent, plus the
    structure the controller needs (group sizes and ranks) -- no candidate title or id."""
    from pilot.blind_review import _title_card

    L = [f"Round `{plan['review_set']}` — variant `{dc.VARIANT_ID}`", "",
         f"- Pinned build: `{plan['pins']['build_id']}`; eligible films: {plan['pins']['eligible_count']} "
         f"(fingerprint `{plan['pins']['eligible_fingerprint'][:16]}…`); variant fingerprint `{plan['variant_fingerprint'][:16]}…`; "
         f"rules fingerprint `{plan['rules_fingerprint'][:16]}…`", ""]
    for x in plan["plans"]:
        a = _title_card(cur, x["anchor"])
        r = x["report"]
        L += [f"### Anchor: {a['primary_title']} ({a['start_year']})  — {a['title_type_label']}",
              f"- Checks: baseline top five = live endpoint **{'yes' if r['baseline_top5_matches_live_endpoint'] else 'NO'}**; first 10 match "
              f"**{'yes' if r['baseline_first_10_matches_live_endpoint'] else 'NO'}**; only `era_vector` omitted **{'yes' if r['only_era_vector_omitted'] else 'NO'}**; "
              f"same candidates in both runs **{'yes' if r['same_candidate_set_in_both_runs'] else 'NO'}**; exact tie at the cutoff: {r['exact_tie_at_cutoff']}",
              f"- Lists: {r['shared']} shared (shown once), {r['live_only']} live-only, {r['variant_only']} without-decade-only"
              + ("  — **lists identical: nothing to judge on this anchor (kept anyway)**" if r["lists_identical"] else ""),
              f"- {len(x['items'])} films shown in this shuffled order; what the reviewer sees for each (names hidden):", ""]
        L.append("Reviewer view, in the frozen display order (no group, rank or score is shown to the reviewer):")
        L.append("")
        for it in x["items"]:
            c = _title_card(cur, it["candidate"])
            sees = ", ".join(k for k, ok in (("year", c["start_year"]), ("type", c["title_type_label"]), ("runtime", c["runtime_minutes"]),
                                             ("genres", c["imdb_genres"]), ("directors", c["directors"]), ("plot", c["overview"]),
                                             ("cast", c["cast"]), ("tagline", c["tagline"]), (f"keywords×{len(c['tmdb_keywords'])}", c["tmdb_keywords"]),
                                             ("language", c["original_language"]), ("country", c["origin_country"]), ("IMDb link", c["imdb_url"])) if ok)
            L.append(f"- Film {it['display_order']}: {sees}; marks Good / Maybe / Poor / Not sure")
        # Controller-only structure, deliberately NOT in display order and NOT keyed to the "Film N" labels above, so the
        # preview cannot be used to infer which ranking surfaced a film on the page.
        L += ["", "Controller-only structure (sorted by group, then rank; not in display order, no names):", "",
              "| group | live rank → without-decade rank |", "|---|---|"]
        for it in sorted(x["items"], key=lambda i: (GROUPS.index(i["snapshot"]["group"]), i["snapshot"]["live_rank"])):
            s_ = it["snapshot"]
            L.append(f"| {s_['group']} | {s_['live_rank']} → {s_['variant_rank']} |")
        L.append("")
    L += ["**Hidden until the anchor is revealed:** ranks, scores, reasons, and which ranking picked each film. Ratings and popularity are never shown.", "",
          "**Reading rule (fixed before any mark):**"] + [f"- {k}: {v}" for k, v in READING_RULE.items() if k != "id"]
    return "\n".join(L)


def _main(argv: list[str]) -> int:
    import os

    import psycopg2

    cmd = argv[0] if argv else "preview"
    if cmd == "preview":                                         # strictly read-only, against whichever database the URL names
        url = os.environ.get("FILM_COMPLETION_PG_DATABASE_URL") or os.environ["FILM_COMPLETION_TEST_DATABASE_URL"]
        conn = psycopg2.connect(url)
        conn.set_session(readonly=True)
        cur = conn.cursor()
        try:
            print(masked_preview(cur, plan_round(cur)))
        except RoundVerificationError as e:
            print(f"NOT FROZEN — {e}")
            return 2
        return 0
    if cmd == "build":
        if "--apply" not in argv:
            print("Dry run only; pass --apply to freeze the round in the TEST database.")
            return 1
        url = os.environ["FILM_COMPLETION_TEST_DATABASE_URL"]
        conn = psycopg2.connect(url)
        cur = conn.cursor()
        cur.execute("SELECT current_database()")
        name = cur.fetchone()[0]
        if not name.endswith("_test"):
            print(f"Refusing: {name} is not a *_test database.")
            return 1
        print("created" if build_round(cur) else "already exists (unchanged)")
        conn.commit()
        return 0
    print("usage: python -m pilot.decade_round [preview | build --apply]")
    return 1


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))

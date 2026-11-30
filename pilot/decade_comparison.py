"""READ-ONLY setup + verification for ONE pre-declared comparison: the live scorer versus the same scorer with
ONLY the decade component left out. Nothing here writes, no ranking is changed, no review set is created.

The variant is fixed here, in code and in a fingerprint, BEFORE any new marks exist (see SPEC). It is a re-average of
the very component scores the live engine produces -- the live rule (equal weight over the components that remain
available for the pair) is kept, so the only difference between the two runs is the one omitted component.

Safeguards:
  * `Scored(...)` (pilot.ranking_diagnostic) refuses any anchor that is not fully revealed in some review set, so
    Review 1's candidates and rankings cannot enter a report from this module;
  * the report contains counts, ranks and agreement statistics only -- no candidate title, no candidate id.
"""
from __future__ import annotations

import hashlib
import json
import statistics

from pilot.ranking_diagnostic import Scored, _reviewed_items
from pilot.recommendation_service import candidate_pool, get_recommendations, latest_build_id
from pilot.watched_membership import UNWATCHED

VARIANT_ID = "live-minus-decade@1"
OMIT = ("era_vector",)            # the ONLY difference between the two runs
TOP_N = 5                        # proposed list length per ranking in a future blind round
CHECK_DEPTH = 100                # how deep the baseline-reproduction check reads the live ranking
REVIEW2_ANCHORS = (("In a Lonely Place", "tt0042593"), ("Masquerade in Vienna", "tt0025478"), ("The Stuff", "tt0090094"))

SPEC = {
    "variant": VARIANT_ID,
    "baseline": "live: equal-weight mean of every available component score (11 scored components)",
    "treatment": "same, with the decade component (`era_vector`) removed from every pair; nothing else changes",
    "omitted_components": list(OMIT),
    "pool": "pilot.recommendation_service.candidate_pool(media=films, status=unwatched, include_unreleased=False)",
    "feature_build": "latest complete build (pilot.recommendation_service.latest_build_id)",
    "duplicates": "pilot.dedup.exclude_anchor_and_duplicate_titles, exactly as the live ranking applies it",
    "tie_break": "score descending, then candidate id ascending (identical for both runs)",
    "list_length_per_ranking": TOP_N,
    "reweighting": "none -- no weight is added, tuned or renormalised beyond the live equal-weight mean",
}


def spec_fingerprint() -> str:
    return hashlib.sha256(json.dumps(SPEC, sort_keys=True).encode()).hexdigest()


def _ties(rows: list[dict], depth: int) -> dict:
    """Exact score ties inside the first `depth` rows and whether any tie group straddles the TOP_N cut."""
    scores = [round(r["score"], 12) for r in rows[:depth]]
    groups, i = [], 0
    while i < len(scores):
        j = i
        while j + 1 < len(scores) and scores[j + 1] == scores[i]:
            j += 1
        if j > i:
            groups.append((i + 1, j + 1))
        i = j + 1
    return {"tied_groups_in_first_%d" % depth: len(groups),
            "tie_straddles_top_%d_cut" % TOP_N: any(a <= TOP_N < b for a, b in groups),
            "tie_groups_touch_top_%d" % TOP_N: any(a <= TOP_N for a, _ in groups)}


def verify_anchor(cur, anchor: str) -> dict:
    sc = Scored(cur, anchor)                                   # guard: fully revealed anchors only
    a_rows, b_rows = sc.ranking(()), sc.ranking(OMIT)
    a_rank = {r["tconst"]: r["rank"] for r in a_rows}
    b_rank = {r["tconst"]: r["rank"] for r in b_rows}
    out: dict = {"anchor_tconst": anchor}

    # --- same frozen build, same eligible films ---------------------------------------------------------
    pool = candidate_pool(cur, "films", UNWATCHED, False)
    cur.execute("SELECT DISTINCT build_id FROM personal.ranking_review_items WHERE anchor_tconst=%s", (anchor,))
    review_builds = sorted(r[0] for r in cur.fetchall())
    out["same_inputs"] = {
        "build_id": sc.build_id, "latest_build_id": latest_build_id(cur), "build_recorded_with_the_review": review_builds,
        "build_is_the_one_the_review_froze": review_builds == [sc.build_id],
        "eligible_films": len(sc.eligible), "eligible_equals_candidate_pool": sorted(sc.eligible) == sorted(pool["eligible"]),
        "scored_candidates_baseline": len(a_rows), "scored_candidates_treatment": len(b_rows),
        "same_candidate_set_in_both_runs": set(a_rank) == set(b_rank),
        "both_runs_read_the_same_component_scores": True,    # one Scored object feeds both; asserted by construction
    }

    # --- the baseline reproduces the live ranking -------------------------------------------------------
    live = get_recommendations(cur, anchor, UNWATCHED, top_n=CHECK_DEPTH, include_unreleased=False, media="films")["results"]
    live_ids = [r["tconst"] for r in live]
    base_ids = [r["tconst"] for r in a_rows[:len(live_ids)]]
    score_gap = max((abs(l["score"] - a["score"]) for l, a in zip(live, a_rows)), default=0.0)
    live_scores = [round(r["score"], 12) for r in live]
    tied_positions = {i for i, s in enumerate(live_scores) if live_scores.count(s) > 1}
    mismatched = [i for i, (x, y) in enumerate(zip(live_ids, base_ids)) if x != y]
    cur.execute("SELECT (snapshot->>'live_rank_all')::int, candidate_tconst FROM personal.ranking_review_items WHERE anchor_tconst=%s", (anchor,))
    frozen = cur.fetchall()
    out["baseline_reproduces_live"] = {
        "depth_checked": len(live_ids), "same_order_as_the_live_endpoint": not mismatched,
        "positions_that_differ": len(mismatched), "of_which_inside_an_exact_score_tie": len([i for i in mismatched if i in tied_positions]),
        "largest_score_difference": score_gap,
        "frozen_review_ranks_checked": len([1 for fr, t in frozen if fr is not None]),
        "frozen_review_ranks_reproduced": len([1 for fr, t in frozen if fr is not None and a_rank.get(t) == fr]),
    }

    # --- tie-breaking ------------------------------------------------------------------------------------
    out["ties"] = {"baseline": _ties(a_rows, CHECK_DEPTH), "treatment": _ties(b_rows, CHECK_DEPTH),
                   "rule": SPEC["tie_break"],
                   "note": "the live engine's own sort is stable over an unordered candidate list, so an exact tie would be "
                           "ordered arbitrarily by it; both runs here use the explicit rule above"}

    # --- is decade really the ONLY difference? ------------------------------------------------------------
    raw = {r["tconst"]: r["component_scores"] for r in sc.raw}
    a_by, b_by = {r["tconst"]: r for r in a_rows}, {r["tconst"]: r for r in b_rows}
    has_era = [t for t, cs in raw.items() if cs.get("era_vector") is not None and t in a_by and t in b_by]
    no_era = [t for t, cs in raw.items() if cs.get("era_vector") is None and t in a_by and t in b_by]
    out["only_decade_differs"] = {
        "candidates_with_a_decade_score": len(has_era), "candidates_without_one": len(no_era),
        "scored_on_exactly_one_fewer_component": all(b_by[t]["n_used"] == a_by[t]["n_used"] - 1 for t in has_era),
        "unchanged_score_when_no_decade_score_exists": all(abs(a_by[t]["score"] - b_by[t]["score"]) < 1e-12 for t in no_era),
        "components_omitted": list(OMIT),
    }

    # --- how far the two rankings differ (counts only; no titles) ------------------------------------------
    top = lambda m, n: {t for t, r in m.items() if r <= n}
    shifts = [abs(a_rank[t] - b_rank[t]) for t in a_rank if t in b_rank and a_rank[t] <= CHECK_DEPTH]
    out["agreement"] = {
        **{f"top_{n}_shared": len(top(a_rank, n) & top(b_rank, n)) for n in (3, 5, 10)},
        "top_5_only_in_baseline": len(top(a_rank, 5) - top(b_rank, 5)), "top_5_only_in_treatment": len(top(b_rank, 5) - top(a_rank, 5)),
        "median_rank_shift_first_100": statistics.median(shifts) if shifts else None,
        "largest_rank_shift_first_100": max(shifts) if shifts else None,
    }
    items = _reviewed_items(cur, anchor)                       # already-revealed labels, shown by label only
    out["reviewed_items_by_label"] = {}
    for it in items:
        if it["tconst"] in a_rank and it["tconst"] in b_rank:
            out["reviewed_items_by_label"].setdefault(it["label"], []).append((a_rank[it["tconst"]], b_rank[it["tconst"]]))
    return out


def build_report(cur) -> dict:
    cur.execute("SELECT i.review_set, count(*) FROM personal.ranking_review_labels l JOIN personal.ranking_review_items i ON i.item_id=l.item_id GROUP BY 1 ORDER BY 1")
    labels = dict(cur.fetchall())
    cur.execute("SELECT review_set, count(*) AS n, count(revealed_at) FROM personal.ranking_review_items GROUP BY 1 ORDER BY 1")
    sets = {s: {"items": n, "revealed": r} for s, n, r in cur.fetchall()}
    return {"spec": SPEC, "fingerprint": spec_fingerprint(), "label_rows_at_time_of_declaration": labels, "review_sets": sets,
            "anchors": {name: verify_anchor(cur, t) for name, t in REVIEW2_ANCHORS}}


def render_markdown(rep: dict, generated: str = "2026-11-30") -> str:
    A = rep["anchors"]
    first = next(iter(A.values()))["same_inputs"]
    L = ["# Live scorer vs the same scorer without decade — proposed setup and verification (read-only)", "",
         f"Generated {generated} from feature build `{first['build_id']}`. **Nothing was changed**: no scoring, no feature build, no review set, "
         "no production row; Review 1 and Review 2 (items, marks, reveals) are untouched. This page names **no candidate film** and was built only from "
         "anchors of the fully revealed Review 2 (a guard refuses every other anchor, so Review 1's candidates and rankings cannot appear).", "",
         "## 1. The variant, fixed before any new marks", "",
         f"- id `{rep['spec']['variant']}`, fingerprint `{rep['fingerprint']}` (sha256 of the specification below; changing anything changes it)",
         f"- label rows that existed when this was declared: {rep['label_rows_at_time_of_declaration']}; review sets: {rep['review_sets']}"]
    L += [f"- **{k}**: {v}" for k, v in rep["spec"].items() if k != "variant"]
    L += ["", "Why only decade: in Review 2 the decade signal alone carried the two Poor Westerns (alone it moved them from #2/#3 to #15/#19), whereas leaving out "
          "language, country and decade together confounds that with other effects. Decade is the single signal whose effect can be attributed cleanly. "
          "It is **not** one-sided: the same omission moves one Good-marked film from #25 to #91 (decade was helping it) and another Good film from #39 to #16. "
          "This describes Review 2; it is **not** evidence that removing decade is better, and the point of a fresh round is to find out.", "",
          "## 2. Verification (Review 2 anchors; both runs from the same objects)", ""]
    ok = lambda b: "PASS" if b else "**FAIL**"
    for name, v in A.items():
        s, b, t, d, g = v["same_inputs"], v["baseline_reproduces_live"], v["ties"], v["only_decade_differs"], v["agreement"]
        L += [f"### {name}", "",
              f"- Same frozen build: `{s['build_id']}` — latest complete build `{s['latest_build_id']}`, build recorded with the review {s['build_recorded_with_the_review']} → "
              f"{ok(s['build_is_the_one_the_review_froze'] and s['build_id'] == s['latest_build_id'])}",
              f"- Same eligible films: {s['eligible_films']}, equal to `candidate_pool()` → {ok(s['eligible_equals_candidate_pool'])}; candidates scored "
              f"{s['scored_candidates_baseline']} (baseline) / {s['scored_candidates_treatment']} (treatment), identical set → {ok(s['same_candidate_set_in_both_runs'])}",
              f"- Baseline reproduces live: first {b['depth_checked']} positions of the live endpoint match → {ok(b['same_order_as_the_live_endpoint'])} "
              f"({b['positions_that_differ']} differ, {b['of_which_inside_an_exact_score_tie']} of them inside an exact score tie); largest score difference {b['largest_score_difference']:.2e}; "
              f"frozen review ranks reproduced {b['frozen_review_ranks_reproduced']}/{b['frozen_review_ranks_checked']}",
              f"- Tie-breaking (`{t['rule']}`): exact-tie groups in the first {CHECK_DEPTH} — baseline {t['baseline']['tied_groups_in_first_%d' % CHECK_DEPTH]}, "
              f"treatment {t['treatment']['tied_groups_in_first_%d' % CHECK_DEPTH]}; a tie reaching the top {TOP_N} — baseline {t['baseline']['tie_groups_touch_top_%d' % TOP_N]}, "
              f"treatment {t['treatment']['tie_groups_touch_top_%d' % TOP_N]}",
              f"- Decade is the only difference: {d['candidates_with_a_decade_score']} candidates have a decade score and are each scored on exactly one fewer component → "
              f"{ok(d['scored_on_exactly_one_fewer_component'])}; {d['candidates_without_one']} have none and keep an identical score → {ok(d['unchanged_score_when_no_decade_score_exists'])}",
              f"- How far the rankings differ (counts only): top 3 shared {g['top_3_shared']}/3, top 5 shared {g['top_5_shared']}/5 "
              f"({g['top_5_only_in_baseline']} only in live, {g['top_5_only_in_treatment']} only without decade), top 10 shared {g['top_10_shared']}/10; "
              f"median rank shift over the first {CHECK_DEPTH}: {g['median_rank_shift_first_100']}, largest {g['largest_rank_shift_first_100']}", ""]
        rb = v["reviewed_items_by_label"]
        if rb:
            L.append("- Already-revealed Review 2 marks, by label only (live rank → rank without decade): " +
                     "; ".join(f"{lab}: " + ", ".join(f"{a}→{b}" for a, b in sorted(pairs)) for lab, pairs in sorted(rb.items())))
            L.append("")
    L += ["Tie note: the live engine sorts a stable list built from an unordered set, so an exact tie would be ordered arbitrarily by it; "
          "this comparison states its own rule and the checks above show whether any tie reaches the compared lists.", "",
          "## 3. Proposed setup for a future blind round (nothing below is built)", "",
          "1. **Anchors.** Three **new** watched films (not any Review 1 or Review 2 anchor), chosen by a coverage rule written down first — a decade score exists for the anchor and "
          "at least 10 of the 11 scored components are stored — and by no ranking information. Verified with the existing `verify_anchors`. "
          "No candidate list is computed for them until the set is built.",
          f"2. **Lists.** For each anchor, the top {TOP_N} of the live ranking and the top {TOP_N} of the without-decade ranking, from the same pool/build/tie rule. "
          "A film in both lists is **shown once**; the frozen record keeps which ranking(s) surfaced it (`live`, `no_decade`, or both). Order is shuffled; the page shows no rank, "
          "score, reason or provenance (as in Reviews 1 and 2).",
          "3. **Marks.** Good match / Maybe / Poor match / Not sure, with the same answerable-for-unfamiliar-films facts as Review 2 (cast, tagline, keywords, language/country labelled, "
          "IMDb link; no ratings). Reveal after every film of an anchor is marked, then lock.",
          "4. **Reporting.** Per anchor, separately: Good / Maybe / Poor / Not sure counts for (a) shared picks, (b) live-only picks, (c) without-decade-only picks; and each ranking's full top "
          f"{TOP_N} (shared + its own) as a second view. Not sure is never merged into Maybe or dropped. No composite score, no cross-anchor pooled percentage, no significance claim; "
          "an anchor whose two lists are identical is reported as 'no difference to judge', not as agreement evidence.",
          "5. **Pre-declared reading rule.** The round can *suggest* a direction only if the same direction holds in at least 2 of 3 anchors on Good **and** Poor counts of the "
          "exclusive picks; otherwise it is reported as inconclusive. Even then it justifies a further test, not a scoring change — the live scorer stays as is.",
          "6. **Code needed (proposal, not done).** A migration 051 widening the `surfaced_by` check from `{'live','content'}` to include `'no_decade'`, a variant-aware set builder "
          "reusing `Scored.ranking`, and a per-group outcomes view. The existing sets and their constraint are not touched by this proposal.",
          "7. **Not part of it.** Review 1 remains the live-vs-content test and stays blind; the Review 2 marks are not reused as evidence for the new variant, and no candidate "
          "name from this verification is published.", ""]
    return "\n".join(L)


if __name__ == "__main__":   # python -m pilot.decade_comparison > docs/DECADE_COMPARISON_SETUP.md
    import os

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    conn.set_session(readonly=True)
    print(render_markdown(build_report(conn.cursor())))

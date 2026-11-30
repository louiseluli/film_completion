# Live scorer vs the same scorer without decade — proposed setup and verification (read-only)

Generated 2026-11-30 from feature build `pg_watched_v12_ddd_mood_fix_20261003`. **Nothing was changed**: no scoring, no feature build, no review set, no production row; Review 1 and Review 2 (items, marks, reveals) are untouched. This page names **no candidate film** and was built only from anchors of the fully revealed Review 2 (a guard refuses every other anchor, so Review 1's candidates and rankings cannot appear).

## 1. The variant, fixed before any new marks

- id `live-minus-decade@1`, fingerprint `b2d87c9a14015ed15d59a72180d3e48432d31703f29ec575140d84b5e4964953` (sha256 of the specification below; changing anything changes it)
- label rows that existed when this was declared: {'blind-2026-11-b': 23}; review sets: {'blind-2026-11': {'items': 18, 'revealed': 0}, 'blind-2026-11-b': {'items': 16, 'revealed': 16}}
- **baseline**: live: equal-weight mean of every available component score (11 scored components)
- **treatment**: same, with the decade component (`era_vector`) removed from every pair; nothing else changes
- **omitted_components**: ['era_vector']
- **pool**: pilot.recommendation_service.candidate_pool(media=films, status=unwatched, include_unreleased=False)
- **feature_build**: latest complete build (pilot.recommendation_service.latest_build_id)
- **duplicates**: pilot.dedup.exclude_anchor_and_duplicate_titles, exactly as the live ranking applies it
- **tie_break**: score descending, then candidate id ascending (identical for both runs)
- **list_length_per_ranking**: 5
- **reweighting**: none -- no weight is added, tuned or renormalised beyond the live equal-weight mean

Why only decade: in Review 2 the decade signal alone carried the two Poor Westerns (alone it moved them from #2/#3 to #15/#19), whereas leaving out language, country and decade together confounds that with other effects. Decade is the single signal whose effect can be attributed cleanly. It is **not** one-sided: the same omission moves one Good-marked film from #25 to #91 (decade was helping it) and another Good film from #39 to #16. This describes Review 2; it is **not** evidence that removing decade is better, and the point of a fresh round is to find out.

## 2. Verification (Review 2 anchors; both runs from the same objects)

### In a Lonely Place

- Same frozen build: `pg_watched_v12_ddd_mood_fix_20261003` — latest complete build `pg_watched_v12_ddd_mood_fix_20261003`, build recorded with the review ['pg_watched_v12_ddd_mood_fix_20261003'] → PASS
- Same eligible films: 231, equal to `candidate_pool()` → PASS; candidates scored 231 (baseline) / 231 (treatment), identical set → PASS
- Baseline reproduces live: first 100 positions of the live endpoint match → PASS (0 differ, 0 of them inside an exact score tie); largest score difference 0.00e+00; frozen review ranks reproduced 6/6
- Tie-breaking (`score descending, then candidate id ascending (identical for both runs)`): exact-tie groups in the first 100 — baseline 0, treatment 0; a tie reaching the top 5 — baseline False, treatment False
- Decade is the only difference: 231 candidates have a decade score and are each scored on exactly one fewer component → PASS; 0 have none and keep an identical score → PASS
- How far the rankings differ (counts only): top 3 shared 1/3, top 5 shared 2/5 (3 only in live, 3 only without decade), top 10 shared 6/10; median rank shift over the first 100: 6.0, largest 92

- Already-revealed Review 2 marks, by label only (live rank → rank without decade): good_match: 1→1, 25→91; maybe: 9→4; not_sure: 13→8; poor_match: 2→15, 3→19

### Masquerade in Vienna

- Same frozen build: `pg_watched_v12_ddd_mood_fix_20261003` — latest complete build `pg_watched_v12_ddd_mood_fix_20261003`, build recorded with the review ['pg_watched_v12_ddd_mood_fix_20261003'] → PASS
- Same eligible films: 231, equal to `candidate_pool()` → PASS; candidates scored 231 (baseline) / 231 (treatment), identical set → PASS
- Baseline reproduces live: first 100 positions of the live endpoint match → PASS (0 differ, 0 of them inside an exact score tie); largest score difference 0.00e+00; frozen review ranks reproduced 5/5
- Tie-breaking (`score descending, then candidate id ascending (identical for both runs)`): exact-tie groups in the first 100 — baseline 0, treatment 0; a tie reaching the top 5 — baseline False, treatment False
- Decade is the only difference: 231 candidates have a decade score and are each scored on exactly one fewer component → PASS; 0 have none and keep an identical score → PASS
- How far the rankings differ (counts only): top 3 shared 2/3, top 5 shared 4/5 (1 only in live, 1 only without decade), top 10 shared 6/10; median rank shift over the first 100: 14.0, largest 61

- Already-revealed Review 2 marks, by label only (live rank → rank without decade): good_match: 1→2, 2→3, 3→4, 39→16; maybe: 93→88

### The Stuff

- Same frozen build: `pg_watched_v12_ddd_mood_fix_20261003` — latest complete build `pg_watched_v12_ddd_mood_fix_20261003`, build recorded with the review ['pg_watched_v12_ddd_mood_fix_20261003'] → PASS
- Same eligible films: 231, equal to `candidate_pool()` → PASS; candidates scored 231 (baseline) / 231 (treatment), identical set → PASS
- Baseline reproduces live: first 100 positions of the live endpoint match → PASS (0 differ, 0 of them inside an exact score tie); largest score difference 0.00e+00; frozen review ranks reproduced 5/5
- Tie-breaking (`score descending, then candidate id ascending (identical for both runs)`): exact-tie groups in the first 100 — baseline 0, treatment 0; a tie reaching the top 5 — baseline False, treatment False
- Decade is the only difference: 231 candidates have a decade score and are each scored on exactly one fewer component → PASS; 0 have none and keep an identical score → PASS
- How far the rankings differ (counts only): top 3 shared 1/3, top 5 shared 3/5 (2 only in live, 2 only without decade), top 10 shared 8/10; median rank shift over the first 100: 3.0, largest 54

- Already-revealed Review 2 marks, by label only (live rank → rank without decade): maybe: 1→1; not_sure: 3→6, 111→102; poor_match: 2→4, 38→37

Tie note: the live engine sorts a stable list built from an unordered set, so an exact tie would be ordered arbitrarily by it; this comparison states its own rule and the checks above show whether any tie reaches the compared lists.

## 3. Proposed setup for a future blind round (nothing below is built)

1. **Anchors.** Three **new** watched films (not any Review 1 or Review 2 anchor), chosen by a coverage rule written down first — a decade score exists for the anchor and at least 10 of the 11 scored components are stored — and by no ranking information. Verified with the existing `verify_anchors`. No candidate list is computed for them until the set is built.
2. **Lists.** For each anchor, the top 5 of the live ranking and the top 5 of the without-decade ranking, from the same pool/build/tie rule. A film in both lists is **shown once**; the frozen record keeps which ranking(s) surfaced it (`live`, `no_decade`, or both). Order is shuffled; the page shows no rank, score, reason or provenance (as in Reviews 1 and 2).
3. **Marks.** Good match / Maybe / Poor match / Not sure, with the same answerable-for-unfamiliar-films facts as Review 2 (cast, tagline, keywords, language/country labelled, IMDb link; no ratings). Reveal after every film of an anchor is marked, then lock.
4. **Reporting.** Per anchor, separately: Good / Maybe / Poor / Not sure counts for (a) shared picks, (b) live-only picks, (c) without-decade-only picks; and each ranking's full top 5 (shared + its own) as a second view. Not sure is never merged into Maybe or dropped. No composite score, no cross-anchor pooled percentage, no significance claim; an anchor whose two lists are identical is reported as 'no difference to judge', not as agreement evidence.
5. **Pre-declared reading rule.** The round can *suggest* a direction only if the same direction holds in at least 2 of 3 anchors on Good **and** Poor counts of the exclusive picks; otherwise it is reported as inconclusive. Even then it justifies a further test, not a scoring change — the live scorer stays as is.
6. **Code needed (proposal, not done).** A migration 051 widening the `surfaced_by` check from `{'live','content'}` to include `'no_decade'`, a variant-aware set builder reusing `Scored.ranking`, and a per-group outcomes view. The existing sets and their constraint are not touched by this proposal.
7. **Not part of it.** Review 1 remains the live-vs-content test and stays blind; the Review 2 marks are not reused as evidence for the new variant, and no candidate name from this verification is published.


# Interactive QA Report

Date: 2026-11-22
App: Film Completion "Recommendation Pilot"
Environments: P = http://127.0.0.1:8100/, T = http://127.0.0.1:8300/
Browser: integrated headed Chromium via Playwright; version not exposed by the browser integration. Safari and Firefox were not available.

## Executive summary

- **Dead-button verdict:** NOT reproduced in headed Chromium. Every initially visible P button was enabled and visible; T write controls behaved as designed. The P page is now served with `Cache-Control: no-cache`.
- **What works:** P media counts, P time-travel preset (59 / 50 first page), T blind-review mark/reveal locking, T spoiler reveal gating, T identity confirm/reconcile/undo/persistence, and malformed identity-id validation.
- **What is broken or uncertain:** P identity UI reports "Your decisions (newest 100 of 229)" and T initially loaded 0 unresolved only after a write; this is inconsistent with the brief's 264-row invariant and needs Louise to judge whether the UI count is stale or data drift is present.
- **What needs judgment:** full manual browser matrix, real blind-review item details, 430-title paging, server-failure retry paths, add/watch/reaction/editor writes, and cross-browser smooth scrolling.

## P0: stale page and dead button

| Check | Result | Evidence |
|---|---|---|
| Server marker | PASS | `grep -c bringIntoView` = 5 |
| Cache header | PASS | `Cache-Control: no-cache`; ETag and Last-Modified also present |
| P media counts API | PASS | 2574 films / 2341 watched / 233 unwatched; 17 TV / 17 watched |
| Hard reload | PASS | P reloaded and rendered the same Films state |
| P button census | PASS (no dead buttons observed) | 12 of 14 visible/enabled initially; Expand/Collapse absent until results |
| T button census | PASS for observed controls | Blind, search, identity, watch-entry, characteristic, shortlist, and cohort controls enabled |
| Smooth-scroll/open panel | PASS in Chromium | Identity queue Open film changed scrollY from 0 to 2132.5 and rendered the panel |
| Verdict | NOT REPRODUCED | No exact dead button could be identified; no disabled or covered button was found among tested visible controls |

## Results table

| Plan step | Result | Evidence / limitation |
|---|---|---|
| A1 | PASS | P loaded, no cache defect, counts and both banners visible |
| A2 | BLOCKED | Hash/without-reload behavior only partially exercised; browser automation did not expose address-bar DevTools navigation |
| A3 | BLOCKED | Narrow 390px and desktop zoom/contrast not exhaustively exercised |
| A4 | BLOCKED | Screen-reader and keyboard matrix not fully exercised |
| A5 | BLOCKED | Rapid double-click/stuck-loading stress not run |
| A6 | BLOCKED | T server stopped mid-session / retry behavior not run |
| B1 | PASS | P Films state and TV switch observed; TV leads were present |
| B2 | PASS | P TV view showed 17 TV watched / 0 unwatched and leads count 4 |
| B3 | BLOCKED | TV recommendation/Unwatched empty state not run |
| B4 | BLOCKED | In-flight media-switch stale-result race not run |
| B5 | BLOCKED | Episode panel evidence text not verified |
| C1-C6 | PARTIAL | Shortlist anchors observed; full 6x5 and content quality/anchor-limit suite not run |
| D1-D4 | PARTIAL | P and T Find rendered type-labelled/search results and T film panel; injection/very-long/empty suites not completed |
| E1 | PASS/PARTIAL | P time travel = 59, showing 50 of 59, Films/All; TV = 0 matched |
| E2 | PARTIAL | Paging control and 1-50 text observed; 430-title full page not run |
| E3 | BLOCKED | Custom filter combination suite not run |
| E4 | PARTIAL | Spoiler fields hidden before reveal; no result named death content |
| E5 | BLOCKED | Forced characteristic server failure/retry not run |
| F1-F3 | PASS/PARTIAL | T tt9000001 hid QA spoiler until Reveal, then showed settled death and frozen-build line; P named-film spot checks not all run |
| F4-F6 | PARTIAL | T actor/film panel and identity refresh observed; full actor bio/editor suite not run |
| G1-G2 | PARTIAL/PASS | P queue loaded and T 1-card evidence loaded; P 264 invariant not verified by UI |
| G3 | PASS | T Open film panel appeared and scrolled from identity queue |
| G4 | PASS | T confirm reconciled 1 claim/1 death event and exposed Undo/Open actor page |
| G5 | PASS | T Undo returned 1 unresolved case and removed the decision |
| G6 | PASS | T malformed xyz lookup refused with "Enter an IMDb person id like nm0000001" |
| G7-G8 | BLOCKED | Forced reconcile/Open-film failures not run |
| H1 | BLOCKED/PARTIAL | P blind review was not opened or clicked; T custom-review blindness and reveal behavior passed |
| H2-H6 | PASS/PARTIAL | T marks persisted/reload was not repeated after reveal; reveal locking passed, cheating DOM/network not exhaustively inspected |
| I1-I3 | BLOCKED | Watch entry/reaction/editors not written in P and write suite not completed in T |
| J | BLOCKED | Cohort progress button not exercised |
| K1 | BLOCKED | HTML-injection fixture appearance not fully inspected |
| K2-K3 | BLOCKED | Bad API input and timing matrix not run |
| L | PARTIAL | P media counts and characteristic count verified; SQL cross-check and identity 264 invariant not confirmed |

## Could not test

- Safari and Firefox: unavailable in the current browser/tool environment.
- DevTools Console/Network as a persistent visual panel: browser integration exposed DOM snapshots but not a console/network timeline.
- Screen recording and full keyboard/mobile matrix.
- The real P blind-review mark/reveal writes and `RANKING_CONTENT_COMPARISON.md` (prohibited).
- Full server-stop/retry, reconcile/Open-film failure, and editor suites.
- Full 430-title paging and 20+ mixed-action long-session test.

## Evidence

- [P media and counts](/Users/louisesfer/Documents/Programming/film_completion/docs/qa/evidence/P_media_and_counts.png)
- [T identity decisions](/Users/louisesfer/Documents/Programming/film_completion/docs/qa/evidence/T_identity_decisions.png)

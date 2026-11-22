# Recommendation Pilot Frontend Audit

> **Resolution note (2026-11-22).** Everything in the "Recommended priority" list below was resolved in commit
> `b605312` (2026-10-08, *fix: recommendation pilot frontend reliability, XSS-safe rendering, reversed-death display*):
> pool and Include Planned/Canceled changes now re-query; the six-anchor limit is enforced with a visible count and a
> message on a seventh pick; a run-generation counter makes overlapping runs safe; one `escHtml` helper (plus `safeHref`)
> is used for sourced text; every fetch goes through `fetchJson` with an inline error and retry. Browser regression
> coverage lives in `tests/test_pilot_browser_regression.py`. The audit text below is preserved unchanged as the
> historical record of what was found on 2026-10-06; it does not describe the current page.

Date: 2026-10-06

Scope: interactive audit of `pilot/static/index.html` against the running Recommendation Pilot at `http://localhost:8100`, with supporting review of `pilot/app.py`, `pilot/recommendation_service.py`, and `pilot/characteristic_search.py`.

## Executive summary

The core recommendation path is working. The pilot loads its shortlist, preselects six deterministic anchors, returns populated recommendation cards, and exposes useful explanations, component counts, coverage notes, Cinemorgue state, reactions, and watch-history state.

Two workflow defects materially contradict the page's stated behavior:

1. Changing the candidate-pool radio or the Include Planned/Canceled checkbox does not re-query existing recommendations. The control changes visually only in the radio's checked state; the banner and rendered recommendation pool remain unchanged.
2. The shortlist has no six-anchor limit. All 12 cards can be selected and the recommendation button remains enabled, despite the instruction to choose up to approximately six anchors.

There are also resilience and security risks: initial API failures can leave the page in a permanent loading state, recommendation rendering has no user-facing error state, and multiple `innerHTML` templates interpolate database/API values without escaping.

## What was checked

### 1. Page load and shortlist

**Working**

- The pilot page loaded successfully from port 8100.
- `/api/shortlist` populated all 12 expected titles.
- Six titles were preselected by default.
- Cards showed title, year, director, genres, and enrichment coverage.

**Not working / risk**

- There is no visible error state if `loadShortlist()` fails. The initial `Loading shortlist...` text can remain indefinitely because the fetch has no `catch` path.
- The page says “choose up to ~6 anchors,” but the checkbox handler adds every selected title to `state.selected` without enforcing a maximum. Interactive check: all 12 checkboxes could be selected and the recommendation button stayed enabled.

### 2. Candidate pool controls

**Working**

- Unwatched is selected initially.
- The banner text correctly describes the initial Unwatched pool.
- The backend recommendation endpoint supports `unwatched`, `watched`, and `all`, plus `include_unreleased`.

**Confirmed defect: controls do not refresh results**

- The radio listener only assigns `state.poolStatus` and calls `updatePoolBanner()`.
- It does not clear or rerender `#anchors`.
- The Include Planned/Canceled listener only assigns `state.includeUnreleased`.
- Interactive check: after recommendations were rendered, selecting Watched checked the radio but the banner still said Unwatched and the existing recommendation cards remained unchanged. The checkbox has the same missing re-query behavior.
- Expected behavior, explicitly stated in the UI: changing either control must re-query from scratch before ranking.

Relevant implementation: `pilot/static/index.html`, the `pool-status` and `include-unreleased-box` listeners near the page state initialization, and `renderAnchor()` near the recommendation fetch.

### 3. Find a film

**Working**

- Searching `Gold Rush` returned `The Gold Rush (1925)`.
- Selecting the result opened a standalone film panel with IMDb genres, directors, extended classifications, Cinemorgue status, reaction controls, and the “Add or correct death information” action.
- The search is independent of the recommendation pool, as intended.

**Risk**

- Search/render failures are not consistently surfaced as a friendly inline error. Several fetches assume a JSON response and do not check `res.ok` before using it.

### 4. Add a watch entry

**Working**

- Invalid input (`not-a-tconst`) returned a clear validation message explaining the accepted IMDb URL/tconst formats.
- Resolving `tt0015864` displayed The Gold Rush before any save action.
- The preview showed the separate confirmation button and correctly identified the existing watch-ledger entry as a rewatch case.
- No confirmation was clicked during this audit, so no watch history was modified.

### 5. Characteristic search

**Working**

- The Time travel preset ran successfully: 59 matches, 50 displayed, each with a Wikidata `wdt:P136` reason.
- The Horror + protagonists survive preset ran successfully and preserved the evidence-aware distinction: 0 confirmed matches, 0 documented non-matches, and 435 unresolved possibilities.
- The displayed coverage caveat correctly warns that absence can mean undocumented coverage rather than proof of absence.
- Presets update the visible controls before searching.

**Risk**

- Preset/search failures are not consistently presented as inline errors; some catches are empty or only allow the browser console to show the failure.

### 6. Recommendation results

**Working**

- The default six selected anchors produced six anchor blocks and populated ranked recommendation cards.
- Results included scores, component counts, ranking explanations, component contribution/coverage details, Cinemorgue status, reaction controls, and watch-ledger state.
- Unwatched results correctly showed “Not yet watched” and an “Add to watch history” action rather than reaction controls.
- The backend service applies status filtering before similarity ranking, and the UI displays the resulting candidate-pool size and build ID.

**Risk**

- `Show recommendations...` renders anchors sequentially. A single failed recommendation request can reject the click handler and leave later selected anchors unrendered, with no page-level error message.
- Rapidly starting another recommendation run before the previous run finishes can produce `TypeError: Cannot set properties of null (setting 'innerHTML')` in `renderObservationsForSlot`, leaving a recommendation block stuck on `Loading recommendations...`. A single completed run rendered correctly after waiting for all six anchors.
- The page creates recommendation markup with `innerHTML` and interpolates title names, genres, explanations, director names, status labels, and other API/database values without a shared escaping function. A title or sourced field containing HTML could become executable markup. This should be fixed before treating the pilot as safe for untrusted catalog data.
- The same unescaped-template pattern appears in the film, character, identity-review, and observation editors.

### 7. Expanded control pass

**Verified working**

- Empty title search returned `No matching titles.`.
- Person lookup for Carole Lombard populated the person selector.
- A reaction could be selected and then cleared; the active reaction state updated correctly.
- The death-observation editor opened with its expected inputs and could be canceled without saving.
- The character/ending editor opened, showed the protagonist-review control, and returned the expected empty-character state.
- Submitting the character editor without a name returned `Character name is required.` without making a write.
- Identity review opened and correctly reported no unresolved Cinemorgue actor mentions for The Gold Rush.
- The `Show recommendations...` button successfully re-ran the full six-anchor set for Watched, All, and Unwatched when each run was allowed to finish. All produced the expected pool labels and candidate counts; All showed 2,589 candidates and Unwatched showed 233 in the live build.
- Enabling Planned/Canceled and rerunning changed the All candidate count from 2,589 to 2,591 and changed the pool note from excluded-by-default to included, confirming the backend toggle works when a rerun is explicitly triggered.

**Intentionally not committed during the audit**

- Confirming a watch entry, saving a death observation, adding a character, saving an assessment, confirming an identity correction, or leaving an identity unresolved would modify the shared database. These controls were opened and their validation/read-only states were checked where possible, but no durable test data was created.

## Validation commands

The main React frontend was not the audited surface for this request. Its production build was nevertheless checked earlier with:

```text
cd frontend && npm run build
```

Result: compiled successfully. The only warning was stale Browserslist data.

The Recommendation Pilot was exercised through the browser at:

```text
http://localhost:8100
```

The backend was already available on that port. A second startup attempt confirmed port 8100 was occupied by the running pilot, so the existing instance was reused.

Focused pilot tests were also collected with:

```text
pytest tests/test_pilot_recommendation_service.py tests/test_pilot_shortlist.py -q
```

Result: 12 tests skipped because `FILM_COMPLETION_TEST_DATABASE_URL` was not configured. No test failures were observed; the tests require a dedicated test database and must not use the production database.

## Recommended priority

1. Re-run recommendations when candidate-pool or Include Planned/Canceled controls change, with cancellation/debouncing if needed.
2. Enforce the shortlist maximum in the checkbox handler and communicate the limit when a seventh anchor is attempted.
3. Add page-level error and retry states for shortlist loading, recommendation loading, title search, and characteristic search.
4. Replace interpolated `innerHTML` for external/database values with DOM text nodes or a single audited escaping helper.
5. Add a browser smoke test covering pool changes, shortlist limits, preset searches, and the two-step watch-entry flow.

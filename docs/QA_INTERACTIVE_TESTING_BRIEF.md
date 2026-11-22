# Interactive QA brief — Film Completion "Recommendation Pilot"

**You are a QA engineer with a real, interactive browser.** Your job is to use the app the way its owner (Louise) does, find
what is broken, confusing or untested, and write evidence-backed reports. You are **not** asked to change application code.

Read this whole brief first. It is self-contained.

---

## 0. The first thing to investigate: "the button is not clicking"

Louise reported, in her own browser, that **a button does not respond when clicked**. She did not say which one. Automated
headless-Chromium tests (Playwright) click every button in the app successfully, so the cause is probably specific to a real
browser or to page state. This is the top priority (P0). Do it before anything else:

1. Open the app in a **real, headed browser** (Chrome first; then Safari and Firefox if you can). Open DevTools → Console and
   Network. Leave them open for the entire session and record every error.
2. **Rule out a stale page first.** Hard-refresh (Cmd/Ctrl+Shift+R). Then check what the server really serves:
   `curl -s http://127.0.0.1:8100/ | grep -c bringIntoView` must print `5` (the current page). Compare with what the browser shows
   (View Source / Sources tab). If they differ, that is a caching bug: report it (check the response headers with
   `curl -s -D - -o /dev/null http://127.0.0.1:8100/`: the server now sends `Cache-Control: no-cache`; before that fix it sent only
   `ETag`/`Last-Modified`, which lets a browser tab keep running an older copy of the page — a prime suspect for a button that
   "does nothing" because the tab predates a fix). Ask Louise which tab she used and whether it was reloaded after the last update.
3. **Do a button census.** In the writable QA environment (section 2, Environment T), enumerate every `<button>` on the page
   (`document.querySelectorAll('button')`), grouped by section. For each: is it visible, enabled, covered by another
   element (`document.elementFromPoint` at its centre), does clicking it change the page or call the network? Record a table.
4. For each button that appears dead, record: which section, exact label, browser + version, whether the button was
   `disabled`, any console error, any overlay on top of it, whether a network request fired, and a screen recording or
   screenshots before/after. Candidate suspects, in order of likelihood:
   - **Open film / Open actor page** (identity queue cards and "Your decisions"), and clicking a result in **Find** — they open
     a panel far down the page and now scroll to it with `scrollIntoView({behavior:'smooth'})`; check whether it opens but
     the scroll fails in some browser.
   - **Load more** (discovery results) — it disables itself while loading; check it re-enables on error.
   - **Reveal reasons and rankings** — disabled until every title of that anchor is marked (this is by design; check the
     disabled state is visually obvious and explained).
   - Blind-review **label buttons** (Good match / Maybe / Poor match / Not sure) — disabled once an anchor is revealed.
   - **Start / continue Review 2** and the banner links (`#blind-review`, `#blind-review-2`, `#identity-queue`).
   - **Expand all details / Collapse all details**, the **Media view** radios, **Confirm / Defer / Undo / Look up**.
5. Deliver a clear verdict: *reproduced (which button, why)*, or *not reproduced (what you tried)*.

---

## 1. What the app is

A local single-user FastAPI app plus one static page (`pilot/static/index.html`, plain JS, no framework) for a personal movie
database. Repo: `/Users/louisesfer/Documents/Programming/film_completion`. Postgres database `film_completion_v2` holds ~2,591
IMDb titles: **2,358 watched**, 233 unwatched candidates. IMDb is the canonical source for identities, names, cast, crew,
directors and core genres; TMDB, Wikidata and Cinemorgue are supplemental and must always be source-labelled.

Main screens, top to bottom on the single page:

| Section | What it does |
|---|---|
| Banners | links to the blind review(s) and the identity queue |
| **Media view** | Films / TV split by IMDb `title_type`; counts line; TV "Cinemorgue leads" panel |
| **Blind ranking review** | two short reviews (3 anchors each); label titles without seeing which ranking surfaced them; reveal; outcomes |
| **Candidate pool** | Watched / Unwatched / All; "Include Planned/Canceled projects" |
| **Find a film** | title search; scope = selected media view or whole catalog |
| **Identity queue** | cohort-wide unresolved Cinemorgue actor mentions; confirm / correct / defer / undo; "Your decisions" |
| Add a watch entry | resolve an IMDb URL/tconst, then confirm |
| **Characteristic search** | filters + presets (time travel, horror + protagonists survive, Carole Lombard screwball); paged lists |
| **Shortlist** | up to 6 anchors; **Show recommendations**; Expand/Collapse all details |
| Watched-cohort progress | on-demand status panel |
| Film / actor panels | opened by clicking titles/names; death details behind a "Reveal death details" button |

**Spoilers are a core promise:** death and ending information must never appear until the user clicks an explicit reveal
control. Test this everywhere.

**Blindness is a core promise:** in the blind review, nothing before reveal may show ranks, scores, reasons or which ranking
surfaced a title.

---

## 2. Two environments — read this before touching anything

### Environment P — real data (port 8100). **READ-ONLY.**
`http://127.0.0.1:8100/` is Louise's live pilot on the real database. Use it to check real numbers and real-data rendering.
**Do not click anything that writes.** Specifically never click, on Environment P:

- Identity queue: **Confirm…, Confirm this person, Defer, Undo** (cards and "Your decisions"), **Look up → Confirm**.
- Blind review: any label button (**Good match / Maybe / Poor match / Not sure**) and **Reveal reasons and rankings**, for
  either real review. Marks and reveals are Louise's data and a reveal locks marks. (You may load the review pages and look
  at the unmarked, blind state.)
- Add a watch entry → **confirm**; any reaction button; **Add or correct death information** save; character/ending
  editor save; identity-review (per film) save.
- Do not run SQL that reads `personal.ranking_review_items.surfaced_by` or `snapshot`, and **do not open
  `docs/RANKING_CONTENT_COMPARISON.md`** — either would reveal which ranking surfaced the titles in her blind reviews.
- Opening film/actor panels, searching, paging, switching views, expanding details and loading the queue are all fine.

If the app on 8100 is not running: `cd /Users/louisesfer/Documents/Programming/film_completion && set -a; . ./.env; set +a;
.venv/bin/python -m uvicorn pilot.app:app --port 8100 --host 127.0.0.1`.

### Environment T — disposable test data (port 8300). **Write freely here.**
```
cd /Users/louisesfer/Documents/Programming/film_completion
set -a; . ./.env; set +a
.venv/bin/python scripts/qa_test_env.py        # seeds the *_test database, serves http://127.0.0.1:8300/
# ... test ...  then Ctrl+C: everything QA created is deleted again
```
It refuses to run unless the database name ends in `_test`. Do **not** run `pytest` while it is up.

Seeded data (fixture names are deliberately obvious):

| What | Details |
|---|---|
| Watched films | Fixture Feature One…Seven (`tt9000001`–`07`), Fixture TV Movie Watched (`tt9000934`, a *TV movie* = Film view) |
| Unwatched films | Fixture Feature Eight (`tt9000008`), Fixture TV Movie Unwatched (`tt9000935`) |
| Planned / Canceled | Fixture Feature Nine (its title is an HTML-injection string — must render as inert text), Fixture Feature Ten |
| TV (all watched) | Fixture Series One (series), Fixture Miniseries Two, Fixture Episode Three (episode) |
| Spoiler data | `tt9000001` has a documented death ("QA Spoiler Character") that must stay behind the reveal button; `tt9000003` is a checked page with none |
| Identity queue | one unresolved mention on Fixture Feature Two: "Pytest Queue Actor" (candidate `nm9000901`) |
| Blind review | start a QA set from the browser console: `startBlindReview({review_set: "qa-blind", anchors: ["tt9000001"]})` |

Environment T has only ~15 titles, so counts are tiny — it is for **behaviour**; Environment P is for **real numbers**.

---

## 3. Expected real-data facts (Environment P) to check against

(Verify with the UI and with read-only `curl`/`psql`; report any mismatch.)

- Media counts: **Films 2,574** (2,341 watched, 233 unwatched: 2,414 films, 134 TV movies, 24 videos, 2 short films);
  **TV 17** (8 series, 8 miniseries, 1 episode; all watched, 0 unwatched). `curl -s localhost:8100/api/media/counts`.
- Candidate pools (Films): unwatched **231** (233 minus *Gods Unknown*/Canceled and *Sugar Bandits*/Planned), watched
  **2,341**, all **2,572**; with "Include Planned/Canceled" they are 233 / 2,341 / 2,574. The page must explain 233→231 by
  naming the two titles and their TMDB status. TV view: watched 17, unwatched 0 (empty-state message), all 17.
- Default shortlist: 12 films; six preselected anchors **Camille, The African Queen, Night Creatures, A Clockwork Orange,
  Frida, Another Round** (Night Creatures labelled "lower coverage", the rest "rich data"). Cards read e.g. "14 of 17 stored
  feature components; 11 of 11 used in the similarity score"; the legend explains 17 (stored) vs 11 (scored).
- Characteristic search, Films → All: **time travel 59** (Showing 1–50 of 59 → Load more → 1–59 of 59, all distinct);
  Unwatched 35 / Watched 24. **Horror + protagonists survive: 0 confirmed matches, 0 documented non-matches, 430 unassessed
  endings** (Unwatched 58, Watched 372) reachable with Load more. Lombard screwball: 2 (both watched). TV view: all three
  presets ≈ 0 (horror: 5 unassessed).
- Identity queue: **8** corroborated cases were shown first; **Louise has since confirmed 10 cases** (Krabbe, Kosugi, Estevez,
  Auberjonois, Zellweger, Raekwon, Blades, Kelly, Gerard, Jasmin), so the queue now lists other cases and **"Your decisions"**
  lists them with Open film / Open actor page / Undo. `personal.identity_corrections` has **264 rows** — it must still be 264
  when you finish on Environment P.
- Blind reviews: Review 1 = `blind-2026-11` (18 items), Review 2 = `blind-2026-11-b` (16 items: *In a Lonely Place* 1950,
  *Maskerade* = the 1934 film listed as *Masquerade in Vienna*, *The Stuff* 1985). Both: no marks unless Louise has added some.
- Cinemorgue: 4 TV-series leads (Ally McBeal, Death Note, Nip/Tuck, The Fresh Prince) are listed under the TV view and are
  **not** linked.

---

## 4. Test plan

Record each step as PASS / FAIL / BLOCKED / NOT-APPLICABLE with evidence. Run every part in a headed browser. Where a step
needs a write, do it in Environment T.

### A. Page load, layout, global behaviour
1. Load `/` on P: no console errors, no failed requests; both banners visible; Films selected; counts line correct.
2. Reload with each hash: `#identity-queue`, `#blind-review`, `#blind-review-2` — each must auto-open its section and scroll to it.
   Then change the hash in the address bar **without** reloading: the two blind-review hashes are meant to re-open their review
   (a `hashchange` handler exists); `#identity-queue` is only read at page load, so typing it without reloading probably does not
   load the queue — confirm and report it as a defect or a UX note.
3. Narrow window (≈ 390 px) and a wide window: horizontal scrolling, overlapping text, clipped buttons, unreadable contrast.
4. Keyboard: Tab through the page; every control reachable and operable with Enter/Space; radios with arrow keys; visible focus.
5. Rapid interaction: double-click buttons, click Show recommendations repeatedly, switch Films/TV/pools quickly — no stuck
   "Loading…", no duplicate results, no console errors.
6. Server failure: stop the QA server mid-session (Environment T), click things — every failure must show an inline message
   with a way to retry; nothing may hang silently. Restart and retry.

### B. Media view (Films / TV)
1. Films default: shortlist contains only films; TV movies carry a "TV movie" badge; no series/miniseries/episodes anywhere
   (shortlist, recommendations, Find, discovery, counts).
2. TV: shortlist grouped **TV series / TV miniseries / TV episodes**; nothing preselected ("0 / 6 selected"); counts line
   switches to the TV breakdown with correct plurals; "Cinemorgue leads awaiting episode attachment (4)" appears (P) and
   disappears in Films.
3. Pick TV anchors → Show recommendations: Watched/All give TV-only results with type badges; **Unwatched** shows "No unwatched
   TV titles are in the catalog". Banner text says "TV titles".
4. Switching views clears old results and reloads the shortlist; an in-flight run must not repaint stale results.
5. An episode's page says its evidence belongs to the episode (not the series).

### C. Candidate pool + recommendations + explanations
1. Films → Unwatched → Show recommendations: 6 anchor blocks × 5 results; each result shows score, "n of 11 scored components",
   "Strongest reasons" with percentages that make sense, and sometimes "Strongest content reasons".
2. The pool explanation above each anchor names the excluded titles and statuses and states the arithmetic correctly for
   Unwatched / Watched / All, and with/without "Include Planned/Canceled".
3. Switch Watched/Unwatched/All: results re-run automatically; counts change; unwatched cards say "Not yet watched".
4. **Expand all details / Collapse all details** (above the results): opens/closes every ordinary detail section (all ranking
   reasons, component contributions & coverage, sources; anchor coverage & sources). Must cause **zero network requests**,
   must not rerun the recommendations, must not open any film page, and **must not reveal any death/ending detail**.
   Count sections before/after; verify the toolbar only appears when results exist.
5. Anchor limit: tick a 7th anchor → rejected with a message; "n / 6 selected" count correct; zero anchors → clear message.
6. Sanity-read at least 10 results for plausibility and note anything that looks like a bad match or a misleading explanation
   (e.g. a reason that does not actually apply).

### D. Find a film
1. Films scope: results are films only, each with a type label (Film / TV movie / Video / Short film).
2. "Whole catalog" scope: films and TV together, TV labelled; the on-page note says which scope ran.
3. Clicking any result opens its film panel **and scrolls it into view from wherever you were** (test from the top of the
   page); clicking it again does not create a duplicate panel.
4. Empty query, no-match query, very long query, quotes/angle brackets/`%` in the query — no errors, no markup injection.

### E. Characteristic search
1. Presets (Films → All/Unwatched/Watched, then TV): numbers as in section 3. The visible form must match the search that ran;
   changing the pool radio re-runs the same search; switching media view re-runs it.
2. **Paging**: "Showing 1–50 of N" and **Load more** on each capped list; titles stay distinct; the filters used by Load more
   are those of the search that produced the list even if you edit the form afterwards; a new search or a pool/media change
   resets to page 1; the three lists (confirmed matches / documented non-matches / endings not yet assessed) have separate
   totals and controls. Page all the way through the 430-title horror list.
3. Custom filters: person (e.g. type "Carole Lombard", Find, pick role), decade (`1930` valid; `30` rejected with a clear
   message), language (`en`), IMDb genre (comma-separated), subtype checkboxes, "protagonists survive". Combine them.
4. Spoiler gate: with "protagonists survive", the result cards must not name characters or say what happens.
5. Retry button after a forced server error.

### F. Film and actor panels, spoiler gating (use the film with a death in Environment T: `tt9000001`)
1. Open the film: **no** death/ending info visible. Click **Reveal death details**: shows counts + the event. The frozen
   feature-build line is shown separately.
2. A checked page with no deaths (`tt9000003`): after Reveal it says "No death information documented … does not mean nobody
   dies or that protagonists survive".
3. Real data (P): open *Young and Innocent*, *Diabolique* (1955), *#Alive*, *12 Angry Men* (1957) — same behaviour; *12 Angry Men*
   says no death information documented. Do **not** use any control that writes.
4. Open an actor panel (e.g. Jeroen Krabbé from "Your decisions"): bio years, character-level roles, "Show catalogued
   filmography", filters. Source labels present (IMDb / Wikidata / identity-review).
5. Open the same film/actor twice, then several different ones: panels stack newest-first, each scrolls into view, Close works.
6. Death information from observations/editors: open the editors (Environment T only) and cancel — nothing saved.

### G. Identity queue (writes → Environment T for steps 3–8)
1. P: load the queue (button, banner, `#identity-queue`). Read 5 cards: excerpts, candidate evidence (IMDb vs Wikidata vs
   "Cinemorgue actor page links this IMDb id"), plausibility reasons; "Your decisions (N)" lists Louise's confirmed ones.
2. P: from a "Your decisions" row (e.g. *Jumpin' Jack Flash* — Jeroen Krabbe): **Open film** → panel *Jumpin' Jack Flash (1986)*
   (`tt0091306`) in view; **Open actor page** → *Jeroen Krabbé (1944)* (`nm0469103`) in view; spoilers hidden. Verify no
   decision changed (`personal.identity_corrections` still 264).
3. T: Open film from the card — in view, "Opened … scrolled to it", spoilers hidden.
4. T: **Confirm** → "Your decision: confirmed…" + "Reconciled …" with claim/event changes; open film/actor views refresh;
   Open actor page now appears; reload — the case leaves the queue but appears in "Your decisions".
5. T: **Undo** (card and decisions row) → decision withdrawn, film reconciled, case returns to the queue.
6. T: **Defer** with a note; then Confirm over it (becomes an edit); then **Look up** `nm0000001` → shows a person → Confirm.
   A malformed id (`xyz`) is refused with a message and writes nothing.
7. T: force a reconcile failure (DevTools → block `*/reconcile`) → the card says "decision was saved, but reconciling failed"
   with **Retry reconciliation**; unblock and retry.
8. T: force an Open film failure (block `*/api/title/*`) → inline "Could not open…" next to the button and an error in the panel.

### H. Blind ranking review (writes → Environment T with `qa-blind`)
1. P (look, don't click marks): both reviews load; 3 anchors; ≥5 titles each; **no** ranks/scores/reasons/"surfaced by"
   anywhere in the visible text, DOM, attributes, or the JSON from `GET /api/review/blind`; **Reveal** buttons disabled; progress
   "0 of N marked" (unless Louise has marked some).
2. T: `startBlindReview({review_set:"qa-blind", anchors:["tt9000001"]})`; mark titles one by one; change your mind on one;
   progress updates; reload and re-open — marks persist.
3. T: Reveal is refused until every title is marked; after revealing: surfacing ranking ("live only / content-focused only /
   both"), live reasons, content evidence (*missing* vs *0.00 (no overlap)*), labels locked (buttons disabled), outcomes
   table appears. Reload — still revealed with the same text.
4. T: a title that fails the minimum-evidence rule says "not eligible — …".
5. Review 1 and Review 2 are independent: marking in one never changes the other's progress (use two QA sets).
6. Try to cheat the blindness from the UI/DevTools without calling reveal (inspect DOM, network, JS state `BR`): report any leak.

### I. Add a watch entry, reactions, other editors (Environment T only)
1. Add a watch entry: invalid input (`not-a-tconst`) → clear message; valid tconst → preview first, nothing saved until
   confirm; confirm → saved; a rewatch is recorded as a new session. 
2. Reactions on a watched film: choose, change, clear; note field; unwatched film shows the "not yet watched" state instead.
3. Manual death/survival observation editor and the character/ending editor: required-field validation, save, edit, undo.

### J. Watched-cohort progress panel
Load it (P, read-only): numbers consistent with the media view (Films vs TV watched totals), no errors, readable.

### K. Security / robustness
1. Environment T: Fixture Feature Nine's title is an HTML injection string — check it renders as text everywhere it can
   appear (recommendation pool note, shortlist, Find, discovery, panels, blind review, identity queue).
2. Hit the API directly with odd input (negative `offset`, `limit=0`, unknown `media`, unknown `status`, unknown tconst) →
   clean 4xx with a message, never a 500 stack trace.
3. Timing: note any action slower than ~3 s (queue load, recommendations for 6 anchors, discovery load).

### L. Data-consistency spot checks (read-only)
Cross-check UI numbers against `curl` of the matching `/api/...` endpoint, and a few against `psql "$FILM_COMPLETION_PG_DATABASE_URL"`
(read-only `SELECT`s only): media counts, pool sizes, discovery totals, "Your decisions" count, a few titles' type/year/director.
IMDb-canonical fields must never be overridden by TMDB/Wikidata; supplemental data must always carry its source label.

---

## 5. What we know is **not** well tested — please push on these

These areas have little or no real-browser coverage; spend extra time here and say honestly what you could not test:

1. **Real browsers other than headless Chromium** (Safari, Firefox, Chrome headed) — the reported dead button is the evidence.
2. **Smooth-scroll panels** (`scrollIntoView`) behaviour with long pages, in different browsers, with reduced-motion on.
3. **Accessibility**: keyboard use, screen-reader labels on radio groups/buttons, colour contrast, focus after dynamic updates.
4. **Mobile / narrow layouts.**
5. **Network failure and slow-network behaviour** on every fetch path; retry UX.
6. **Concurrency / rapid clicking** across recommendation runs, pool switches, media switches, Load more, label clicks.
7. **Write flows end-to-end**: watch-entry confirm, reactions, observation/character editors, identity "Correct" with import of a
   person not yet in the catalog (needs the pinned IMDb snapshot — may be BLOCKED in T; say so).
8. **Long-session state**: leave the page open, do 20+ mixed actions; look for memory growth, stale panels, state leaking
   between Films/TV or between the two blind reviews.
9. **Content quality**: are recommendations/explanations sensible to a human? Misleading wording? Jargon a non-technical user
   cannot follow? Confusing empty states? (e.g. "n of 11", "stored vs scored", "unassessed endings", "minimum evidence rule").
10. **Print/zoom**: 200 % browser zoom; very long titles; non-Latin titles.
11. **Cross-section interactions**: opening a film while recommendations are re-running; confirming an identity while the same
    film/actor panel is open; switching media view while a blind review or a discovery list is open.
12. **API contract**: every endpoint listed by `curl -s localhost:8100/openapi.json` — happy path and bad input.

---

## 6. Deliverables

Write these files **in the repo** (create the folder): `docs/qa/` — and commit nothing else; do not edit application code.

1. `docs/qa/QA_REPORT.md` — executive summary (what works, what is broken, what is confusing), a results table for every plan
   step (A1…L), environments and browsers used, and what you could not test and why.
2. `docs/qa/BUGS.md` — one entry per defect: ID, severity (P0 blocker / P1 major / P2 minor / P3 cosmetic), section, exact
   reproduction steps, expected vs actual, environment (P or T) and browser/version, console/network evidence, screenshot
   or recording filename, suspected cause if you can tell, and whether it is a regression of something that was
   supposed to be fixed.
3. `docs/qa/BUTTON_CENSUS.md` — the table from section 0 (every button, its section, tested environment, outcome).
4. `docs/qa/UX_NOTES.md` — usability and wording problems, with suggestions (these are opinions, not defects).
5. `docs/qa/evidence/` — screenshots / short recordings referenced by name from the other files.
6. A final message that gives: the verdict on the dead button (reproduced? cause? fix suggestion), the top five defects, and
   the checklist of anything that still needs human (Louise) judgement.

## 7. Rules of engagement (non-negotiable)

- **Environment P is read-only** (section 2). If you accidentally write there, stop and report exactly what you did.
- Never read, print or infer which ranking surfaced a blind-review title on the real sets; never open
  `docs/RANKING_CONTENT_COMPARISON.md`.
- Do not change application code, migrations, scoring, the feature build, or any real data. Do not push to any remote.
  Cinemorgue imports, "Batch 13" and unwatched imports are paused — do not start them.
- If something looks like a data-corruption risk, stop and report it first.
- Be honest: mark steps BLOCKED/NOT-TESTED rather than guessing. Distinguish *observed* from *inferred*.
- When finished, stop the QA environment with Ctrl+C so it cleans up, then confirm the cleanup message printed "Clean."

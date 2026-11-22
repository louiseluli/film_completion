# Bugs

## BUG-001 - Identity decision count differs from the documented invariant

- **ID:** BUG-001
- **Severity:** P1 major
- **Section:** Identity queue / data consistency
- **Environment:** P / integrated headed Chromium
- **Exact reproduction:** 1. Open http://127.0.0.1:8100/. 2. Click **Load identity queue**. 3. Read the "Your decisions" heading.
- **Expected:** Louise's confirmed decisions are represented in the UI consistently with `personal.identity_corrections` remaining 264 rows.
- **Actual:** The live UI heading showed "Your decisions (newest 100 of 229)", and the page's unresolved count was 1197. Louise's brief says 264 correction rows and 10 named confirmed cases.
- **Evidence:** P identity-load DOM snapshot; read-only P queue load.
- **Console/network evidence:** None observed in the browser DOM for this mismatch. No P write was performed.
- **Screenshot/recording:** None specific.
- **Suspected cause:** Data/UI count drift, or a stale live database snapshot versus the brief.
- **Regression:** Unknown; requires SQL read-only cross-check against `$FILM_COMPLETION_PG_DATABASE_URL`.

## Candidate issue - "Reveal reasons" normal Playwright click timeout

- **ID:** CAND-001
- **Severity:** P2 minor / needs replay
- **Section:** Blind ranking review
- **Environment:** T / integrated Chromium
- **Exact reproduction:** Start `qa-blind`, mark every title, then attempt to click **Reveal reasons and rankings** with normal Playwright `locator.click()`.
- **Expected:** Button responds promptly after the final mark.
- **Actual:** Normal browser automation's click waited for visible/stable and timed out; invoking the button's `.click()` DOM method revealed the results successfully.
- **Console/network evidence:** No console error was captured. This may be layout/smooth-scroll instability rather than a user-visible dead button.
- **Suspected cause:** Long-page layout or smooth-scroll settling made the element unstable during click automation.
- **Regression:** Unknown.

No P0 reproducible dead button or spoiler-blinding defect was found.

---

# Resolution notes (2026-11-23, executor)

## BUG-001 — resolved: not missing data, a labelling problem (fixed)
Read-only, against the database the pilot serves (`film_completion_v2`):

| Count | Value | What it counts |
|---|---|---|
| `personal.identity_corrections` rows | **264** | the append-only **ledger**: every create, edit and undo is a row; nothing is deleted |
| …of which superseded earlier versions | 34 | a row replaced by a later edit/undo |
| …of which undo markers | 1 | |
| **Standing decisions** (what the API reports as `total`) | **229** | one per (mentioned name, film) pair: **211 confirmed + 18 deferred** |
| Rows shown in "Your decisions" | 100 | the display limit |
| Unresolved mentions in the queue | 1,197 | 1,207 before Louise's 10 confirmations; each confirmed mention leaves the unresolved list when its film is reconciled |

**264 = 229 standing + 34 superseded + 1 undo marker.** An independent recount straight from the ledger (not using the app's
code) produced the same 229 pairs as the API. All 10 of Louise's confirmations are present with the right film and person:
Krabbe→`nm0469103` (*Jumpin' Jack Flash*), Kosugi→`nm0467563`, Estevez→`nm0002066`, Auberjonois→`nm0041281`,
Zellweger→`nm0000250`, Raekwon→`nm0706095`, Blades→`nm0001952`, Kelly→`nm7610492`, Gerard→`nm0313955`, Jasmin→`nm0419220`.
No decision is missing and nothing drifted; the "264 invariant" was a count of ledger rows, not of decisions.
**UI fix:** the heading now reads "Your decisions (showing the newest 100 of 229)", a note explains the 229 vs 264
difference, and **Show all 229** lists them all. (`GET /api/identity-review/decisions` now also returns the ledger breakdown.)

## CAND-001 (Reveal) and the Find → Search timeout — not reproduced with ordinary clicks; causes found and fixed
Replayed on the disposable instance with ordinary pointer clicks (Playwright's full actionability checks), in 1280×800 and
800×500 windows: **Reveal and Search both clicked normally**. I sampled the buttons' position every animation frame for 90
frames (one distinct position — nothing moving), checked `document.elementFromPoint` at their centres (the button itself —
nothing covering them), and counted DOM mutations while idle (0). Keyboard activation also works: Enter and Space on Search,
Enter inside the text box, Enter on Reveal, and marking by Space/Enter.
What the log fragment in the QA run actually shows is Playwright waiting on "visible, enabled and stable" — in my reproduction
that exact wait is what a **disabled** button produces ("element is not enabled", retried until timeout). **Reveal is disabled
by design until every title of the anchor is marked, and the page gave no explanation** — to a person that is
indistinguishable from "the button doesn't click". The Search timeout I could not reproduce and cannot explain from the page
(Chromium headless is clean); a paused animation-frame loop in an occluded embedded browser would produce exactly this
"never stable" symptom while a direct `element.click()` still works, but that is **unconfirmed**.
Fixes made because they are real defects found along the way:
- A disabled Reveal now says why: "Greyed out on purpose: mark all N titles above (k left) to enable it."; locked labels say
  "(locked after reveal)"; label buttons expose `aria-pressed`; the progress line is a polite live region.
- Keyboard focus is no longer thrown to `<body>` when a mark re-renders the review: it stays on the button just used; after
  Reveal it lands on the status line.
- A 40 px layout jump at page load (the media-count line filling in) is gone (layout shift 0.014 → 0); the decisions list is
  loaded below the queue cases so it can never push a case down while the cursor is on it.

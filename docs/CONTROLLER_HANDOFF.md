# Film Completion — Controller Handoff & Project Log

This file is the primary continuity mechanism for the dual-LLM audit
workflow on this project. It must be readable and actionable by a brand
new conversation with no access to prior chat history.

Last updated: 2026-08-10 23:14 -03, after the initial controller-handoff
commit (`959e04d`) and this post-commit Git-state synchronization.

**Document structure:** §§3, 4, 6, 8, 9, and 10 are the **mutable
current-state capsule** — updated in place whenever the state they
describe changes. §12 is the **append-only historical log** — its
existing entries are never rewritten; new state changes get a new entry
appended instead.

---

## 0. How to restart safely

A new controller/investigator conversation must:

1. Read this file **first**, in full.
2. Treat its LOCKED sections (§2) as authoritative until live verification
   says otherwise.
3. Verify, read-only, before authorizing any mutation:
   - `git rev-parse HEAD`
   - `git status --short` (repo root and `data/`)
   - production DB critical counts (§4)
   - `lsof data/film_completion.db*`
4. Never infer production state solely from an old chat transcript.
5. Read the most recent entries in the append-only controller log (§12).
6. Continue only from **§9 Next authorized work**, or obtain a new
   controller decision.
7. If live state differs from what this file records: **STOP**, report the
   discrepancy, do not silently normalize it or assume the file is stale.
8. Scratchpad reports (session-local temp directories) are supporting
   evidence, not the primary continuity mechanism — they may not exist in
   a future session. This file must be self-sufficient without them.

**Sample instruction to open a new conversation with:**

> "We are continuing Film Completion. Read `docs/CONTROLLER_HANDOFF.md`
> first. You are the controller/reviewer. Reconcile the handoff against
> current Git/DB state, then continue only from the listed next work."

---

## 1. Roles and workflow

**Controller / reviewer:** ChatGPT (or whichever LLM is relaying/reviewing
in a given session). Scopes batches, reviews evidence, authorizes commits
and production mutation.

**Investigator / executor:** the LLM/environment with direct repository,
database, runtime, and browser access (Claude Code in this project).
Inspects, implements, runs, and returns complete evidence.

**Workflow loop:**

```
controller scopes batch
  → investigator inspects / implements / runs
  → investigator returns complete evidence
  → controller reviews / challenges
  → controller authorizes commit or production mutation
```

**Standing rules:**

- Use the project scratchpad for temporary files, never bare `/tmp`.
- No amend / force-push / squash / rebase unless the controller explicitly
  requests it.
- Working units of work get atomic, separately reviewed commits.
- Production mutation requires explicit controller authorization —
  including a stated retry policy (e.g. "the ONE authorized retry").
- Read-only means an actual `mode=ro` SQLite connection where practical,
  not just "I won't write anything."
- Production-mutation preflights must include **both** a named-process
  scan **and** a DB-handle scan (`lsof` or equivalent) — added after the
  R3-2C stale-reader incident (§7.E) proved name-only scanning misses
  generic SQLite clients.
- Every fix gets a regression test that fails pre-fix and passes post-fix.
- Destructive/production-affecting actions require explicit confirmation
  before execution, not after.
- A batch is not considered fully closed until `docs/CONTROLLER_HANDOFF.md`
  has been reviewed for whether it needs updating (see the closure rule at
  the end of §12).

**Evidence labels used in reviews** — every claim in a report or in this
file should be traceable to one of these:

| Label | Meaning |
|---|---|
| `STATIC CONFIRMED` | directly established from static artifact/source content |
| `CODE CONFIRMED` | established from inspected repository implementation |
| `LIVE DATA CONFIRMED` | established from read-only/current production DB data |
| `RUNTIME CONFIRMED` | established by actual runtime/API execution |
| `INFERENCE` | reasoned conclusion from confirmed evidence |
| `PROPOSAL` | suggested future design/work, not implemented fact |

A restart must never silently present an `INFERENCE` or `PROPOSAL` as
confirmed implementation/data state.

---

## 2. Product and data semantics — LOCKED

Preserve these until a controller explicitly changes them.

**Product:** a personal movie intelligence / discovery / filmography
completion app.

**Source authority hierarchy:** IMDb canonical > TMDB secondary >
Wikidata/other enrichment. Lower-priority sources enrich but never
silently overwrite canonical facts.

**Genre provenance (three-layer model):**

| Table | Contents |
|---|---|
| `titles.genres` | raw/source-native IMDb only |
| `title_enrichment.tmdb_genres` | raw/source-native TMDB JSON names |
| `title_wikidata_genres` | raw Wikidata QID + label |
| `title_genres` | normalized, rebuildable, **effective** product-facing facet set |

IMDb source-native aliases stay source-native in `titles.genres` (e.g.
`Sci-Fi` stays `Sci-Fi`). The normalized effective facet (`Science
Fiction`) only ever lives in `title_genres`. Wikidata genres are promoted
to `title_genres` **only** when their QID has an explicit
`genre_mapping(source='wikidata')` crosswalk entry — unmapped concepts stay
visible in `title_wikidata_genres` but are not promoted.

**Credits:**

- `principals` — canonical IMDb credits only.
- `title_supplemental_credits` — provenance-separated supplemental credits
  (e.g. TMDB-derived).
- `effective_principals` — read-time union where canonical wins.

**Watched semantics:**

- SQLite `titles.isWatched` is authoritative at runtime.
- Watched means "seen historically." It does **not** mean "liked."
- Unwatched means "unobserved / unlabeled." It is **not** a negative
  preference label.
- The watched CSV (`data/Watched-*.csv`) is a derived mirror / explicit
  restore source, not the runtime authority.
- No personal star-rating feature exists. No IMDb "Date Rated" behavioral
  inference. No "Created as watch-date" inference. No guessed
  `watched_at`. No rewatch requirement. External ratings (IMDb/TMDB) are
  movie attributes, not personal signals.

**ML / recommendation semantics:**

- Do not treat unwatched as negative — it is unlabeled, not a preference
  signal (see watched semantics above).
- Do not claim calibrated preference probabilities/scores without
  validation.
- Prefer explanatory similarity/reasons over pseudo-calibrated "% match"
  presentation.
- External IMDb/TMDB ratings are title attributes, not personal-preference
  signals.
- Tags/notes are user observations but are not currently validated ML
  preference signals.
- Any future favorite/watchlist-style signal requires evaluation before
  it is used in a model.

**Current genre-feature contract (as implemented, verify before assuming
otherwise):** `pipeline/build_features.py` intentionally consumes
**canonical** `titles.genres` for its IMDb genre component — it does
**not** currently consume the **effective** `title_genres` table produced
by R3-2B/R3-2C. Changing that contract is an R4 design decision requiring
explicit analysis and controller sign-off, not something a restarted
investigator should silently "fix" by pointing it at `title_genres`.

---

## 3. Current Git state

Verified read-only at last synchronization (2026-08-10 23:14 -03):

```
HEAD: 959e04d57d21ed3f45318963cdc615f3a217e18a
Subject: docs: add controller handoff and project state log
Working tree: clean
data/ status: clean
Ahead of origin/main: 7 commits, 0 behind
No push performed in any repair batch to date.
```

Frozen/current commit chain (newest first):

| Commit | Subject |
|---|---|
| `959e04d` | docs: add controller handoff and project state log |
| `9be79cb` | fix: normalize IMDb null genres in provenance repair |
| `aac4813` | fix: preserve genre provenance and effective facets |
| `7a8846b` | fix: preserve provenance for supplemental filmography credits |
| `173f785` | fix: make watched CSV a safe database mirror |
| `fb6341c` | fix: make database rebuilds preserve live user state safely |
| `fcb6dcc` | data: mark Street Kings (tt0421073) as watched |

**Self-reference note:** this file is itself tracked in Git, so its own
commits will always advance HEAD by one. Always verify with
`git rev-parse HEAD`. If the only difference between that live HEAD and
the SHA recorded above is the most recent docs-only handoff-sync commit
*and* the working tree is clean, reconcile that normally — it is not
production drift, and does not warrant a STOP under §0.7. This leniency
applies **only** to handoff-only synchronization commits; any other
unexplained difference (a source, test, `data/`, or non-handoff commit)
must still be treated as a discrepancy and reported per §0.7.

---

## 4. Current production DB state

Verified read-only at closure time (2026-08-10 22:51 -03), `data/film_completion.db`:

| Metric | Value |
|---|---|
| `schema_version` | 6 |
| `titles` | 12,295,320 |
| `principals` | 97,854,624 |
| `title_supplemental_credits` | 203 |
| `genre_mapping` | 693 (imdb=28, tmdb=30, wikidata=635) |
| `title_genres` | 19,128,215 |
| `title_enrichment` | 2,380 |
| `title_wikidata_genres` | 6,710 |
| `titles WHERE isWatched=1` | 2,347 |
| `user_tags` | 0 |
| `user_notes` | 1 |
| `title_features` | 1,636,327 |
| `movie_search_index` | 2,356 |
| `person_enrichment WHERE filmography_completed=1` | 7 |
| `tt31828554.genres` | `NULL` (confirmed SQL NULL) |

Row counts verified live, read-only, at the timestamp above — not assumed
from an earlier report.

**Application migration marker:** the `schema_version` table's
`MAX(version)` (= 6 above) is the authoritative application migration
version. Do **not** rely on `PRAGMA user_version` — during R3-2C
verification it was observed as `0` while `schema_version` correctly
reported `6`. `PRAGMA user_version=0` is expected/inert here, not a sign
of migration failure or corruption; a restarted controller should verify
the `schema_version` table, not `PRAGMA user_version`.

SQLite health: final post-checkpoint `PRAGMA quick_check` = `ok`. WAL:
successfully checkpointed and truncated to 0 bytes during R3-2C closure.

**Server:** OFF. **Wikidata long-running batch:** PAUSED.

---

## 5. Frozen completed repairs

| Batch | Summary | Commit |
|---|---|---|
| R1 | Safe rebuild / user-state lifecycle (production rebuilds preserve live user state; cooperative `db_lifecycle` flock-based locking introduced) | `fb6341c` |
| R2 | SQLite `isWatched` established as runtime authority; watched CSV made a safe mirror | `173f785` |
| R3-1 | Supplemental filmography-credit provenance architecture | `7a8846b` |
| R3-1B | Live-incident recovery (7 accidental supplemental-credit rows from an accidental live person POST, incident B — a separate, unrelated stray-reload incident A prematurely applied migration v6) + ordering determinism and TOCTOU gates in the credit-provenance repair design | `7a8846b` |
| R3-1C | Production repair: 203 legacy TMDB-derived rows moved from `principals` into `title_supplemental_credits` | (repair only, no separate commit) |
| R3-2B | Genre provenance / effective-facet architecture (`pipeline/genre_facets.py`, three-layer model) | `aac4813` |
| R3-2B.1 | Hotfix: IMDb `\N` null-genre sentinel not normalized to `None` in the repair script's own raw reader | `9be79cb` |
| R3-2C | Production genre repair. Attempt #1 failed safely on the `\N` bug and rolled back cleanly. Attempt #2 (the one authorized retry) succeeded: 998/998 canonical restoration, 2380/2380 enriched effective-facet equality, post-classification `EXACT_RAW=2380 / repairable=0` | (repair only, code frozen at `9be79cb`) |
| R3-2C closure | Two evidence gaps closed (DB watched-count authority, 5000-title canonical-only deterministic sample); superseded R3-1C full backup retired; full GET-only runtime smoke suite passed | (no code change) |

Do not rewrite these histories — append corrections as new log entries
instead (§12).

---

## 6. Current backup/recovery state

**R3-1C:** full SQLite backup **retired** after R3-2C approval (superseded
by the R3-2C backup, which already contains the R3-1C credits repair).
Small audit/provenance artifacts retained (`apply_output.txt`,
`backup_output.txt`, `dry_run_output.txt`,
`idempotence_dry_run_output.txt`, `legacy_principals_candidates.jsonl`,
`post_state.json`, `pre_state.json`, `repair_manifest.json`,
`retired_full_backup_manifest.json`).

**R3-2C:** full pre-R3-2C SQLite backup **retained** — this is the
current primary full rollback snapshot.

```
size: 36,904,292,352 bytes (~34.4 GiB)
```

This backup is not merely present — it was re-opened and re-verified
(`PRAGMA quick_check = ok`) immediately before the successful R3-2C retry
`--apply`, i.e. it was confirmed to be a valid, restorable rollback
snapshot at the point it mattered, not just copied and left untested.

All R3-2C candidate exports, incident manifest, retry manifest, closure
reports, and step evidence retained alongside it.

**Disk state after retiring the R3-1C full snapshot** (as of 2026-08-10
22:51 -03; label with this timestamp, do not assume it holds indefinitely):

```
~67 GiB available, 93% filesystem capacity
```

---

## 7. Known incidents and deviations

Recorded neutrally; not erased when resolved.

| ID | Incident | Resolution |
|---|---|---|
| A | R3-1 stray reloading uvicorn process applied migration v6 before authorization | Resolved; v6 accepted and frozen |
| B | Accidental live Kazuo Hasegawa person POST inserted 7 supplemental-credit rows | Narrowly reverted; production baseline restored before the legitimate R3-1 repair |
| C | R3-1C used a temporary bare-`/tmp` helper (`/tmp/r3_1c_backup.py`) | Removed before apply; no integrity impact |
| D | First R3-2C `--apply` failed on IMDb's literal `\N` genre sentinel not being normalized | Full transaction rolled back cleanly; led to the `9be79cb` hotfix |
| E | R3-2C retry: a stale diagnostic process (PID 62493, parent 62491) — a pre-existing generic `SELECT`/`COUNT`-only Python/SQLite connection that had run >24h, traced to an earlier harness diagnostic task orphaned across a context-compaction boundary — held open DB/WAL/SHM handles and blocked the WAL checkpoint. Missed by named-process-only preflight scanning. | Identity-verified, then terminated with `SIGTERM` only; parent exited naturally; no production data changed; checkpoint and `quick_check` succeeded afterward. Directly motivated the "DB-handle scan in addition to named-process scan" rule in §1 |
| F | R3-2C diagnostic query mistakes: (1) TMDB compound-mapping lookup used `source_id` instead of `source_label`; (2) a Step-19 global-verification fallback query referenced a nonexistent `genre` column | Both were read-only `SELECT`s against a read-only connection, corrected in place, no production impact |
| G | R3-2C final-closure recommendation smoke test used a bare `/tmp/rec_smoke_out.txt` file instead of the project scratchpad, violating the no-bare-`/tmp` operational discipline | File was removed immediately after use; it was only a temporary HTTP-response body, no DB/repo integrity impact. **This item was missing from the original R3-2C closure report and is recorded here as the durable audit correction.** |

---

## 8. Current technical debt — prioritized

### P0 / NEXT — Feature-store freshness and reproducibility

`title_features` currently has 1,636,327 rows and is known **stale**
relative to the repaired genre state (it predates the R3-2C canonical
genre restoration). Do **not** rebuild blindly. The first batch should
diagnose, read-only:

- `feature_metadata` freshness contract
- current stored component dimensions vs. current builder dimensions
- exact input/source dependencies
- rebuild determinism
- ability to build atomically and recover safely
- disk/runtime requirements
- how downstream recommenders/taste clusters consume each component

Historical evidence (reverify, do not assume still true): stored genre
dimension was 28 while a later builder version used 69.

### P1 — watch2vec redesign / ablation

Historical finding: `watch2vec` is not a learned watch-behavior embedding
— it is genre co-occurrence + TruncatedSVD. Historical diagnostics found
an arbitrary `LIMIT 20000`, large zero-fallback coverage, and many watched
titles excluded. Do not merely raise the limit — ablate, rename, or
redesign after fresh diagnostics. Keep this separate from the basic
feature-store rebuild so each change is independently measurable.

### P1 — taste-cluster validity

Historical component-dimension assumptions did not match live stored
vectors; padding/truncation made clusters experimentally invalid.
Reverify current state, then design normalization/weights/dimensionality
reduction/cluster validation — do not simply regenerate the old clusters.

### P1 — recommendation-quality semantics

After the feature store is trustworthy: revisit "Because you watched…"
anchor selection, component weighting/normalization, explanatory
similarity vs. pseudo-calibrated percentages, candidate quality, horizon
expansion, same-vibe, hidden-gems, cluster utility, and whether tags/notes
ever become useful signals. Never treat unwatched as a negative label
(§2).

### P1 — Wikidata batch performance

The long-running Wikidata person-enrichment batch remains **paused**.
Before resuming: audit batching strategy, timeouts, resume/resumability
logic, caching, parallelism/rate limits, remaining population, and
expected ETA.

### P2 — maintenance hardening

- Mutation preflights should scan actual DB handles (`lsof`-style), not
  just process names (§1, §7.E).
- R1's lifecycle lock (`db_lifecycle.py`) is cooperative — it coordinates
  participating Film Completion scripts but cannot stop an arbitrary
  external SQLite client from opening the file directly.
- `build_database`'s all-canonical-tables-present fast path does not
  independently self-heal an independently missing/stale derived
  `title_genres` object.

### P2 — structural cleanup (later)

Migration-ownership consolidation, schema-version completeness,
`persons_fts` rebuild/self-healing safety, README/API documentation
freshness, large `server.py`/`TitleDetail` component decomposition,
UI/product naming cleanup. Do not let these distract from feature
correctness first.

---

## 9. Next authorized work

```
NEXT BATCH:      R4-1 — Feature Store / ML Forensic Diagnostic
STATUS:          NOT YET EXECUTED
DEFAULT MODE:    READ ONLY / diagnostic first
```

Goals:

1. Establish the exact current feature-store schema and metadata.
2. Remeasure component dimensions and coverage.
3. Identify every feature writer and reader in the codebase.
4. Quantify the stale-genre-component impact after R3-2C.
5. Inspect watch2vec/taste-cluster dependencies without changing them.
6. Benchmark rebuild cost, disk, and WAL strategy.
7. Design a safe rebuild and validation plan.
8. Return to the controller **before** any production feature mutation.

No `build_features --force` yet. No taste-cluster rebuild. No Wikidata
resume. Server not needed unless a controller later authorizes a
read-only smoke test.

---

## 10. Things that are NOT authorized

Unless a future controller order explicitly authorizes it, do **not**:

- run any genre-repair `--apply`
- run any supplemental-credit-repair `--apply`
- run `build_features --force`
- rebuild taste clusters
- rebuild watch2vec
- resume the Wikidata batch
- run `build_database --force`
- manually `UPDATE` any canonical DB table
- manually regenerate `title_genres` outside the established repair/rebuild path
- push to any remote
- delete any retained backup
- leave the server running unattended

---

## 11. Restart verification checklist

```
[ ] read this file in full
[ ] git HEAD verified against §3
[ ] git tree clean / any differences explained
[ ] production DB path verified
[ ] schema_version verified against §4
[ ] critical row counts spot-checked against §4
[ ] lsof data/film_completion.db* checked — no unexpected handles
[ ] no unexpected server/writer process running
[ ] backup state checked (§6) before any destructive work
[ ] latest §12 controller-log entry read
[ ] next work matches §9's current authorization
[ ] no mutation attempted before controller approval
```

---

## 12. Append-only controller log

Entries are **append-only** — never edit a historical entry because the
current state later changed; add a new entry instead. This is a
decision/execution log, not a raw terminal transcript.

### R1 — Safe rebuild / user-state lifecycle
Controller verdict: approved. Commit: `fb6341c`. Introduced
`db_lifecycle.py` cooperative flock locking so production rebuilds
preserve live user state (watched, tags, notes) instead of clobbering it.

### R2 — Watched authority + CSV mirror
Controller verdict: approved. Commit: `173f785`. Established SQLite
`titles.isWatched` as the runtime authority; made the watched CSV a safe,
non-authoritative mirror.

### R3-1B — Supplemental credit provenance + live incident
Controller verdict: approved after live-incident remediation. Commit:
`7a8846b`. Two separate, unrelated incidents preceded authorization: a
stray reloading uvicorn process had applied migration v6 prematurely
(incident A), and — separately — a person-detail POST had accidentally
inserted 7 supplemental-credit rows for Kazuo Hasegawa and set its
`filmography_completed` flag (incident B). Both were reverted/resolved
before the batch was authorized. The batch itself established
provenance-separated supplemental credits, `effective_principals`
(read-time union, canonical wins), a read-only GET filmography path,
deterministic repair-classification ordering, and TOCTOU gates in the
production-recovery architecture. (The compound/multimap crosswalk P0
belongs to R3-2B, not this batch — see below.)

### R3-1C — Production supplemental-credits repair
Controller verdict: approved and executed. 203 legacy TMDB-derived rows
moved from `principals` into `title_supplemental_credits`, restoring
`principals` to canonical-IMDb-only. Full 34.4 GiB pre-repair backup
taken (later retired at R3-2C closure, see §6/§7.E history). A temporary
bare-`/tmp` helper script was used and removed (incident C).

### R3-2A — Genre-provenance diagnostic (no implementation)
Controller verdict: diagnostic accepted. Confirmed the same class of
provenance contamination existed in `titles.genres` (IMDb canonical mixed
with TMDB/Wikidata-derived genres) as had been found and fixed for
credits in R3-1. No code changed this batch.

### R3-2B — Genre-provenance architecture
Controller verdict: approved after 3 review gates. Commit: `aac4813`.
Introduced the three-layer genre model (§2), `pipeline/genre_facets.py`,
fixed enrichment write paths, `title_genres` as a derived/rebuildable
effective-facet table, and `repair_genre_provenance.py`. Gate fixes
included a `dict`→multimap crosswalk bug (P0), a watched/candidate
"split semantics" bug in the recommender, and reverting an over-broad
`apply_migrations()` call from `build_database.py`.

### R3-2B.1 — IMDb `\N` null-genre hotfix
Controller verdict: approved. Commit: `9be79cb`. Fixed
`_stream_raw_genres_for_tconsts()` to normalize IMDb's `\N` sentinel to
`None`, matching `build_database.py`'s existing convention — root cause
of the R3-2C attempt #1 failure (incident D).

### R3-2C attempt #1 — Production genre repair (failed safely)
Controller verdict: n/a (failure, not a decision point). `--apply` failed
with `malformed JSON` inside `rebuild_title_genres()` due to incident D.
Transaction rolled back cleanly and completely; verified via an identical
post-failure dry-run. Led directly to the R3-2B.1 hotfix.

### R3-2C retry (attempt #2) + stale-process cleanup
Controller verdict: approved. `--apply` succeeded: 998/998 canonical
restoration, `tt31828554.genres` confirmed `NULL`, post-classification
`EXACT_RAW=2380/repairable=0`, `genre_mapping=693`,
`title_genres=19,128,215`, 2380/2380 enriched effective-facet equality.
Mid-verification, discovered and resolved the stale-reader incident
(incident E) and two read-only diagnostic-query mistakes (incident F).
WAL checkpoint completed (`busy=0`, WAL truncated to 0 bytes), final
`quick_check` = `ok`. No code changes, no commit, no push this batch.

Repair-plan fingerprints (SHA-256 over the candidate population, compact
high-value audit evidence):
```
Approved pre-apply fingerprint (used for the successful retry):
  9151eb071c40303e6f8db699950e5f47dcecb31d7787122c88d4fa6c6cfaaad7
Successful post-repair fingerprint (confirms the repair took effect):
  bc963f8433f9f995d4668ab1097f84867d9314a47d446ac91295e845d9df2423
Retired fingerprint (attempt #1, pre-hotfix — must never be used as an
approved production-plan fingerprint again):
  9989d7dbd5f39fc59a6076e303397ef1a46e8759b3d87665fa92a9c3f003b258
```

### R3-2C final closure
Controller verdict: approved. Closed two evidence gaps (DB
`isWatched`-count authority check; 5000-title canonical-only deterministic
sample, 5000/5000 exact matches). Retired the superseded R3-1C full
backup (exact-path deletion only, manifest written first) — freed ~34
GiB, disk went from 33 GiB to 67 GiB available. Ran a full GET-only
runtime smoke suite (title detail, alias normalization, Discover
genre-filter A–D cases, recommendations availability, person filmography,
watched status) — all passed, server stopped afterward, production state
unchanged. One deviation surfaced afterward and recorded as incident G
(bare `/tmp/rec_smoke_out.txt` during the recommendation smoke).

### Continuity/restart-safety batch
Controller verdict: approved for finalization and commit. Documentation-
only. Created `docs/CONTROLLER_HANDOFF.md` as the repository-tracked
continuity mechanism (top half = mutable current-state capsule, this
section = append-only historical log). Corrected several
historical/cross-reference inaccuracies in the draft before commit: R3-1B
incident causality (A and B were separate, unrelated incidents), removed
an incorrect "compound P0" attribution from R3-1B (it belongs to R3-2B),
fixed broken `§10.E` cross-references to `§7.E`, added the evidence-label
taxonomy (§1), added locked ML/recommendation semantics and the current
`build_features.py` canonical-vs-effective genre contract (§2), clarified
`schema_version` vs. `PRAGMA user_version` as the authoritative migration
marker (§4), retained the R3-2C repair-plan fingerprints, and noted the
retained R3-2C backup's `quick_check`-verified health (§6). No production
DB mutation, no feature rebuild, no Wikidata resume, no server startup
this batch.

Commit subject: `docs: add controller handoff and project state log`.
The exact commit SHA is recoverable directly from Git history
(`git log`) and is deliberately not written into this file, to avoid a
second self-referential documentation commit.

**Closure rule (LOCKED, applies from this commit forward):** a batch is
not considered fully closed until `docs/CONTROLLER_HANDOFF.md` has been
reviewed for whether it needs updating. Not every read-only question
needs a commit here, but any batch that changes Git HEAD/frozen-repair
state, production DB semantics or critical counts, backup state, runtime
safety constraints, a known incident/deviation, the next authorized
batch, priority technical debt, or locked product/data/ML semantics
**must** update this file as part of closing that batch.

### Controller-handoff post-commit synchronization
Controller verdict: approved maintenance correction. Reason: the initial
continuity file necessarily captured the pre-commit HEAD (`9be79cb`, 6
ahead) in its mutable §3 current-state capsule, since it could not know
its own resulting SHA before being committed; after commit `959e04d`, §3
was one commit behind the actual repository state. Change: updated only
current Git metadata in §3 (HEAD, subject, ahead/behind count, commit
chain) and the top-level "Last updated" line to reflect `959e04d` and
7-ahead/0-behind; added the §3 self-reference note so future
handoff-only synchronization commits don't trigger a false discrepancy
STOP under §0.7; added the mutable-current-state-vs-append-only-log
clarification. No production mutation. No code changes. Next authorized
work remains R4-1 — Feature Store / ML Forensic Diagnostic.

---

*Evidence pointers (informational only — this file must remain usable
even if these are gone): detailed step-by-step evidence for the R3-2C
batches lives in this project's Claude Code session scratchpad under a
session-specific temporary directory (not part of the Git repository),
including `retry_manifest.json`, `R3_2C_RETRY_FINAL_REPORT.md`, and
`R3_2C_FINAL_CLOSURE_REPORT.md`. That location is ephemeral and
session-specific — do not treat it as a stable reference; everything a
restart needs is captured above.*

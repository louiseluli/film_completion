# Film Completion — Controller Handoff & Project Log

This file is the primary continuity mechanism for the dual-LLM audit
workflow on this project. It must be readable and actionable by a brand
new conversation with no access to prior chat history.

Last updated: 2026-08-11, after the R4-1 + R4-1B Feature Store / ML
Forensic Diagnostic (read-only) and this finalization batch.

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

**Current genre-feature contract (as implemented — corrected by R4-1B,
verify before assuming otherwise):** `pipeline/build_features.py`'s
`_build_genre_vectors` does **not** read `title_genres` directly. But it
is not simply "IMDb-only" either — it independently constructs its own
multi-source genre representation, in the same function, from: (1)
canonical IMDb `titles.genres` + `GENRE_ALIAS`; (2) TMDB genre facts from
`title_enrichment.tmdb_genres`, mapped through `genre_mapping`; (3) mapped
Wikidata genre facts, also through `genre_mapping`; (4) a per-Wikidata-QID
one-hot layer; (5) a Wikidata-label TF-IDF layer. This duplicates part of
the effective-genre logic in `pipeline/genre_facets.py`/`title_genres`
**independently and redundantly**, not by sharing it. Changing this
architecture (e.g. consolidating onto `title_genres`) is an R4 design
decision requiring explicit analysis and controller sign-off, not
something a restarted investigator should silently "fix."

**Recommendation architecture (R4-1/R4-1B, `CODE CONFIRMED`):** two
independent weighting systems coexist. `presets.py` (`PRESETS`, 9
components including `nn` and `watch2vec`) feeds `scorers.ScorerRegistry`
and is the **primary relevance score** for the three feature-driven Home
sections (Because you watched…, Hidden gems, Same vibe). Separately,
`config.RECOMMENDER_WEIGHTS` (5 components: genre 0.35, text 0.25,
keyword 0.20, metadata 0.10, person 0.10 — no mood/quality/nn/watch2vec)
feeds `recommender._weighted_cosine_similarity()`, used **only** inside
MMR's redundancy/diversity calculation, not primary relevance.
`_batch_cosine_similarity()` (also built around `RECOMMENDER_WEIGHTS`) has
**zero call sites** — confirmed dead code. Three other Home sections
(Directors you might like, Expand your horizons, Award winners) are pure
SQL with **no** `title_features`/scorer dependency at all; Expand your
horizons uses `title_genres` (not `title_features.genre_vector`) for its
genre logic. Do not say "genre has weight 0.35 in the primary
recommender" — 0.35 is the MMR-redundancy weight; the default preset's
primary-relevance genre weight is 0.20.

**Wording rule for known-defective ML components (LOCKED):** do not claim
a defective/low-information representation (e.g. `watch2vec`,
`nn_embedding` — see §8) is *proven* to degrade recommendation quality.
It is correct to say it **actively influences current recommendation
scores** (traceable via `presets.py`/`scorers.py`, §8); it is not yet
validated whether removing or fixing it changes user-facing
recommendation quality. This follows the same evidence discipline as the
"no calibrated-preference claims without validation" rule above.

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

**Current ML feature-store state** (verified read-only, R4-1/R4-1B,
2026-08-11 — see §5 for the full diagnostic):

```
title_features rows:        1,636,327
single build timestamp:     2026-08-09T02:05:56.189217+00:00
                             (one-shot build; never incrementally updated since)
```

Stored component dimensions — exhaustively uniform across all 1,636,327
rows, 0 NULL rows, verified via SQL-native `LENGTH()` distributions (not
sampled):

| Component | Dim |
|---|---|
| genre_vector | 28 |
| keyword_vector | 500 |
| text_embedding | 384 |
| metadata_vector | 65 |
| mood_vector | 372 |
| quality_vector | 18 |
| nn_embedding | 128 |
| watch2vec | 64 |

**Current genre encoder, if executed today: 340 dimensions** (69
canonical + 221 Wikidata QID + 50 Wikidata-label TF-IDF) — confirmed
identical under both `force=True` and today's `force=False` metadata
state (isolated in-memory scratch reproduction, zero production writes).
**Stored (28) and current (340) genre dimensions do not match** — see §8.

`feature_metadata`: exactly 3 rows — `keyword_tfidf_vocab`,
`mood_tfidf_vocab`, `genre_wd_qid_idx = {}` (empty). No build
version/code-SHA/source-snapshot identity is persisted anywhere. Not a
reliable build manifest.

**⚠ Incremental-build safety (R4-1 finalization + B.1, `CODE CONFIRMED` +
`LIVE DATA CONFIRMED`, exact — not a lower bound): `pipeline/build_features.py`
is UNSAFE to run against production in ANY mode right now — plain/default
execution, not just `--force`.** `_build_genre_vectors()` runs
unconditionally every run (force or not) and unconditionally persists an
updated `feature_metadata.genre_wd_qid_idx`/`genre_wd_label_tfidf_vocab`
— with its own `commit()` — **before** the existing-row skip logic is
even evaluated (keyword/mood vocabs are *not* at this same risk today —
both are already persisted, so `_get_or_fit_tfidf` reuses rather than
re-saves them on a non-force run; genre's two keys are the sole current
divergence source). Separately, any title not yet present in
`title_features` is **inserted**, not skipped, at whatever dimension the
current builder produces (340 for genre) — while the other 1,636,327
existing rows stay at 28. **Verified exact exposure (full reconciliation
across all 8 builder populations via read-only SQL/set logic — including
an exact, non-approximate reproduction of the mood builder using the real
`_mood_keyword_matches` regex helper imported directly from source, not
model execution): exactly 4 titles are outside `title_features` today**
(`tt10375624`, `tt16431404`, `tt17490712`, `tt31828554`) — 3 would
receive a real 340-dim `genre_vector`; the 4th, `tt31828554` (the R3-2C
NULL-canonical-genre title), would receive an all-zero 340-dim
`genre_vector` via the merge's zero-padding fallback, since it fails the
genre builder's own `genres IS NOT NULL` prerequisite. A plain run today
would insert those 4 (all `isWatched=1`, all receiving a non-null
340-dim `genre_vector`) alongside 1,636,327 existing rows at 28-dim —
**pre-run store: 1,636,327; post-core store after that insert commits:
1,636,331.** **Separately and more consequentially, `CODE CONFIRMED`:
the CLI's default `main()` does not stop at `build_all_features()`** —
unless `--skip-autoencoder`/`--skip-clusters` are explicitly passed (they
are not, by default), it unconditionally also (a) retrains the
autoencoder and `UPDATE`s `nn_embedding` for all rows returned by
`_load_training_data()`'s `WHERE genre_vector IS NOT NULL` filter — since
this stage runs *after* the core insert commits, and all 4 new rows have
a non-null `genre_vector`, its **actual post-core input population is
1,636,331, not the pre-run 1,636,327** (§4's BLOB-length audit found 0
NULL `genre_vector` rows among the pre-existing rows, and all 4 new rows
are non-null by construction); and (b) executes unconditional, unfiltered
`DELETE FROM user_taste_clusters` and `DELETE FROM user_taste_assignments`
(same transaction as the rebuild `INSERT`s) before rebuilding from
`isWatched=1 AND genre_vector IS NOT NULL` — pre-run this population is
2,343, but since all 4 new rows are themselves `isWatched=1`, the
**post-core rebuild input is 2,347, not 2,343**. Neither stage is gated
by `force` or by whether any new rows were inserted; autoencoder failure
is caught non-fatally and the CLI still proceeds to the taste-cluster
stage regardless. See §10 — `build_features.py` may not be run against
production in any mode until
R4-2 establishes versioned/shadow-safe semantics.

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
| R4-1 + R4-1B | Feature Store / ML Forensic Diagnostic, read-only. Feature store structurally stale (genre coordinate system obsolete: stored 28-dim vs. current 340-dim encoder); watch2vec/nn_embedding consumer audit corrected (they have real runtime consumers, §8); exact runtime/build economics established (47.6 min measured); non-force `build_features.py` proven unsafe, not just `--force` (§4/§10). COMPLETE / FROZEN. | (no code change; diagnostic only) |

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

### P0.A — Feature build manifest/freshness/versioning absent

`feature_metadata` has exactly 3 rows (`keyword_tfidf_vocab`,
`mood_tfidf_vocab`, `genre_wd_qid_idx={}`) and no build version,
code/config identity, or source-snapshot identity anywhere (`LIVE DATA
CONFIRMED`, R4-1 §D). This is the root cause of P0.C below and must be
fixed before any production feature rebuild.

### P0.B — Genre coordinate contract: stored 28, current 340

Stored `genre_vector`: 28 dimensions, exhaustively uniform across all
1,636,327 rows (`LIVE DATA CONFIRMED`, R4-1B §B — SQL-native, not
sampled). Current live encoder if run today: exactly 340 dimensions (69
canonical + 221 Wikidata QID + 50 Wikidata-label TF-IDF), confirmed via
an isolated scratch reproduction for both `force=True` and today's
`force=False` metadata state (R4-1B §A). Confirmed via the original
build's own log (cross-validated to the second against `built_at`): the
stored build ran when Wikidata contributed 0 QIDs and `genre_mapping`
contributed 0 canonical genres beyond raw IMDb (`canonical=28,
wikidata_qid=0, tfidf=0` — R4-1B §D, `STATIC CONFIRMED`, no longer an
inference). Of the R3-2C-repaired 998 titles, 996 have a feature row, all
996 at the stale 28-dim (R4-1B §C).

### P0.C — Non-force `build_features.py` is ALSO unsafe (not just `--force`)

Established this finalization batch, `CODE CONFIRMED` + `LIVE DATA
CONFIRMED`, exact (full trace + full 8-builder population reconciliation
in §4 above). A plain non-force run: (1) unconditionally executes
`_build_genre_vectors()` and commits an updated
`feature_metadata.genre_wd_qid_idx`/`genre_wd_label_tfidf_vocab`
*before* the skip-existing-rows logic runs, regardless of whether any
`title_features` rows actually change (keyword/mood metadata are not at
this risk today — already persisted, so reused not re-saved); (2)
inserts (does not skip) any title not yet in `title_features` — exactly
4, confirmed via the full union of all 8 builders' populations, not an
estimate — at 340-dim genre_vector alongside 1,636,327 rows frozen at
28-dim (post-core store: 1,636,331); (3) **the default CLI additionally
retrains the autoencoder (`UPDATE`s `nn_embedding` for all rows with a
non-null `genre_vector` — since this runs after the core insert commits,
that's the post-core 1,636,331, not the pre-run 1,636,327) and
unconditionally `DELETE`s + rebuilds both taste-cluster tables from the
post-core watched+feature population** (2,347 — the pre-run 2,343 plus
the 4 new rows, all of which are `isWatched=1`), regardless of `force` or
new-row count — a plain run's blast radius is the entire store, not just
4 rows.
**Locked interim rule: do not run `pipeline/build_features.py` against
production in ANY mode** (see §10) until R4-2 establishes fail-closed,
versioned/shadow-safe semantics.

### P0.D — watch2vec: real consumer, confirmed selection defect

`CODE CONFIRMED` (R4-1B §E/§F): consumed with real nonzero weight (0.10
default, 0.10 hidden-gem, 0.15 vibe-match) by 3 of 6 Home
sections via `presets.py`/`scorers.py` — **not** a dormant/unused
artifact as R4-1's first pass suggested. It is genre co-occurrence +
TruncatedSVD (deterministic, `random_state=42`), not a learned
watch-behavior embedding. Its population query has an unordered `LIMIT
20000` against a 79,649-title eligible pool; live measurement: **65.6%
of watched titles (1,536/2,343) get zero representation**, a
deterministic tconst-order bias, not randomness. Historical build cost:
18.5 minutes (38.9% of the 47.6-minute total build). Correct wording: it
**actively influences** current recommendation scores for the sections
above — whether fixing/removing it changes recommendation *quality* has
not been validated by ablation (do not claim degradation as proven).

### P0.E — nn_embedding: real consumer, confirmed collapse

`CODE CONFIRMED` + `LIVE DATA CONFIRMED` (R4-1B §E/§F/§J): also consumed
by the same 3 Home sections (weights 0.05–0.10). Autoencoder input
(genre+keyword+metadata, padded/truncated) is entirely zero for 90.0% of
a deterministic 10,000-row sample, and **all 9,004 such rows collapse to
one identical embedding** — yet that constant still receives live
recommendation weight. Historical build cost: 20.6 min training + 3.7 min
storing (51.0% of total build time — the single most expensive
component). Same evidence-discipline caveat as watch2vec above.

### P1 — taste-cluster validity — corrected mathematics

Verdict: **INCOMPATIBLE WITH CURRENT/FULL FEATURE CONTRACT** (not simply
"structurally invalid because padding" — that phrasing is retired).
`features/taste_clusters.py` hardcodes genre=200/keyword=100/mood=204/
quality=18 (522 total) against actual stored dims of 28/500/372/18.
**Zero-padding genre 28→200 does not itself distort K-Means distances**
— padding contributes 0 to squared norm. Measured
(`LIVE DATA CONFIRMED`, watched-eligible pool n=2,343): genre actually
**dominates at 58.9% of pre-normalization squared-norm mass** (2.88 of
4.90 total), vs. keyword 3.7%, mood 11.9%, quality 25.5% — because binary
genre indicators carry more raw magnitude than the arbitrarily-truncated
(first-N-by-vocabulary-index, not importance-ranked) TF-IDF keyword/mood
components. The real defects: stale genre signal feeding it; the
hardcoded 200 target will *still* be wrong after a genre rebuild (needs
340, not 200) — a code-contract bug independent of data freshness;
arbitrary keyword/mood truncation; no designed per-component weighting,
so influence is accidental (currently genre-dominated by chance of value
scale, not choice).

Current coverage (`LIVE DATA CONFIRMED`, exact): `user_taste_assignments`
= 2,306 rows = 2,303 valid + 3 stale (pointing at titles now unwatched).
Eligible pool = 2,343, leaving **40 watched+feature-eligible titles with
no assignment** — all 40 verified blob-clean (no NULL/malformed/
non-finite values), so not a data-quality defect. Mechanism proven for at
least one case via `git log`: `tt0421073` was marked watched (commit
`fcb6dcc`, 2026-08-09 17:12:21 -03) *after* the cluster build
(2026-08-09T02:32:21 UTC) — `LIVE DATA CONFIRMED` for this instance;
`INFERENCE` (not proven) that the same staleness explains all 40, since
no per-title watch timestamp exists in this schema.

### P1 — recommendation-quality semantics

After the feature store is trustworthy: revisit "Because you watched…"
anchor selection, component weighting/normalization, explanatory
similarity vs. pseudo-calibrated percentages, candidate quality, horizon
expansion, same-vibe, hidden-gems, cluster utility, and whether tags/notes
ever become useful signals. Never treat unwatched as a negative label
(§2).

### Feature-build economics — measured, not estimated

`LIVE DATA CONFIRMED` (R4-1B §K — found and cross-validated the actual
original build log, not a bounded benchmark): total original build =
**47.6 minutes**. Watch2Vec = 18.5 min (38.9%). Autoencoder training =
20.6 min (43.3%). Autoencoder storing = 3.7 min (7.7%). **Watch2Vec +
autoencoder together = 82.2% of the entire build.** All other stages
(genre/keyword/text/metadata/person/mood/quality/storing/validation/
clusters) combined ≈ 4.8 minutes. A future core-only rebuild (excluding
watch2vec/nn_embedding/taste-clusters) is therefore estimated at roughly
**7 minutes** — an `INFERENCE` extrapolated by subtracting measured old
stages, not a measured future 340-dim shadow build.

### What should NOT be rebuilt as-is (evidence-based, revised R4-1B)

- **watch2vec**: do not rebuild as-is — would faithfully reproduce the
  65.6%-watched-exclusion bug. Fix the population `LIMIT`/ordering first.
- **nn_embedding**: do not rebuild as-is — 90.0%-collapse input contract;
  ablation-test whether it affects output before re-investing ~24 minutes
  of training cost.
- **taste clusters**: do not rebuild with the current hardcoded
  200/100/204 contract — wrong even after a genre rebuild (needs 340).
- **The 28-dim genre coordinate system**: do not reproduce; must be
  rebuilt at 340 dims, but only after P0.A/P0.C are resolved.
- A first shadow build should target the coherent, cheap core: genre,
  keyword, text, metadata, mood, quality, person (~7 min estimated).
- **Do not remove the `watch2vec`/`nn_embedding` columns from the schema
  without a compatibility plan** — current scorers/presets expect those
  columns to exist; R4-2A must decide between (a) keeping nullable
  columns and safely disabling/renormalizing them, or (b) explicitly
  changing the scoring presets/readers. Not decided yet.
- The taste-cluster "Because you watched" 10% cluster-affinity boost
  (§F/E above) must not be silently treated as a validated taste signal
  at any future core-store cutover — it depends on the same
  currently-invalid cluster assignments (P1 above).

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
NEXT BATCH:      R4-2A — Feature-store safety / manifest / compatibility
                 architecture
STATUS:          NOT STARTED
SCOPE:           Code/test design + implementation only, after a separate
                 controller order scoping the implementation itself.
PRODUCTION FEATURE MUTATION: NOT AUTHORIZED — no build_features
                 invocation against production in this batch.
```

R4-2A must design/implement (under separate controller scope):

- feature build manifest / `build_id` (fixes P0.A);
- exact persisted component dimensions/vocab identities (not just the
  Wikidata sub-index — `canonical_list` too);
- source/code/config freshness identities;
- **fail-closed** incremental behavior (fixes P0.C — no more
  unconditional metadata writes ahead of row-skip logic, no more mixed-
  dimension inserts);
- shadow-table/versioned build semantics (build alongside, swap, don't
  clear-then-rebuild in place);
- a runtime compatibility strategy for temporarily-disabled
  watch2vec/nn_embedding (nullable columns + safe disable, or explicit
  preset/reader changes — not decided yet, see §8);
- stale taste-cluster handling at any future cutover;
- tests.

**R4-1 + R4-1B (the diagnostic phase) is COMPLETE / FROZEN** — see §5.
Revised full sequence (`PROPOSAL`, R4-1B §M):

```
R4-2A   Feature-store safety / manifest / compatibility architecture  (next)
R4-2B   Genre encoder contract implementation + tests — NO production
        feature rebuild in this batch
R4-2C   Shadow-build machinery + core shadow build (genre/keyword/text/
        metadata/mood/quality/person only — NOT watch2vec/nn/clusters)
R4-2D   Validation + controlled cutover
R4-3    watch2vec redesign/ablation
R4-4    nn_embedding/autoencoder ablation/redesign
R4-5    taste-cluster redesign
R4-6    Recommendation-quality validation / semantics
```

No `build_features` invocation against production — plain or
`--force` — until R4-2A's safety work is implemented and separately
authorized (see §4/§8/§10). No taste-cluster rebuild. No watch2vec/
autoencoder rebuild. No Wikidata resume. Server not needed unless a
controller later authorizes a read-only smoke test.

---

## 10. Things that are NOT authorized

Unless a future controller order explicitly authorizes it, do **not**:

- run any genre-repair `--apply`
- run any supplemental-credit-repair `--apply`
- **run `pipeline/build_features.py` against production in ANY mode —
  plain/default execution is confirmed unsafe, not just `--force`** (see
  §4/§8 P0.C: unconditional metadata writes ahead of row-skip logic, and
  mixed-dimension row inserts for newly-eligible titles) — until R4-2's
  safety work changes this authorization
- rebuild taste clusters
- rebuild watch2vec or the autoencoder/nn_embedding
- resume the Wikidata batch
- run `build_database --force`
- manually `UPDATE` any canonical DB table
- manually regenerate `title_genres` outside the established repair/rebuild path
- manually write to `title_features`/`feature_metadata`/
  `user_taste_clusters`/`user_taste_assignments`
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

### R4-1 / R4-1B — Feature Store / ML Forensic Diagnostic
Controller verdict: **PASS / COMPLETE / FROZEN.** Read-only throughout —
no production DB mutation, no feature/taste-cluster/watch2vec/autoencoder
rebuild, no server, no Wikidata, no code changes, no commit, no push in
either R4-1 or R4-1B.

High-value confirmed facts (full detail in §4/§8 above): stored
`genre_vector` = 28 dims, exhaustively uniform across all 1,636,327 rows;
current live encoder = exactly 340 dims (69 canonical + 221 Wikidata QID
+ 50 Wikidata-label TF-IDF), identical under `force=True` and today's
`force=False`; `feature_metadata` has no build manifest (3 keys only,
Wikidata QID index empty); watch2vec and nn_embedding are **live
consumers** in 3 of 6 Home recommendation sections (corrected from R4-1's
initial hedge, see below); watch2vec's unordered `LIMIT 20000` excludes
65.6% of watched titles from nonzero representation; nn_embedding
collapses to one identical value for 90.0% of a deterministic sample
while still receiving live recommendation weight; taste-cluster
component contract is incompatible with the current/full feature
contract (mathematics corrected, see §8); cluster coverage = 2,303 valid
+ 3 stale + 40 missing (all 40 blob-clean); measured (not estimated)
original build = 47.6 minutes, with watch2vec + autoencoder = 82.2% of
that time; **a plain non-force `build_features.py` run is confirmed
unsafe** (established in this finalization batch, not the original R4-1B
pass — see §4/§8 P0.C).

**Explicit corrections to the record, preserved for visibility per the
append-only rule (not hidden, not silently fixed):**
- R4-1's initial pass said watch2vec/nn_embedding were "loaded but not
  obviously referenced" (essentially unused). R4-1B exhaustively traced
  `scorers.py`/`presets.py` and established they are **live consumers**
  with real nonzero weight in 3 of 6 recommendation sections. This is a
  material correction, not a refinement.
- R4-1's initial pass characterized genre as weighted `0.35` in "the
  primary recommender." Corrected: `0.35` is `RECOMMENDER_WEIGHTS`'
  weight, used only for MMR redundancy; the default preset's *primary
  relevance* genre weight is `0.20` (see §2).
- R4-1's initial pass called the taste-cluster zero-padding itself a
  distortion of K-Means distances. Corrected (controller-driven, R4-1B
  §H): padding alone does not distort distances; genre actually
  *dominates* pre-normalization mass (58.9%) precisely because it *isn't*
  diluted by its own padding.
- R4-1's initial Wikidata-chronology claim was appropriately hedged as
  `INFERENCE`. R4-1B upgraded it to `STATIC CONFIRMED` after finding and
  timestamp-cross-validating the actual original build log.
- This finalization batch's own review caught that R4-1B had only proven
  `--force` semantics/risk; a plain non-force run's safety had not been
  separately verified. It has now been, and is UNSAFE (P0.C).

Evidence-discipline rule reinforced (also stated in §2): known-defective
components "actively influence" current scores — this is proven; whether
fixing them changes recommendation *quality* has not been validated by
ablation, and must not be claimed as proven.

Next authorized work: **R4-2A — Feature-store safety / manifest /
compatibility architecture** (design/implementation only, after separate
controller scoping; no production feature mutation authorized yet).

---

*Evidence pointers (informational only — this file must remain usable
even if these are gone): detailed step-by-step evidence for the R3-2C
batches, and for the R4-1/R4-1B feature-store diagnostic (including
`R4_1_FINAL_REPORT.md`, `R4_1B_GAP_CLOSURE_REPORT.md`, and the original
`build_features.py` log this diagnostic located and cross-validated),
lives in this project's Claude Code session scratchpad under a
session-specific temporary directory (not part of the Git repository).
That location is ephemeral and session-specific — do not treat it as a
stable reference; everything a restart needs is captured above.*

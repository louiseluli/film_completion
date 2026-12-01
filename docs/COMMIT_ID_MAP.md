# Commit ID map (branch `full-catalogue`)

On 2026-12-01 the 195 commits that had never been pushed were re-recorded on the branch `full-catalogue` with the
`Co-Authored-By` trailer lines removed from their messages (at the owner's request). Code, authors and dates are unchanged;
only commit IDs changed. Older documents (including `docs/CONTROLLER_HANDOFF.md`) cite the original IDs: look them up here.
The original commits remain on the local `main` branch.

| original | on full-catalogue | subject |
|---|---|---|
| `fcb6dcc` | `fcb6dcc` | data: mark Street Kings (tt0421073) as watched |
| `fb6341c` | `fb6341c` | fix: make database rebuilds preserve live user state safely |
| `173f785` | `173f785` | fix: make watched CSV a safe database mirror |
| `7a8846b` | `7a8846b` | fix: preserve provenance for supplemental filmography credits |
| `aac4813` | `aac4813` | fix: preserve genre provenance and effective facets |
| `9be79cb` | `9be79cb` | fix: normalize IMDb null genres in provenance repair |
| `959e04d` | `959e04d` | docs: add controller handoff and project state log |
| `e776362` | `e776362` | docs: sync controller handoff current state |
| `6f81886` | `6f81886` | docs: record feature store forensic findings |
| `d8046a5` | `d8046a5` | fix: fail closed on incompatible feature stores |
| `f2c492f` | `f2c492f` | docs: sync handoff after R4-2A |
| `46a6ae2` | `46a6ae2` | fix: freeze deterministic feature encoder contracts |
| `0ef9e17` | `0ef9e17` | docs: sync handoff after R4-2B |
| `fcc6d2f` | `fcc6d2f` | feat: shadow feature-generation machinery (R4-2C.1) |
| `70eb19d` | `70eb19d` | docs: sync handoff after R4-2C.1 |
| `1a95438` | `1a95438` | feat: add read-only feature preview lab |
| `e3e2969` | `e3e2969` | docs: sync handoff after R4-2C.2A |
| `c6822d8` | `c6822d8` | fix: normalize row factory for shadow builds |
| `557e271` | `557e271` | docs: record first shadow attempt and fix |
| `c602e0d` | `c602e0d` | docs: record successful shadow generation |
| `d20ed0e` | `d20ed0e` | fix: make lab comparisons deterministic |
| `2de2da2` | `2de2da2` | docs: freeze deterministic lab evaluation |
| `4a4d9ac` | `4a4d9ac` | fix: add lab bulk breakdown controls |
| `063e0f2` | `063e0f2` | docs: record lab review ux polish |
| `6b232a4` | `6b232a4` | feat: add explainable lab ranking evidence |
| `807c6f4` | `807c6f4` | docs: freeze lab evidence layer |
| `911f8c7` | `911f8c7` | fix: scope home recommendations to films |
| `5c1b01c` | `5c1b01c` | feat: add semantic enrichment planning |
| `0d9ded2` | `0d9ded2` | feat: add safe semantic pilot executor |
| `623175e` | `623175e` | fix: make semantic pilot target-stable |
| `e6d817b` | `e6d817b` | feat: finalize semantic facet policy and target snapshots |
| `b9ca00e` | `b9ca00e` | feat: register post-semantic target snapshot |
| `4d058b6` | `4d058b6` | feat: add dedicated full-TMDB-detail enrichment writer |
| `d9fa360` | `d9fa360` | feat: add safe full-catalog enrichment foundation |
| `1309dda` | `1309dda` | feat: register full movie catalog snapshot |
| `e740307` | `e740307` | fix: make TMDB completion state source-honest |
| `0dbb8aa` | `0dbb8aa` | feat: make DDD enrichment sparse and concurrency-ready |
| `503f662` | `503f662` | fix: clear rate-limit backoff after successful recovery |
| `9c36867` | `9c36867` | fix: skip unattributed Wikidata review scores |
| `c67c7ae` | `c67c7ae` | docs: sync handoff through full-catalog acquisition wave 2 |
| `e32641d` | `e32641d` | feat: accelerate full-catalog source acquisition |
| `79ee971` | `79ee971` | docs: sync handoff through acquisition wave 4 |
| `838ea1c` | `838ea1c` | fix: harden full-catalog acquisition at production scale |
| `8dce05f` | `8dce05f` | docs: sync handoff through acquisition wave 5 |
| `7395bfa` | `7395bfa` | fix: reconcile legacy DDD matches into durable state |
| `3836cc9` | `3836cc9` | feat: harden fragile-source acquisition throughput |
| `0d7c465` | `0d7c465` | fix: degradation guard false-positive on a single ordinary 429 |
| `f77996d` | `f77996d` | docs: sync handoff through fragile-source recovery |
| `0d1ed9a` | `0d1ed9a` | fix: handle null DDD topic categories |
| `8e0cb1f` | `8e0cb1f` | docs: sync handoff through 100k stable-lane wave |
| `41c4672` | `41c4672` | docs: sync handoff through 200k stable-lane wave |
| `d3b31ed` | `d3b31ed` | fix: reconcile legacy Cinemorgue matches into durable state |
| `173a1e3` | `173a1e3` | feat: add watched-first manifest and W0/W1-Wn batch-plan regeneration |
| `9ce15bc` | `9ce15bc` | data: sync watched-state mirror with September 2026 export (+10 titles) |
| `bffc0a0` | `bffc0a0` | feat: add PostgreSQL v2 schema migrations for staged shadow migration |
| `1d09639` | `1d09639` | feat: quality-correction phase for the PostgreSQL watched foundation |
| `ed25b32` | `ed25b32` | feat: PostgreSQL watch ledger as the authoritative watch-history record |
| `1c39ada` | `1c39ada` | fix: build_weighted_vector must produce a fixed-length vector per title |
| `6925c56` | `6925c56` | feat: multidimensional qualitative watch reactions |
| `55ba17c` | `55ba17c` | refactor: simplify qualitative watch reactions |
| `bd67dd0` | `bd67dd0` | cleanup: drop dormant reaction columns, catch CLI validation errors |
| `121ab91` | `121ab91` | feat: Cinemorgue pipeline foundation -- dump ingestion, parsing, entity resolution |
| `300368d` | `300368d` | feat: Cinemorgue reconciliation orchestration + fix a real view gap |
| `631d4b8` | `631d4b8` | fix: Cinemorgue resolution priority, event qualifiers, and claim merging |
| `7b84bf5` | `7b84bf5` | fix: separate coverage/depiction/canonical-outcome in Cinemorgue model |
| `7988502` | `7988502` | fix: quarantine unsplit composite claims, split doppelganger roles |
| `a9f6c26` | `a9f6c26` | feat: add first-class Cinemorgue outcomes view, fix hand-review findings |
| `d98f0a4` | `d98f0a4` | feat: replace ambiguous not_checked coverage with explicit attempt states |
| `9a9be86` | `9a9be86` | feat: expand IMDb person dimension, fix Hellraiser identity, quality fixes |
| `a0207f5` | `a0207f5` | fix: precise person-evidence grain, aligned outcomes, direct-link conflict guard |
| `735e975` | `735e975` | fix: two real bugs from stratified hand-review, add whole-DB invariant tests |
| `39e71cc` | `39e71cc` | fix: a bare claim's default outcome must not out-vote a detailed one |
| `ebc2d73` | `ebc2d73` | feat: immutable person-import provenance, full-catalog link audit (W2A) |
| `d0c88e9` | `d0c88e9` | fix: sentence-local event scope with auditable evidence (W2D) |
| `f4b57b0` | `f4b57b0` | feat: normalization-tolerant person-name matching, watched-title completeness matrix (W2A correction #2, W2B) |
| `4fc8104` | `4fc8104` | fix: test-induced core.titles.primary_title corruption, repair 14 rows |
| `3538275` | `3538275` | fix: scope full-catalog link audit to one snapshot, restore wiped data |
| `555a890` | `555a890` | fix: real Postgres test-database isolation, never film_completion_v2 |
| `78fb948` | `78fb948` | feat: one canonical Cinemorgue status; add fabricated/illusory death |
| `6e4f829` | `6e4f829` | fix: completeness matrix's cinemorgue column used the legacy table |
| `c12dc91` | `c12dc91` | security: rotate exposed DB credentials, enforce real password auth, harden test guard |
| `302294d` | `302294d` | fix: person-page direct-link conflict guard (Helen Eigenberg/Brian Sites) |
| `f428f7a` | `f428f7a` | fix: eliminate all 6 skipped tests with self-contained deterministic fixtures |
| `0438280` | `0438280` | test: prove claim-level quarantine, and find feature generation isn't wired to it at all |
| `6b35543` | `6b35543` | feat: wire feature generation to the reconciled Cinemorgue schema |
| `5fde52f` | `5fde52f` | fix: media-type-aware TMDB identity resolution and detail routing |
| `ba3a016` | `ba3a016` | feat: Postgres media-type column, mark 18 TV titles needing re-evaluation |
| `981b19a` | `981b19a` | fix: third occurrence of the movie_results-only bug, in enrich_title() |
| `6848390` | `6848390` | fix: evidence policy -- settled must mean a resolved outcome, not just undisputed |
| `9b17fd1` | `9b17fd1` | feat: real TV semantic enrichment, episode parent capture, needs_reevaluation protection proven |
| `433ee5d` | `433ee5d` | fix: root cause of the 32 current-snapshot IMDb name mismatches |
| `ed8c8a6` | `ed8c8a6` | fix: evidence policy, second correction -- exclude possible certainty, preserve unknowns |
| `5b3f3e0` | `5b3f3e0` | fix: prove both needs_reevaluation reconciliation transitions |
| `daaa945` | `daaa945` | fix: credential exposure -- rotate PG roles, safe env diagnostic |
| `08bf937` | `08bf937` | fix: incomplete Cinemorgue cast resolution is not a confirmed zero |
| `993bd70` | `993bd70` | fix: detail-table reconciliation silently dropped real refreshes |
| `16da531` | `16da531` | feat: reusable source-scoped sync for bounded enrichment batches |
| `17f579b` | `17f579b` | feat: validate needs_review Cinemorgue person links against name.basics |
| `da85250` | `da85250` | feat: recommendation pilot core -- similarity, shortlist, explanations, reactions |
| `6335055` | `6335055` | feat: recommendation pilot web app -- runnable UI, dedup, shortlist fix |
| `0b8df7a` | `0b8df7a` | feat: bounded title-scoped Cinemorgue claims reconciliation |
| `db30cf7` | `db30cf7` | fix: scoped reconciliation merges title-page and person-page claims |
| `531dc9c` | `531dc9c` | feat: manual death/survival observations -- storage and effective outcome |
| `4fa93a1` | `4fa93a1` | feat: wire manual observations + title/actor search into the pilot API |
| `1563691` | `1563691` | feat: manual death/survival editor UI, find-any-watched-film search |
| `2e5edd0` | `2e5edd0` | fix: manual observations must survive a reconciliation re-run |
| `7c08e7f` | `7c08e7f` | feat: actor pages -- observations displayed per-actor, not just per-film |
| `c5effd6` | `c5effd6` | fix: match reasons ranked by measured contribution, not fixed priority |
| `ee8405a` | `ee8405a` | feat: ledger-derived watched membership, ahead of the A2 import |
| `2f9d703` | `2f9d703` | feat: shared recommendation service with watched-status selector |
| `52a2974` | `52a2974` | feat: wire the watched-status selector into the pilot UI |
| `682b2ed` | `ccea06d` | fix: explain every scored component, not just the 5 fact-based ones |
| `93baa87` | `c73eea3` | feat: deterministic executed candidate manifest for checkpoint A2 |
| `41f9734` | `99953cd` | fix: correct manifest to pinned snapshot, honest cache states; add batch executor |
| `45b8dd5` | `d0376cc` | fix: two real core.titles==watched-cohort bugs surfaced by the live A2 import |
| `9d7362c` | `6b466cc` | fix: DDD mood similarity no longer manufactures agreement from padding |
| `b06faa6` | `a077938` | fix: surface confirmed-unreleased titles, gate reactions on watched status |
| `b1999e3` | `e4e6e88` | fix: explain sparse-coverage redistribution, never a confidence score |
| `6f6db33` | `8e52c04` | feat: authoritative Postgres-only source-coverage report for A2 |
| `49e7fb2` | `7f8364a` | feat: checkpoint B -- characteristic search over the bounded catalog |
| `b70a7b3` | `92f73d9` | fix: exclude confirmed-unreleased from default recs; coverage caveats |
| `9b7a716` | `4e3ae52` | feat: checkpoint C1/C2 backend -- watch entry, character evidence, survival filter |
| `0e95b0c` | `cccee18` | feat: checkpoint C3 UI -- watch entry, character editor, survival presets |
| `3036011` | `65f1a1f` | feat: split Cinemorgue coverage by film-page vs actor-page source |
| `bb843af` | `d0159c3` | fix: strict survival filter had a real evidence-gate bypass |
| `ba00df7` | `6bbd578` | fix: render documented_non_matches as its own UI section |
| `3c1900b` | `a2898a8` | feat: bound import_persons_from_cinemorgue_evidence to an explicit title list |
| `941d202` | `daceab9` | feat: execute watched-first Cinemorgue batch (50 processing_incomplete titles) |
| `94ea2a4` | `22389e1` | fix: confirmed-dead protagonist must rule out survival in an incomplete set |
| `001ff14` | `3a9a246` | feat: second-tier actor-identity resolver via title.principals, not knownForTitles |
| `38e5946` | `df31e8c` | fix: Cinemorgue revival language misclassified as permanent death |
| `5bf21ff` | `d91fbfe` | feat: manual identity-review workflow reaches reconciliation and missing persons |
| `260618a` | `210bd27` | fix: validate decade filter input instead of silently returning empty |
| `cc4a27e` | `2a4c2e0` | feat: index the pinned IMDb catalog, follow Cinemorgue redirects, handle name disambiguation suffixes |
| `b605312` | `07eb610` | fix: recommendation pilot frontend reliability, XSS-safe rendering, reversed-death display |
| `d13c632` | `09d6b1d` | fix: precise revival-depiction wording; add reusable browser regression suite |
| `cc140fd` | `e6b105f` | feat: reusable, evidence-persisting Wikidata cast-resolution pipeline |
| `88ee12f` | `56a00a9` | feat: distinguishable film-view death records and a full actor-outcomes/filmography view |
| `44a7f67` | `df4abf1` | feat: run the verified Wikidata cast-resolution method against batch 6 (next 50 watched titles) |
| `2539178` | `6e8d17b` | fix: outcome classification preserves multiple co-occurring facts; filmography membership independent of death coverage |
| `7d66ce7` | `c2badd5` | feat: reusable batch orchestration; run batches 7-9 (next 150 watched titles) |
| `4206e38` | `1fb6b0a` | docs: explain batch 6's 158->137 discrepancy and manual_review clearances |
| `4fbab73` | `19a6426` | feat: watched-cohort progress view across all 2,358 watched titles |
| `c8b05d4` | `15328c7` | fix: classifier crash, gross/net accounting, and a real Wikidata misidentification |
| `8dd0ad6` | `7189fa6` | feat: put watched-cohort progress into the pilot UI |
| `e401d2a` | `aedb7c3` | feat: run batches 10-12 (next 150 watched titles) with corrected accounting; audit 20 source_absent titles |
| `18e2f29` | `cd1832b` | fix: event-level accounting granularity; audit all active auto-confirmations |
| `697d1df` | `7cb4ce2` | fix: redo the source-absence audit with a real alias/redirect/actor-text search |
| `c024427` | `c5687a0` | feat: real per-field enrichment measurement, replacing the source-status proxy |
| `a7832e2` | `b00f7b9` | feat: finish the eligible watched-identity queue (watched_identity_13/14); fix a manifest-exclusion bug |
| `569fcc4` | `166e2c1` | fix: three real field-matrix bugs; per-title drill-down endpoint |
| `63466f1` | `27c983f` | feat: recover and import the two demonstrated actor-page gaps |
| `7b6c56a` | `aa964fc` | fix: tighten source_absent_audit.py acceptance before expanding recovery |
| `a0a39cd` | `3f93a3e` | feat: expand recovery to 50 more source_absent titles; investigate TMDB needs_reevaluation |
| `a209a8c` | `1a1e631` | fix: film-death detail reads current evidence, independent of the frozen feature build |
| `d4d195f` | `d933a09` | feat: implement and run the bounded TMDB TV-aware resolution for the 18 watched titles |
| `667aff2` | `ce088e9` | fix: title+year only generates a candidate; accept a Cinemorgue title page only with independent evidence |
| `3d53104` | `91293d4` | test: reach the film death detail through search navigation, with the spoiler gate checked |
| `5a54f57` | `aa361d4` | feat: resolve the one remaining ambiguous TMDB TV title (tt0099864); record the other as a true no_match |
| `d12d981` | `534e58f` | feat: persisted, resumable source_absent recovery batches (snapshot + resolver version log) |
| `1b03de2` | `56d0ce6` | feat: cohort-wide identity queue (all 1,194 mentions classified) with ~10 actionable cases in the UI |
| `4bdb953` | `fee374d` | docs: record that the October frontend audit's findings were resolved in b605312 |
| `7a5bb85` | `9e3fe86` | docs: current handoff checkpoint (section 19) for the November local-recovery pass |
| `37acdf8` | `ef7a0d1` | feat: identity queue shows every corroborated case first and reconciles after a decision |
| `e82024f` | `b285b61` | fix: parse matched 'unknown'-type Cinemorgue pages; do not link episodic TV-series pages |
| `cc304b7` | `e4cf3e5` | feat: suggested review anchors, strongest-reasons on recommendations, pool-aware discovery presets |
| `adf6565` | `199ecf7` | docs: handoff section 20 (finished audit, identity review, recommendation review); proposed anchors; deterministic scoped-claims fixture |
| `193adec` | `5f6a489` | feat: Films/TV media view across the pilot; expand-all/collapse-all details |
| `2d85861` | `8d177fe` | feat: explain the candidate-pool arithmetic; clarify Find and 17-vs-11 copy; read-only content comparison |
| `6fea477` | `f8f5bfb` | fix: judge a thin content score against the anchor's own signal count |
| `38db1f3` | `1c88ca2` | feat: make every discovery result reachable (Showing a-b of N + Load more per list) |
| `c4f84c0` | `c44896b` | feat: minimum-evidence rule in the read-only ranking comparison |
| `200227e` | `0461d61` | feat: blind ranking review (frozen set, labels, reveal, outcomes); comparison report wording |
| `7889561` | `66fc8c8` | fix: Open film / Open actor page / Find results now scroll their panel into view |
| `a97a63d` | `d37b040` | feat: second blind ranking review (In a Lonely Place, Maskerade, The Stuff); anchor verification |
| `a13c884` | `4ad46b1` | chore: disposable QA environment, interactive QA brief, no-cache for the page |
| `692a456` | `2494905` | fix: explain disabled Reveal, keep keyboard focus, label identity counts; add QA reports |
| `e077ed8` | `5dfa45c` | feat: make the blind review answerable for films the reviewer has not seen |
| `cc5aaf1` | `5635a7b` | feat: a click can never be silently 'nothing' (working note, error bar, press feedback) |
| `3a43633` | `a3280aa` | feat: read-only ranking diagnostic on revealed Review 2; explain share offsets on the page |
| `7ea8047` | `a89c7a2` | feat: read-only setup and verification for live vs live-without-decade comparison |
| `5b4ab3c` | `7d4b25d` | feat: fix the decade-round anchor rule and reading rule before any scoring or marks |
| `e5ed2c3` | `1d17392` | feat: build the live-minus-decade blind round (test database only) |
| `ae30ed6` | `9686e8d` | docs: read-only audit of the 31 films The Stuff diagnostic could not classify |
| `a466ab8` | `03641f2` | feat: decade enrichment batch 1 (1890s features) in an isolated copy |
| `fa0b369` | `f99f60c` | feat: decade enrichment batch 2 (1910s) with fairness check and survival verification |
| `d8700ba` | `6b57595` | docs: pre-register the minimum-evidence rule, the check set and the survival/access record before scoring |
| `4161e24` | `321f451` | feat: minimum-evidence rule test and archive-verified check set in the 1910s copy |
| `eaa9181` | `ebb7141` | feat: Related films preview with sourced, typed relationships (isolated copy) |
| `6f5a551` | `4f75519` | feat: Related films section in the staging pilot |
| `7c7ec3c` | `914e7c2` | fix: say 'viewing link verified · completeness unknown' unless the copy is known complete |
| `0990757` | `3bebdf4` | feat: decade batch 3 (1920s) with descriptions, documented links and checked viewing |
| `d25a3fb` | `5ecc263` | docs: pre-register the targeted 1920s candidates, their reasons and checked viewing links before scoring |
| `f42e44e` | `f954f27` | feat: targeted 1920s pass with separately labelled connections and a same-decade rule test |
| `662db24` | `d1230a1` | docs: fix a typo in handoff §35 |

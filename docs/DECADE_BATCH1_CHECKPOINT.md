# Decade enrichment — batch 1 checkpoint (1890s features)

2026-11-30. Run with `python -m pipeline.postgres.decade_batch run <work_dir>`; full numbers in
`pipeline/postgres/decade_batch1/report.json`, the frozen selection in `.../manifest.json`, the raw Wikidata reply in `.../provenance/`.

**Isolation.** Everything was written to a separate database, `film_completion_v2_decade1` (a `pg_dump` copy of
`film_completion_v2`, verified identical to production at the start), and to a copy-on-write clone of the acquisition SQLite.
Production was only read. Checked before and after: 2,591 catalog titles, 2,358 watch sessions, 34 review items / 23 marks /
16 revealed, 264 identity rows, 12 feature builds, acquisition SQLite size and mtime — **all unchanged**. Scoring code, weights and
the feature-builder code were not touched. Batch 13 stays paused. Nothing pushed.

## 1. Inventory (pinned IMDb snapshot 2026-09-17, hash-verified)

Unwatched by the watch ledger; adult titles (127,723), titles with no year (160,158) and future years (1,470) excluded; TV and TV movies
left out. **Features** (movie + video): 845,032 unwatched — 1890s **18**, 1900s 183, 1910s 12,944 (3 already in the pilot), 1920s 22,071
(18 in the pilot). **Shorts** are counted separately: 1,109,231 — 1870s 32, 1880s 79, 1890s 6,101. Every early-decade film is
"available to import"; almost none is in the pilot yet.

## 2. The batch

The earliest non-empty feature decade, the **1890s**, has **18** titles, fewer than 25, so all 18 were processed (fixed hash order,
no popularity or metadata used to choose). They are almost all actualities: Lisbon street and procession footage, parade and drill
films, and filmed prize fights. One is a staged story film (*Miss Jerry*, 1894).

Anchors, by a fixed rule (the earliest watched features): *Where Is Coletti?* (1913), *The Patchwork Girl of Oz* (1914),
*Tillie's Punctured Romance* (1914). No watched film is closer to the 1890s.

## 3. What enrichment found

| Field (18 titles) | before | after | source |
|---|---|---|---|
| IMDb title, year, genres, rating | 18 | 18 | IMDb (canonical) |
| IMDb runtime / director / principal cast | 4 / 4 / 3 | 4 / 4 / 3 | IMDb |
| TMDB match | 0 | **3** | TMDB |
| TMDB plot, any / usable (≥ 80 chars) | 0 / 0 | 3 / **1** | TMDB |
| TMDB genres / keywords | 0 / 0 | 3 / 2 | TMDB |
| Wikidata item / genres / themes | 0 | 3 / 3 / 1 | Wikidata (via TMDB's link) |
| DoesTheDogDie, Cinemorgue | 0 | 0 | cache / local dump only |

- **Provider work** (gaps only): TMDB identity for 6 never-tried titles (1 matched, 5 no match); 10 earlier "no match" results were
  reused, not re-asked; full TMDB detail for 2. Wikidata items came only through TMDB's links. For the 15 films with no link, I also
  asked Wikidata which item carries each IMDb id (P345, the audit's suggested fix): **none exists**. The 1890s gaps are real absences
  in TMDB and Wikidata, not something the pipeline lost.
- **Language, as labelled, not inferred**: TMDB gives three silent films `original_language: en`, while its own spoken-language
  field says "No Language" for two of them. That conflict is recorded as **disputed**. The scorer's language component reads the
  `en` label, so *Miss Jerry* gets "Same original language (en)" as a reason. That reason comes from TMDB's label; nothing in this
  batch inferred it.

## 4. Can they be recommended? (same 249-film pool, scorer fixed)

Three fresh builds with the unchanged builder and model revision: **B0** = copy as-is (231 films), **B1** = + the 18 films with IMDb
data only (249), **B2** = the same 249 after enrichment (B1 and B2 pools verified identical).

| The 18 batch films | B1 (IMDb only) | B2 (enriched) |
|---|---|---|
| scoreable at all | 18 | 18 |
| usable plot | 0 | 1 |
| content-ready (usable plot + another content signal) | 0 | 1 |
| …with a specific signal (subgenre/keyword/theme), not just broad genres | 0 | 1 |
| specific signals: subgenres / keywords / themes | 0 / 0 / 0 | 3 / 2 / 1 |

15 of the 18 are scored on only 4 components, none of them content (broad IMDb genre, decade, runtime/format, rating profile).

**Top five per anchor: no 1890s film enters, before or after enrichment.** Best placements in B2 (of 249):
*Miss Jerry* #50 for *Patchwork Girl* (B1: #119) and #71 for *Tillie* (B1: #149); *The Corbett-Fitzsimmons Fight* #62 for *Coletti*.

**More films vs. better descriptions:**
- **Adding** the 18 (B0→B1) changed existing top fives even though none of the 18 entered them. *Coletti* lost *A Countess from
  Hong Kong* and *Oscar* and gained *Father Came Too!* and *The Chaplin Revue*; *Patchwork Girl* and *Tillie* reordered. The runtime and
  rating components are standardised across the whole pool, so new films shift everyone's scores. Pool-wide side effects like this
  should be expected whenever films are imported.
- **Describing** them (B1→B2) moved the batch films' own ranks in both directions. *Miss Jerry* rose for all three anchors
  (233→210, 119→50, 149→71). The two fight films rose for *Patchwork Girl* and *Tillie* (e.g. 247→110) but **fell** for *Coletti*
  (#15→#62 and #24→#66) once they were described as boxing documentaries. With IMDb data only, its
  match rested on rating and runtime alone, so the thinner record had **overstated** the fit. Existing top fives barely moved (one
  swap at #5 for *Coletti*).
- What drives the batch films' best matches is still mostly **runtime/format and rating profile**, plus "silent film" as a shared
  subgenre. Plot similarity to these comedies is low (0.11–0.18), as it should be.

## 5. Films you could judge (spoiler-free)

None is a recommendation the system would make; they are the three best-described films of the decade, shown so you can judge
whether the evidence is right.

- ***The Corbett-Fitzsimmons Fight*** (1897, 100 min, Documentary/Sport). TMDB: filmed in 1897 with three cameras and widescreen 63 mm
  film, the earliest known feature-length film; about a quarter survives. Keywords: boxing, boxing match, silent film. It ranks #62 for
  *Where Is Coletti?*, matched on runtime/format and rating profile; it shares no genre with that comedy.
- ***Miss Jerry*** (1894, 45 min, Romance). "The adventures of a female reporter in the 1890s." Keywords include **lost film**:
  no copy is known to survive, so it cannot be watched. It ranks #50 for *The Patchwork Girl of Oz* on language/country (TMDB `en`, US)
  and rating profile.
- ***Jeffries-Sharkey Contest*** (1899, 135 min, Documentary/Sport). "Twenty-five round fight." Plot too short to be usable. It ranks
  #66 for *Coletti*, again on runtime/format.

## 6. Gaps and what this suggests

- **Unresolved gaps**: 15 films have no TMDB match and no Wikidata item; 14 lack an IMDb runtime and director; 15 lack principal cast.
  No DoesTheDogDie or Cinemorgue data for any. The 10 earlier TMDB "no match" results were reused, not re-asked.
- **Watchability is missing as a signal.** *Miss Jerry* is a lost film, and most 1890s titles survive only partly or as fragments. A
  recommender for early cinema needs a "survives / lost / fragment" fact before ranking. TMDB's `lost film` keyword is one source;
  none is used today.
- **The 1890s are the wrong place to test recommendability.** They are almost entirely actualities, with nearly no descriptive data
  anywhere. The **1910s** fit better: 12,944 unwatched features, and the three anchors are from that decade. A next batch of 25 from the
  1910s, by the same rules, would test the question with films that have stories and sources. That is a suggestion only, not
  something I ran.

## 7. Left in place

`film_completion_v2_decade1` and the SQLite clone (scratchpad) are kept so these results can be inspected. Neither is used by the
pilot. Drop the copy with `dropdb -U film_completion_admin -h localhost film_completion_v2_decade1` (PostgreSQL 16 tools) when no
longer needed.

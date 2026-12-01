# Decade enrichment — batch 2 checkpoint (1910s features)

2026-12-01. `python -m pipeline.postgres.decade_batch run <work_dir> --batch 2 --decade 1910`; numbers in
`pipeline/postgres/decade_batch2/report.json`, selection in `.../manifest.json`, Wikidata replies in `.../provenance/`.

**Isolation.** Written only to `film_completion_v2_decade2` (fresh copy, identical to production at the start) and a new SQLite clone.
The 1890s copy (`film_completion_v2_decade1`) is untouched. Production checked before/after: catalog 2,591, watch sessions 2,358,
34 review items / 23 marks / 16 revealed, 264 identity rows, 12 feature builds, acquisition SQLite size/mtime: **unchanged**. Scorer, weights
and builder code unchanged. Batch 13 paused. Nothing pushed.

## 1. Fairness check: rebuilt control vs. the frozen live build

Same pool (231), same scorer, for all three anchors: **every film has the same rank and the same score** (largest score difference
0.0) in the rebuilt control and in the frozen live build `pg_watched_v12_ddd_mood_fix_20261003`. 134 coverage rows differ between the
two builds (text, keyword, language/country, extended genres for 16–17 titles, and 35 death-content rows). All 134 belong to
watched films or TV titles (checked); none touches a ranked candidate or anchor, so every rank change below comes from the batch, not from the rebuild.

## 2. The batch

25 of 12,944 unwatched 1910s features, same fixed hash order as batch 1. None was already in the pilot. Origins: Italy, Germany,
the US, Denmark, Japan, and one Yiddish-language film. Anchors unchanged: *Where Is Coletti?* (1913), *The Patchwork Girl of Oz* (1914),
*Tillie's Punctured Romance* (1914).

## 3. Coverage (25 titles; IMDb canonical, others labelled)

| Field | IMDb only | enriched | source |
|---|---|---|---|
| IMDb genres / runtime / director / principal cast / rating | 15 / 7 / 22 / 22 / 3 | same | IMDb |
| TMDB match | 0 | 11 | TMDB |
| **Plot** (overview) — any / usable (≥ 80 chars) | 0 / 0 | **9 / 7** | TMDB |
| **Tagline** (counted separately) | 0 | 0 | TMDB |
| TMDB genres / keywords | 0 / 0 | 9 / 4 | TMDB |
| Wikidata item / genres / themes | 0 | 15 / 12 / 0 | Wikidata (8 via TMDB's link, **7 via IMDb id P345**) |
| DoesTheDogDie / Cinemorgue | 0 | 0 | cache / local dump |

- The Wikidata IMDb-id lookup (the fix suggested by the *Stuff* audit) found **7 items TMDB does not link**. In this decade it
  doubles the Wikidata coverage.
- **No title has a specific subject.** All genre labels are broad (Drama, Comedy, Crime, "drama film", "fiction film",
  "documentary film") or period ("silent film"). No themes. The 4 keyword-bearing films carry "lost film" (3) and "white slavery" (1),
  **but none reaches the scorer**. Its keyword vector keeps only the 500 most common keywords in the catalog, and these rank about
  1,300th and 4,000th. They are stored but unused, the same "stored but not scored" class the audit looked for.
- **Silent-film language**: TMDB gives every one of its 11 matched films an `original_language` (`en`, `de`, …), while its spoken-language
  field says "No Language" for 6. The scorer reads the `original_language` label, but a silent film has no spoken language (at most
  intertitles), so the label is not evidence of spoken English. All 11 are flagged **disputed/unverified**; nothing was inferred.

## 4. Scoreable vs. worth recommending (same 256-film pool for IMDb-only and enriched)

| 25 batch films | IMDb only | enriched |
|---|---|---|
| scoreable at all | 25 | 25 |
| usable plot (overview only; taglines separate) | 0 | 7 |
| content-ready (usable plot + another content signal) | 0 | 7 |
| …with a **specific** shared-subject signal (keyword in the scorer's vocabulary, theme, or a subgenre beyond broad/period) | 0 | **0** |

**What the rankings did:**
- ***Patchwork Girl* and *Tillie*: batch films take the whole top five, in both IMDb-only and enriched builds.** The five are scored
  on only **2 of 11 components**: the same decade, and a similar runtime/format. The live score is the average over the components a
  pair *has*. A film with almost no data that happens to match on decade and runtime therefore averages near 0.8 and outranks every
  well-described film. Enrichment cannot fix this, because these films have no TMDB or Wikidata record to add. This is the clearest
  case yet that **scoreable is not worth recommending**.
- ***Where Is Coletti?***: the new #2 is *A Trip Through China* with IMDb data only (decade + runtime, 4 components). It becomes *Das
  Auge des Götzen* once enriched (7 components), on TMDB's "de" language label, German origin and decade. No shared subject either way.
- The 7 content-ready films sit at #7–#21 for their best anchor. Every top reason is the language label, country, decade or "silent
  film". Plot similarity to the anchors is 0.03–0.31.

## 5. Survival and viewing access (five most promising picks)

| Film (best anchor, rank) | Survival | Viewing access |
|---|---|---|
| *Day Dreams* (1919; *Tillie*, #7) | Wikipedia: **lost**. Silent Era: status **unknown** (sources disagree) | none |
| *Your Obedient Servant* (1917; *Patchwork Girl*, #15) | 1917 film: **unknown**. Its footage was re-edited into Vitagraph's *Black Beauty* (1921), of which 3–4 of 7 reels survive at the Library of Congress (16 mm) | none found |
| *A Fallen Idol* (1919; *Patchwork Girl*, #16) | Wikipedia: **lost**. Silent Era: **unknown** | none |
| *The Heart of Lincoln* (1915; *Patchwork Girl*, #18) | **Survives**: the only known copy (16 mm, the 1922 recut, about 65 min) was found at Historic Films Archive (Greenport, NY) and digitised. Restoration/LoC donation not yet confirmed | **clips only** on the archive's YouTube channel. No verified full viewing link |
| *A Trip Through China* (1915–17; *Coletti*, #21) | **Survives incomplete**: a 108-min copy restored by the Chinese Taipei Film Archive (2013), and an 18-min tinted reel preserved from the New Zealand Film Archive. Archives call both "far from complete" | **verified**: the 18-min fragment streams free at the National Film Preservation Foundation |

TMDB's "lost film" keyword marks three other batch films (*Fear Not*, *The Redhead*, *Die toten Augen*). It was not used for ranking.

## 6. Suggestions

**None qualifies** as a recommendation with a concrete reason and a watchable copy. The films that survive match the anchors only on
period/production labels, and the one with the best story-level fit (*Day Dreams*: comedy, plot similarity 0.29 to *Tillie*) is
reported lost.

If you want something from the decade anyway, offered as a period piece and not as a match: ***A Trip Through China*** (18-min
fragment). It is a travelogue of the young Chinese Republic: Shanghai races, ceremonies at the Temple of Heaven, Peking palaces. Watch it
at the [NFPF screening room](https://www.filmpreservation.org/preserved-films/screening-room/a-trip-through-china). The ranker
placed it near *Where Is Coletti?* only for being a 1910s film of similar length.

## 7. What this suggests (not done)

1. **A minimum-evidence rule for eligibility** before any imported film can be recommended, at least plot + one other content family
   (the rule already used in the content comparison). Without it, thin records take over top fives as soon as early films are imported.
   This is an eligibility rule, not a weight change, and should be tested in isolation first.
2. **Watchability as a recorded fact** (lost / fragment / survives without access / verified copy), sourced and labelled. Survival claims
   disagree between sources (Wikipedia vs Silent Era), so the record needs per-source values, not one flag.
3. **Resolve Wikidata by IMDb id** for films TMDB does not link: 7 of 17 found here. Low cost, real gain.
4. **Keyword vocabulary**: rare but meaningful keywords ("lost film", "white slavery") never reach the scorer. Worth revisiting
   only with a feature-build change, which needs separate authorisation.

## Sources (survival / access)
[Day Dreams — Wikipedia](https://en.wikipedia.org/wiki/Day_Dreams_(1919_film)) ·
[Day Dreams — Silent Era](https://silentera.com/PSFL/data/D/DayDreams1919.html) ·
[Your Obedient Servant — Wikipedia](https://en.wikipedia.org/wiki/Your_Obedient_Servant_(film)) ·
[Black Beauty (1921) — Wikipedia](https://en.wikipedia.org/wiki/Black_Beauty_(1921_film)) ·
[Black Beauty — Silent Era](https://silentera.com/PSFL/data/B/BlackBeauty1921.html) ·
[Black Beauty — TCM](https://tcm.com/tcmdb/title/491528/black-beauty) ·
[A Fallen Idol — Wikipedia](https://en.wikipedia.org/wiki/A_Fallen_Idol) ·
[A Fallen Idol — Silent Era](https://silentera.com/PSFL/data/F/FallenIdol1919.html) ·
[The Heart of Lincoln — Smithsonian](https://www.smithsonianmag.com/smart-news/intern-finds-only-known-surviving-copy-of-the-heart-of-lincoln-a-silent-film-thought-to-be-lost-to-history-180986041/) ·
[The Heart of Lincoln — NBC News](https://nbcnews.com/pop-culture/pop-culture-news/silent-film-feared-lost-100-years-found-intern-going-old-boxes-long-is-rcna190830) ·
[The Heart of Lincoln — Dan's Papers](https://danspapers.com/2025/02/lost-lincoln-silent-film-greenport) ·
[A Trip Through China — NFPF](https://www.filmpreservation.org/preserved-films/screening-room/a-trip-through-china)

# Decade batch 3 (1920s) and the viewing-label fix — 2026-12-01

Isolated copy `film_completion_v2_decade3` (new). The 1890s and 1910s copies are untouched. Production, live scores, watch history and
both blind reviews: unchanged (checked before and after). Migrations 052/053 were applied to this copy only; none is on production. Not pushed.
Files: `pipeline/postgres/decade_batch3/` (`report.json`, `manifest.json`, `relations_and_eligibility.json`, `watchability.json`, provenance).

## 1. Viewing labels (staging, commit `7c7ec3c`)

Each viewing record now carries a completeness value: `complete | cut | fragment | unknown`. The card says exactly what is known:

| Case | Label | Button |
|---|---|---|
| copy known to be complete | **Verified complete copy** | Watch |
| link checked, completeness not known (*Scarecrow of Oz*: 55 of 59 min, sources disagree) | **Viewing link verified · completeness unknown** | Watch |
| a known cut (*The Wizard of Oz*, 1925: the 85-min cut edition of a 93-min film) | **Viewing link verified · cut version** | Watch |
| fragment (*A Trip Through China*: one 18-min reel of 10) | **Fragment** | **Watch fragment** |
| no checked link / not checked | **No link found** / **Not checked** | none |

The staging screenshot `docs/qa/related_films/oz_patchwork_girl.png` shows the updated Oz cards.

## 2. The 1920s batch

25 of 22,071 unwatched 1920s features, chosen by the same fixed hash order. None was already in the pilot. They come from Italy, Japan,
the US, Spain, Germany, France and Hungary. Anchors use the same rule as before: *Where Is Coletti?*, *The Patchwork Girl of Oz*,
*Tillie's Punctured Romance*.

- **Fair comparison:** the rebuilt control reproduces the frozen live build exactly (every rank, score difference 0).
- **Enrichment** (cache first, providers for gaps):

  | Field | Result (of 25) |
  |---|---|
  | TMDB matches | 13 |
  | Overview / usable overview (≥ 80 chars) | 10 / 7 |
  | Taglines | 0 |
  | Wikidata items | 12 (3 found only by the IMDb-id lookup) |
  | Wikidata genres / themes | 11 / 1 |

### Useful descriptions

| | IMDb only | enriched |
|---|---|---|
| pass the minimum-evidence rule (usable plot + another content family) | 0 | **7** |
| …with a specific subject (not a broad genre, period tag or production fact) | 0 | **2**: *The Great Circus Mystery* ("circus film"), *The Luck of the Navy* (theme "seamanship") |

Two classifier corrections came out of this batch. "Historical film" now counts as a broad genre (it is History under another name). The
keyword "woman director" now counts as a production fact, not a shared subject. TMDB labels several silent films with a language
(`de`, `it`, `en`…; one is "xx", no language). These labels are flagged as unverified and nothing is inferred from them.

### Documented relationships

- **Wikidata relationship data exists for 2 of 25:** *Hearts Aflame* is based on the novel *Timber*, and *The Luck of the Navy* on a play.
- **0 batch films link to any watched film, or to any other film in the catalog.** A targeted catalog check found no watched *Arsène
  Lupin*, *I promessi sposi / The Betrothed*, *Luck of the Navy* or *Timber* film to connect to.

### Rankings

- **No thin-record takeover this decade.** The anchors are from 1913–14, so a 1920s film can't win on "same decade + similar runtime".
  No batch film enters the *Patchwork Girl* or *Tillie* top fives. *Tillie*'s #4–#5 change between builds, through pool-wide standardisation.
- ***The Street* (1923) enters *Where Is Coletti?*'s top five (#4)** on the German language label, German origin and rating profile. It shares
  no subject with the anchor.

## 3. Picks with a concrete connection and a checked viewing link

**None qualifies**, so the list is left empty. The only two batch films with a specific shared subject both fail on viewing:

| Film | Shared subject with watched films | Survival | Viewing |
|---|---|---|---|
| *The Great Circus Mystery* (1925, serial) | keyword "circus": *The Circus* (1928), *La Strada*, *The Greatest Show on Earth*… | **presumed lost** (Silent Era; Wikipedia; TMDB "lost film"); only lobby cards survive | No link found |
| *The Luck of the Navy* (1927) | theme "seamanship": *To Have and Have Not*, *Jaws*, *Ghost Ship* (a thin link) | **unknown** (Silent Era) | No link found |

## 4. What this suggests

- Three decades in, enrichment reliably adds descriptions (7 of 25 here), but **documented relationships for early films are rare**:
  2 of 25 carry any relationship data, and none of those links to another film in the catalog. For early cinema, Related films will mostly
  say "No documented links in this catalog" unless the catalog layer grows.
- Most watched-to-unwatched links (30 found earlier) are modern sequels and remakes. Early-film picks will need either more catalog facts
  (series, studio cycles, adaptations), or a different kind of connection, such as director or performer, kept apart from relationships and labelled as such.

Sources: [The Great Circus Mystery — Silent Era](https://www.silentera.com/PSFL/data/G/GreatCircusMystery1925.html) ·
[The Great Circus Mystery — Wikipedia](https://en.wikipedia.org/wiki/The_Great_Circus_Mystery) ·
[The Luck of the Navy — Silent Era](https://silentera.com/PSFL/data/L/LuckOfTheNavy1927.html) ·
[The Luck of the Navy — Wikipedia](https://en.wikipedia.org/wiki/The_Luck_of_the_Navy_(film))

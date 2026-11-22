# Ranking review: live score vs. a content-focused comparison

Read-only. Generated 2026-11-22 from feature build `pg_watched_v12_ddd_mood_fix_20261003`, **films view, unwatched pool**. Nothing here changes scoring, the feature build or any stored data.

## How to read this

- **Live** = what the pilot shows today: an equal-weight average over the (up to 11) scored components available for the pair, including metadata (language, country, decade, runtime/format, ratings/popularity).
- **Content** = an equal-weight average over four content signals, only those available for the pair: plot/overview text (TMDB overview), genres (IMDb and TMDB/Wikidata, averaged), TMDB keywords, Wikidata themes.
- Both rank the **same eligible candidates** (231 of 233 unwatched films; excluded: Gods Unknown (Canceled), Sugar Bandits (Planned)).
- A missing signal is **left out** of the average, never counted as zero. So a title with one signal can score high on content from that one number. ⚠ marks results that rest on partial signals; the third table re-ranks on level ground (only candidates that have every signal the anchor has).

## Camille (1936)

**Signal coverage** (how many of the 231 eligible candidates have each signal):

| Signal | Anchor has it | Candidates where it is usable for the pair |
|---|---|---|
| plot/overview text | yes | 229 |
| genres (IMDb + TMDB/Wikidata) | yes | 231 |
| TMDB keywords | yes | 182 |
| Wikidata themes | yes | 75 |

Candidates with every signal the anchor has: **71** of 231. Overlap of the live top 5 with the content top 5: **0**.

**At a glance.** The live top five sit at content ranks 16, 63, 14, 35, 38 of 231; the content top five sit at live ranks 230, 10, 149, 27, 22 of 231.

### Live top five

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **Zoo in Budapest** (1933) ⚠ | 1 / 0.65 (9 comp.) | 16 / 0.40 (3 of 4) | 0.24 | 0.95 | 0.00 | — | themes (candidate) |
| 2 | **The Toast of New York** (1937) ⚠ | 2 / 0.61 (9 comp.) | 63 / 0.19 (3 of 4) | 0.14 | 0.43 | 0.00 | — | themes (candidate) |
| 3 | **Vigil in the Night** (1940) ⚠ | 3 / 0.60 (9 comp.) | 14 / 0.41 (3 of 4) | 0.33 | 0.89 | 0.00 | — | themes (candidate) |
| 4 | **Miss Tatlock's Millions** (1948) ⚠ | 4 / 0.59 (8 comp.) | 35 / 0.31 (2 of 4) | 0.26 | 0.36 | — | — | keywords (candidate); themes (candidate) |
| 5 | **Plaza Suite** (1971) ⚠ | 5 / 0.59 (9 comp.) | 38 / 0.30 (3 of 4) | 0.20 | 0.71 | 0.00 | — | themes (candidate) |

### Content top five (all eligible candidates)

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **The Last Egyptian** (1914) ⚠ | 230 / -0.17 (4 comp.) | 1 / 0.82 (1 of 4) | — | 0.82 | — | — | plot (candidate); keywords (candidate); themes (candidate) |
| 2 | **I Take This Woman** (1931) ⚠ | 10 / 0.53 (8 comp.) | 2 / 0.59 (2 of 4) | 0.23 | 0.95 | — | — | keywords (candidate); themes (candidate) |
| 3 | **The Price of Love** (1970) ⚠ | 149 / 0.24 (7 comp.) | 3 / 0.55 (2 of 4) | 0.11 | 1.00 | — | — | keywords (candidate); themes (candidate) |
| 4 | **The Divine Sinner** (1928) ⚠ | 27 / 0.47 (8 comp.) | 4 / 0.53 (2 of 4) | 0.30 | 0.76 | — | — | keywords (candidate); themes (candidate) |
| 5 | **No One Man** (1932) ⚠ | 22 / 0.49 (9 comp.) | 5 / 0.49 (3 of 4) | 0.40 | 0.67 | 0.41 | — | themes (candidate) |

### Content top five among candidates with full signal coverage

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **Interview with the Vampire: The Vampire Chronicles** (1994) | 32 / 0.45 (10 comp.) | 46 / 0.27 (4 of 4) | 0.36 | 0.44 | 0.29 | 0.00 | none |
| 2 | **The Gay Bride** (1934) | 58 / 0.40 (10 comp.) | 48 / 0.27 (4 of 4) | 0.37 | 0.20 | 0.50 | 0.00 | none |
| 3 | **Monsieur Verdoux** (1947) | 25 / 0.48 (11 comp.) | 72 / 0.17 (4 of 4) | 0.38 | 0.30 | 0.00 | 0.00 | none |
| 4 | **Dracula** (1992) | 63 / 0.40 (10 comp.) | 79 / 0.16 (4 of 4) | 0.27 | 0.39 | 0.00 | 0.00 | none |
| 5 | **Lifeboat** (1944) | 38 / 0.43 (11 comp.) | 82 / 0.16 (4 of 4) | 0.19 | 0.45 | 0.00 | 0.00 | none |

### What changes because a signal is missing

- 5 of the content top 5 (The Last Egyptian; I Take This Woman; The Price of Love; The Divine Sinner; No One Man) rank on fewer signals than the anchor has, because the candidate itself lacks some.
- Not in the top 5 among candidates with full signal coverage: The Last Egyptian; I Take This Woman; The Price of Love; The Divine Sinner; No One Man -- their place depends on a missing signal.
- Averaging only the signals that exist lets thinly-covered titles rank first on content: The Last Egyptian (1 signal); I Take This Woman (2 signals); The Price of Love (2 signals); The Divine Sinner (2 signals). A high content score from one or two signals is weaker evidence than a moderate score from all 4.
- Current top-5 results whose content score rests on only 1-2 signals: Miss Tatlock's Millions.

## Night Creatures (1962)

**Signal coverage** (how many of the 231 eligible candidates have each signal):

| Signal | Anchor has it | Candidates where it is usable for the pair |
|---|---|---|
| plot/overview text | yes | 229 |
| genres (IMDb + TMDB/Wikidata) | yes | 231 |
| TMDB keywords | **no** | 0 |
| Wikidata themes | **no** | 0 |

Candidates with every signal the anchor has: **229** of 231. Overlap of the live top 5 with the content top 5: **0**.

**At a glance.** The live top five sit at content ranks 103, 73, 225, 80, 149 of 231; the content top five sit at live ranks 59, 170, 178, 147, 8 of 231.

### Live top five

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **Bitter Harvest** (1963) | 1 / 0.68 (8 comp.) | 103 / 0.21 (2 of 4) | 0.13 | 0.29 | — | — | keywords (anchor); themes (anchor) |
| 2 | **The Big Day** (1960) | 2 / 0.67 (8 comp.) | 73 / 0.24 (2 of 4) | 0.19 | 0.29 | — | — | keywords (anchor); themes (anchor) |
| 3 | **Father Came Too!** (1964) | 3 / 0.57 (8 comp.) | 225 / 0.05 (2 of 4) | 0.10 | 0.00 | — | — | keywords (anchor); themes (anchor) |
| 4 | **Account Rendered** (1957) | 4 / 0.57 (8 comp.) | 80 / 0.23 (2 of 4) | 0.19 | 0.28 | — | — | keywords (anchor); themes (anchor) |
| 5 | **A Night of Terror** (1937) | 5 / 0.53 (8 comp.) | 149 / 0.15 (2 of 4) | 0.04 | 0.27 | — | — | keywords (anchor); themes (anchor) |

### Content top five (all eligible candidates)

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **The Last Egyptian** (1914) ⚠ | 59 / 0.37 (4 comp.) | 1 / 0.67 (1 of 4) | — | 0.67 | — | — | plot (candidate); keywords (anchor); themes (anchor) |
| 2 | **The Magnificent Seven** (2016) | 170 / 0.12 (8 comp.) | 2 / 0.46 (2 of 4) | 0.32 | 0.59 | — | — | keywords (anchor); themes (anchor) |
| 3 | **King Arthur** (2004) | 178 / 0.11 (8 comp.) | 3 / 0.42 (2 of 4) | 0.28 | 0.57 | — | — | keywords (anchor); themes (anchor) |
| 4 | **Star Trek: First Contact** (1996) | 147 / 0.19 (8 comp.) | 4 / 0.40 (2 of 4) | 0.14 | 0.66 | — | — | keywords (anchor); themes (anchor) |
| 5 | **Captain Kidd** (1945) | 8 / 0.51 (8 comp.) | 5 / 0.39 (2 of 4) | 0.35 | 0.42 | — | — | keywords (anchor); themes (anchor) |

### Content top five among candidates with full signal coverage

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **The Magnificent Seven** (2016) | 170 / 0.12 (8 comp.) | 2 / 0.46 (2 of 4) | 0.32 | 0.59 | — | — | keywords (anchor); themes (anchor) |
| 2 | **King Arthur** (2004) | 178 / 0.11 (8 comp.) | 3 / 0.42 (2 of 4) | 0.28 | 0.57 | — | — | keywords (anchor); themes (anchor) |
| 3 | **Star Trek: First Contact** (1996) | 147 / 0.19 (8 comp.) | 4 / 0.40 (2 of 4) | 0.14 | 0.66 | — | — | keywords (anchor); themes (anchor) |
| 4 | **Captain Kidd** (1945) | 8 / 0.51 (8 comp.) | 5 / 0.39 (2 of 4) | 0.35 | 0.42 | — | — | keywords (anchor); themes (anchor) |
| 5 | **Star Trek: Generations** (1994) | 141 / 0.21 (8 comp.) | 6 / 0.39 (2 of 4) | 0.29 | 0.48 | — | — | keywords (anchor); themes (anchor) |

### What changes because a signal is missing

- The anchor itself has no TMDB keywords, Wikidata themes, so for EVERY candidate that signal is unavailable and the content comparison rests on plot/overview text, genres (IMDb + TMDB/Wikidata) only.
- 1 of the content top 5 (The Last Egyptian) rank on fewer signals than the anchor has, because the candidate itself lacks some.
- Not in the top 5 among candidates with full signal coverage: The Last Egyptian -- their place depends on a missing signal.
- With only 2 content signals available for this anchor, the current top 5 sit at content ranks 103, 73, 225, 80, 149 of 231: their live rank therefore rests mostly on the non-content components (language, country, decade, runtime/format, ratings), not on plot or genre overlap.

## Another Round (2020)

**Signal coverage** (how many of the 231 eligible candidates have each signal):

| Signal | Anchor has it | Candidates where it is usable for the pair |
|---|---|---|
| plot/overview text | yes | 229 |
| genres (IMDb + TMDB/Wikidata) | yes | 231 |
| TMDB keywords | yes | 182 |
| Wikidata themes | yes | 75 |

Candidates with every signal the anchor has: **71** of 231. Overlap of the live top 5 with the content top 5: **0**.

**At a glance.** The live top five sit at content ranks 87, 132, 20, 126, 148 of 231; the content top five sit at live ranks 133, 124, 119, 231, 142 of 231.

### Live top five

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **Frankenstein** (2025) ⚠ | 1 / 0.43 (10 comp.) | 87 / 0.19 (3 of 4) | 0.19 | 0.37 | 0.00 | — | themes (candidate) |
| 2 | **The Menu** (2022) ⚠ | 2 / 0.42 (10 comp.) | 132 / 0.14 (3 of 4) | 0.10 | 0.32 | 0.00 | — | themes (candidate) |
| 3 | **A King in New York** (1957) ⚠ | 3 / 0.38 (10 comp.) | 20 / 0.30 (3 of 4) | 0.00 | 0.91 | 0.00 | — | themes (candidate) |
| 4 | **Michael** (2026) | 4 / 0.38 (11 comp.) | 126 / 0.14 (4 of 4) | 0.15 | 0.43 | 0.00 | 0.00 | none |
| 5 | **Sinners** (2025) ⚠ | 5 / 0.38 (10 comp.) | 148 / 0.11 (3 of 4) | 0.16 | 0.09 | 0.09 | — | themes (candidate) |

### Content top five (all eligible candidates)

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **Bitter Harvest** (1963) ⚠ | 133 / 0.07 (8 comp.) | 1 / 0.48 (2 of 4) | 0.24 | 0.71 | — | — | keywords (candidate); themes (candidate) |
| 2 | **A Perfect Crime** (1921) ⚠ | 124 / 0.08 (8 comp.) | 2 / 0.43 (2 of 4) | 0.12 | 0.74 | — | — | keywords (candidate); themes (candidate) |
| 3 | **The Big Day** (1960) ⚠ | 119 / 0.10 (8 comp.) | 3 / 0.43 (2 of 4) | 0.15 | 0.71 | — | — | keywords (candidate); themes (candidate) |
| 4 | **The Last Egyptian** (1914) ⚠ | 231 / -0.37 (4 comp.) | 4 / 0.41 (1 of 4) | — | 0.41 | — | — | plot (candidate); keywords (candidate); themes (candidate) |
| 5 | **Yu nu qin qing** (1970) ⚠ | 142 / 0.05 (8 comp.) | 5 / 0.41 (2 of 4) | 0.21 | 0.60 | — | — | keywords (candidate); themes (candidate) |

### Content top five among candidates with full signal coverage

| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |
|---|---|---|---|---|---|---|---|---|
| 1 | **Peggy Sue Got Married** (1986) | 31 / 0.29 (11 comp.) | 50 / 0.24 (4 of 4) | 0.22 | 0.72 | 0.00 | 0.00 | none |
| 2 | **Monsieur Verdoux** (1947) | 27 / 0.31 (11 comp.) | 55 / 0.23 (4 of 4) | 0.17 | 0.74 | 0.00 | 0.00 | none |
| 3 | **Black Knight** (2001) | 100 / 0.13 (11 comp.) | 73 / 0.20 (4 of 4) | 0.21 | 0.39 | 0.00 | 0.20 | none |
| 4 | **The Gay Bride** (1934) | 171 / -0.00 (10 comp.) | 79 / 0.20 (4 of 4) | 0.23 | 0.55 | 0.00 | 0.00 | none |
| 5 | **Interview with the Vampire: The Vampire Chronicles** (1994) | 29 / 0.30 (10 comp.) | 81 / 0.19 (4 of 4) | 0.38 | 0.38 | 0.00 | 0.00 | none |

### What changes because a signal is missing

- 5 of the content top 5 (Bitter Harvest; A Perfect Crime; The Big Day; The Last Egyptian; Yu nu qin qing) rank on fewer signals than the anchor has, because the candidate itself lacks some.
- Not in the top 5 among candidates with full signal coverage: Bitter Harvest; A Perfect Crime; The Big Day; The Last Egyptian; Yu nu qin qing -- their place depends on a missing signal.
- Averaging only the signals that exist lets thinly-covered titles rank first on content: Bitter Harvest (2 signals); A Perfect Crime (2 signals); The Big Day (2 signals); The Last Egyptian (1 signal); Yu nu qin qing (2 signals). A high content score from one or two signals is weaker evidence than a moderate score from all 4.


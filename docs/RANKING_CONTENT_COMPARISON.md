# Ranking review: live score vs. a content-focused alternative with a minimum evidence rule

Read-only. Generated 2026-11-23 from feature build `pg_watched_v12_ddd_mood_fix_20261003`, **films view, unwatched pool**: the same **231 eligible films** the pilot ranks (233 in the catalog; excluded: Gods Unknown (TMDB Canceled), Sugar Bandits (TMDB Planned)). Nothing here changes scoring, the feature build or any stored data.

## Method

- **Live** = the score the pilot shows: equal-weight average over the (up to 11) scored components available for the pair, including metadata (language, country, decade, runtime/format, ratings/popularity).
- **Content** = equal-weight average over the available content families: plot/overview text; genres; TMDB keywords; Wikidata themes. IMDb genres and TMDB/Wikidata genres are **one family** (their values are averaged for the score) but are shown separately with their sources.
- **Minimum evidence rule**: plot must be available for the pair AND at least one other content family (genres, keywords or themes); IMDb and TMDB/Wikidata genres are one family for the rule but keep separate source labels.
- **Missing is not zero.** *missing* means the signal could not be compared for that pair (left out of the average); *0.00 (no overlap)* means it was compared and nothing was shared.
- To tell exclusion from scoring, three lists per anchor: the live top five over all eligible films; the live top five among only the qualifying films (the same live scores, rule applied); and the content top five among the qualifying films. If the first two differ, the rule changed the list; if the last two differ, scoring did.

## Camille (1936)

**Rule outcome:** 229 of 231 candidates qualify; **2 fail** (2 with no plot text for the pair, 0 with plot but no other family). For context, requiring plot plus *two* other families would leave 186.

**Where the change comes from:** exclusion — the live top five and the live top five among qualifying share **5 of 5**; scoring — the live top five among qualifying and the content top five share **0 of 5**.

| Signal | Anchor has it | Candidates where it is usable for the pair |
|---|---|---|
| plot/overview text | yes | 229 |
| genres (IMDb + TMDB/Wikidata) | yes | 231 |
| TMDB keywords | yes | 182 |
| Wikidata themes | yes | 75 |

### Live top five (all eligible films)

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Zoo in Budapest** (1933) | 1 / 1 | 15 / 0.40 (3 of 4 families) | 0.24 | 1.00 | 0.89 | 0.00 (no overlap) | *missing* |
| 2 | **The Toast of New York** (1937) | 2 / 2 | 62 / 0.19 (3 of 4 families) | 0.14 | 0.41 | 0.45 | 0.00 (no overlap) | *missing* |
| 3 | **Vigil in the Night** (1940) | 3 / 3 | 13 / 0.41 (3 of 4 families) | 0.33 | 1.00 | 0.77 | 0.00 (no overlap) | *missing* |
| 4 | **Miss Tatlock's Millions** (1948) | 4 / 4 | 34 / 0.31 (2 of 4 families) | 0.26 | 0.50 | 0.22 | *missing* | *missing* |
| 5 | **Plaza Suite** (1971) | 5 / 5 | 37 / 0.30 (3 of 4 families) | 0.20 | 0.82 | 0.60 | 0.00 (no overlap) | *missing* |

### Live top five among qualifying films

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Zoo in Budapest** (1933) | 1 / 1 | 15 / 0.40 (3 of 4 families) | 0.24 | 1.00 | 0.89 | 0.00 (no overlap) | *missing* |
| 2 | **The Toast of New York** (1937) | 2 / 2 | 62 / 0.19 (3 of 4 families) | 0.14 | 0.41 | 0.45 | 0.00 (no overlap) | *missing* |
| 3 | **Vigil in the Night** (1940) | 3 / 3 | 13 / 0.41 (3 of 4 families) | 0.33 | 1.00 | 0.77 | 0.00 (no overlap) | *missing* |
| 4 | **Miss Tatlock's Millions** (1948) | 4 / 4 | 34 / 0.31 (2 of 4 families) | 0.26 | 0.50 | 0.22 | *missing* | *missing* |
| 5 | **Plaza Suite** (1971) | 5 / 5 | 37 / 0.30 (3 of 4 families) | 0.20 | 0.82 | 0.60 | 0.00 (no overlap) | *missing* |

### Content top five among qualifying films

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **I Take This Woman** (1931) | 10 / 10 | 1 / 0.59 (2 of 4 families) | 0.23 | 1.00 | 0.89 | *missing* | *missing* |
| 2 | **The Price of Love** (1970) | 149 / 149 | 2 / 0.55 (2 of 4 families) | 0.11 | 1.00 | *missing* | *missing* | *missing* |
| 3 | **The Divine Sinner** (1928) | 27 / 27 | 3 / 0.53 (2 of 4 families) | 0.30 | 1.00 | 0.52 | *missing* | *missing* |
| 4 | **No One Man** (1932) | 22 / 22 | 4 / 0.49 (3 of 4 families) | 0.40 | 0.71 | 0.63 | 0.41 | *missing* |
| 5 | **Bitter Harvest** (1963) | 99 / 99 | 5 / 0.48 (2 of 4 families) | 0.29 | 0.71 | 0.63 | *missing* | *missing* |

### Notes

- Current top-5 results whose content score rests on only 1-2 signals: Miss Tatlock's Millions.
- 4 of the content top five (I Take This Woman; The Price of Love; The Divine Sinner; Bitter Harvest) pass the rule on exactly two families (plot + genres) because keywords and themes are missing for them.

## Night Creatures (1962)

**Rule outcome:** 229 of 231 candidates qualify; **2 fail** (2 with no plot text for the pair, 0 with plot but no other family). For context, requiring plot plus *two* other families would leave 0 (this anchor has no keywords or themes, so only plot and genres can ever be compared and no candidate could meet it).

**Where the change comes from:** exclusion — the live top five and the live top five among qualifying share **5 of 5**; scoring — the live top five among qualifying and the content top five share **0 of 5**.

| Signal | Anchor has it | Candidates where it is usable for the pair |
|---|---|---|
| plot/overview text | yes | 229 |
| genres (IMDb + TMDB/Wikidata) | yes | 231 |
| TMDB keywords | **no** | 0 |
| Wikidata themes | **no** | 0 |

### Live top five (all eligible films)

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Bitter Harvest** (1963) | 1 / 1 | 102 / 0.21 (2 of 4 families) | 0.13 | 0.58 | 0.00 (no overlap) | *missing* | *missing* |
| 2 | **The Big Day** (1960) | 2 / 2 | 72 / 0.24 (2 of 4 families) | 0.19 | 0.58 | 0.00 (no overlap) | *missing* | *missing* |
| 3 | **Father Came Too!** (1964) | 3 / 3 | 224 / 0.05 (2 of 4 families) | 0.10 | 0.00 (no overlap) | 0.00 (no overlap) | *missing* | *missing* |
| 4 | **Account Rendered** (1957) | 4 / 4 | 79 / 0.23 (2 of 4 families) | 0.19 | 0.33 | 0.22 | *missing* | *missing* |
| 5 | **A Night of Terror** (1937) | 5 / 5 | 148 / 0.15 (2 of 4 families) | 0.04 | 0.33 | 0.20 | *missing* | *missing* |

### Live top five among qualifying films

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Bitter Harvest** (1963) | 1 / 1 | 102 / 0.21 (2 of 4 families) | 0.13 | 0.58 | 0.00 (no overlap) | *missing* | *missing* |
| 2 | **The Big Day** (1960) | 2 / 2 | 72 / 0.24 (2 of 4 families) | 0.19 | 0.58 | 0.00 (no overlap) | *missing* | *missing* |
| 3 | **Father Came Too!** (1964) | 3 / 3 | 224 / 0.05 (2 of 4 families) | 0.10 | 0.00 (no overlap) | 0.00 (no overlap) | *missing* | *missing* |
| 4 | **Account Rendered** (1957) | 4 / 4 | 79 / 0.23 (2 of 4 families) | 0.19 | 0.33 | 0.22 | *missing* | *missing* |
| 5 | **A Night of Terror** (1937) | 5 / 5 | 148 / 0.15 (2 of 4 families) | 0.04 | 0.33 | 0.20 | *missing* | *missing* |

### Content top five among qualifying films

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **The Magnificent Seven** (2016) | 170 / 169 | 1 / 0.46 (2 of 4 families) | 0.32 | 1.00 | 0.18 | *missing* | *missing* |
| 2 | **King Arthur** (2004) | 178 / 177 | 2 / 0.42 (2 of 4 families) | 0.28 | 1.00 | 0.13 | *missing* | *missing* |
| 3 | **Star Trek: First Contact** (1996) | 147 / 146 | 3 / 0.40 (2 of 4 families) | 0.14 | 1.00 | 0.32 | *missing* | *missing* |
| 4 | **Captain Kidd** (1945) | 8 / 8 | 4 / 0.39 (2 of 4 families) | 0.35 | 0.67 | 0.18 | *missing* | *missing* |
| 5 | **Star Trek: Generations** (1994) | 141 / 140 | 5 / 0.39 (2 of 4 families) | 0.29 | 0.67 | 0.30 | *missing* | *missing* |

### Notes

- The anchor itself has no TMDB keywords, Wikidata themes, so for EVERY candidate that signal is unavailable and the content comparison rests on plot/overview text, genres (IMDb + TMDB/Wikidata) only.
- With only 2 content signals available for this anchor, the current top 5 sit at content ranks 103, 73, 225, 80, 149 of 231: their live rank therefore rests mostly on the non-content components (language, country, decade, runtime/format, ratings), not on plot or genre overlap.

## Another Round (2020)

**Rule outcome:** 229 of 231 candidates qualify; **2 fail** (2 with no plot text for the pair, 0 with plot but no other family). For context, requiring plot plus *two* other families would leave 186.

**Where the change comes from:** exclusion — the live top five and the live top five among qualifying share **5 of 5**; scoring — the live top five among qualifying and the content top five share **0 of 5**.

| Signal | Anchor has it | Candidates where it is usable for the pair |
|---|---|---|
| plot/overview text | yes | 229 |
| genres (IMDb + TMDB/Wikidata) | yes | 231 |
| TMDB keywords | yes | 182 |
| Wikidata themes | yes | 75 |

### Live top five (all eligible films)

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Frankenstein** (2025) | 1 / 1 | 86 / 0.19 (3 of 4 families) | 0.19 | 0.41 | 0.33 | 0.00 (no overlap) | *missing* |
| 2 | **The Menu** (2022) | 2 / 2 | 131 / 0.14 (3 of 4 families) | 0.10 | 0.41 | 0.22 | 0.00 (no overlap) | *missing* |
| 3 | **A King in New York** (1957) | 3 / 3 | 19 / 0.30 (3 of 4 families) | 0.00 | 1.00 | 0.82 | 0.00 (no overlap) | *missing* |
| 4 | **Michael** (2026) | 4 / 4 | 125 / 0.14 (4 of 4 families) | 0.15 | 0.41 | 0.45 | 0.00 (no overlap) | 0.00 (no overlap) |
| 5 | **Sinners** (2025) | 5 / 5 | 147 / 0.11 (3 of 4 families) | 0.16 | 0.00 (no overlap) | 0.18 | 0.09 | *missing* |

### Live top five among qualifying films

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Frankenstein** (2025) | 1 / 1 | 86 / 0.19 (3 of 4 families) | 0.19 | 0.41 | 0.33 | 0.00 (no overlap) | *missing* |
| 2 | **The Menu** (2022) | 2 / 2 | 131 / 0.14 (3 of 4 families) | 0.10 | 0.41 | 0.22 | 0.00 (no overlap) | *missing* |
| 3 | **A King in New York** (1957) | 3 / 3 | 19 / 0.30 (3 of 4 families) | 0.00 | 1.00 | 0.82 | 0.00 (no overlap) | *missing* |
| 4 | **Michael** (2026) | 4 / 4 | 125 / 0.14 (4 of 4 families) | 0.15 | 0.41 | 0.45 | 0.00 (no overlap) | 0.00 (no overlap) |
| 5 | **Sinners** (2025) | 5 / 5 | 147 / 0.11 (3 of 4 families) | 0.16 | 0.00 (no overlap) | 0.18 | 0.09 | *missing* |

### Content top five among qualifying films

| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |
|---|---|---|---|---|---|---|---|---|
| 1 | **Bitter Harvest** (1963) | 133 / 133 | 1 / 0.48 (2 of 4 families) | 0.24 | 0.71 | 0.71 | *missing* | *missing* |
| 2 | **A Perfect Crime** (1921) | 124 / 124 | 2 / 0.43 (2 of 4 families) | 0.12 | 0.82 | 0.67 | *missing* | *missing* |
| 3 | **The Big Day** (1960) | 119 / 119 | 3 / 0.43 (2 of 4 families) | 0.15 | 0.71 | 0.71 | *missing* | *missing* |
| 4 | **Yu nu qin qing** (1970) | 142 / 142 | 4 / 0.41 (2 of 4 families) | 0.21 | 0.71 | 0.50 | *missing* | *missing* |
| 5 | **Father Came Too!** (1964) | 148 / 148 | 5 / 0.39 (2 of 4 families) | 0.08 | 0.71 | 0.71 | *missing* | *missing* |

### Notes

- 5 of the content top five (Bitter Harvest; A Perfect Crime; The Big Day; Yu nu qin qing; Father Came Too!) pass the rule on exactly two families (plot + genres) because keywords and themes are missing for them.


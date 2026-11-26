# Ranking diagnostic — Review 2 (read-only)

Generated 2026-11-26 from feature build `pg_watched_v12_ddd_mood_fix_20261003` over the same **231 eligible unwatched films** the pilot ranks (233 in the catalog; *Gods Unknown* (Canceled) and *Sugar Bandits* (Planned) excluded). Nothing here changes scoring, the feature build, or either review. **Only anchors from a fully revealed review can be analysed** (a guard refuses the rest), so Review 1's candidates and rankings do not appear and Review 1 stays available for a fresh comparison.

**Question:** when two films share a language, country and decade, can those similarities outweigh weak evidence that someone would want to watch one after the other?

**How the variants work.** Each variant re-averages the *same* component scores the live engine produced, leaving some components out, with the live rule kept (equal weight over whatever remains available for the pair). The `live` column reproduces every frozen live rank from the review exactly (checked), so the reconstruction is faithful. These are **diagnostics, not proposals**: no variant is claimed to be better.

The marks are Louise's; **Not sure ≠ rejection** and is kept apart below.

## 1. In a Lonely Place — leaving out language, country and decade

| Film | Mark | Surfaced by | Live rank | Without language/country/decade | Without all metadata* |
|---|---|---|---|---|---|
| **I Confess** (1953) | Good | live | 1 | 1 | 3 |
| **Account Rendered** (1957) | Good | content | 25 | 36 | 2 |
| **Alias Jesse James** (1959) | Poor | live | 3 | 23 | 65 |
| **No Name on the Bullet** (1959) | Poor | live | 2 | 16 | 29 |
| **A Night of Terror** (1937) | Maybe | content | 9 | 3 | 1 |
| **The Big Day** (1960) | Not sure | content | 13 | 6 | 5 |

\*extra comparison: also leaves out runtime/format and ratings/popularity. Ranks are positions among the eligible films (1 = best).

**Top 10 before → after (language, country and decade left out):**

| # | Live | Without language/country/decade |
|---|---|---|
| 1 | I Confess (1953) | I Confess (1953) |
| 2 | No Name on the Bullet (1959) | The Road to Glory (1926) |
| 3 | Alias Jesse James (1959) | A Night of Terror (1937) |
| 4 | The Road to Glory (1926) | Lifeboat (1944) |
| 5 | The Golden Age of Comedy (1957) | The Price of Love (1970) |
| 6 | Lifeboat (1944) | The Big Day (1960) |
| 7 | Creature from the Black Lagoon (1954) | The Jerk (1979) |
| 8 | The Jerk (1979) | A Woman of Paris: A Drama of Fate (1923) |
| 9 | A Night of Terror (1937) | Tower of London (1939) |
| 10 | A Woman of Paris: A Drama of Fate (1923) | Vigil in the Night (1940) |

**One component at a time** (rank when only that component is left out; live rank in the first column):

| Film | Mark | Live | − language | − country | − decade | − runtime/format | − ratings/popularity |
|---|---|---|---|---|---|---|---|
| I Confess | Good | 1 | 1 | 1 | 1 | 1 | 1 |
| Account Rendered | Good | 25 | 29 | 5 | 91 | 21 | 7 |
| Alias Jesse James | Poor | 3 | 3 | 4 | 19 | 5 | 2 |
| No Name on the Bullet | Poor | 2 | 2 | 2 | 15 | 2 | 3 |
| A Night of Terror | Maybe | 9 | 9 | 7 | 4 | 11 | 5 |
| The Big Day | Not sure | 13 | 16 | 11 | 8 | 6 | 31 |

**Reading it** (every statement below is read from the tables above):

- **I Confess** (Good) stays at rank 1 when language, country and decade are left out (1). The similarity it shares with the anchor is not only metadata.
- **The two Westerns** (Poor) fall from 3 and 2 to 23 and 16 when language, country and decade are left out; the single component that moves them most is **decade** (*Alias Jesse James*, 3 → 19) and **decade** (*No Name on the Bullet*, 2 → 15). So for these two films, shared language/country/decade really was propping up the rank — consistent with the reviewer's suspicion.
- **Account Rendered** (Good) is not helped by removing language, country and decade together (25 → 36) because those components pull in opposite directions for it: components that hold it down — **country** (leave it out: 25 → 5); **ratings/popularity** (leave it out: 25 → 7); **runtime/format** (leave it out: 25 → 21); components that help it — **decade** (leave it out: 25 → 91); **language** (leave it out: 25 → 29). Its pair similarities with the anchor: language 1.0, country 0.0, decade 1.0, runtime/format 0.354, ratings/popularity -0.022 — a similarity of 0 still counts in the equal-weight average, so a mismatch (here the country) lowers the score even though it is not 'evidence against' the film.

## 2. Masquerade in Vienna — the counterexample check

| Film | Mark | Surfaced by | Live rank | Without language/country/decade | Without all metadata* |
|---|---|---|---|---|---|
| **No Man of Her Own** (1932) | Good | live | 2 | 2 | 10 |
| **Miss Tatlock's Millions** (1948) | Good | content | 39 | 16 | 3 |
| **A Countess from Hong Kong** (1967) | Maybe | content | 93 | 87 | 2 |
| **It's Love I'm After** (1937) | Good | live | 1 | 1 | 5 |
| **Fast and Loose** (1930) | Good | both | 3 | 3 | 1 |

\*extra comparison: also leaves out runtime/format and ratings/popularity. Ranks are positions among the eligible films (1 = best).

The three films the live ranking put forward here were all marked Good (No Man of Her Own: 2 → 2, It's Love I'm After: 1 → 1, Fast and Loose: 3 → 3 when language, country and decade are left out). **The same change does not displace any of them** — they keep ranks 1–3. Leaving out *all* metadata would reorder them (No Man of Her Own → 10, It's Love I'm After → 5, Fast and Loose → 1) but keep every one in the top 10. So the language/country/decade signal is not what is hurting this anchor's results; here it agrees with the reviewer.

## 3. The Stuff — documented connections in the eligible pool

Review marks and ranks:

| Film | Mark | Surfaced by | Live rank | Without language/country/decade | Without all metadata* |
|---|---|---|---|---|---|
| **Modern Problems** (1981) | Maybe | both | 1 | 1 | 5 |
| **Monkey Business** (1952) | Poor | content | 38 | 37 | 1 |
| **Pen huo mei ren yu** (1970) | Not sure | content | 111 | 4 | 13 |
| **Not for Publication** (1984) | Not sure | live | 3 | 10 | 97 |
| **Alien Predator** (1986) | Poor | live | 2 | 3 | 6 |

\*extra comparison: also leaves out runtime/format and ratings/popularity. Ranks are positions among the eligible films (1 = best).

I looked for **documented** horror-comedy, satire/parody and body-horror connections to *The Stuff* among the 231 eligible films, from IMDb genres (canonical), Wikidata genres and themes, and TMDB genres and keywords, each connection labelled with its source. **22 films** have at least one; **178** have enough metadata (TMDB keywords *and* Wikidata genres) to say they do not; **31** have too little metadata to tell either way.

### Documented but ranked low by the live score (best live rank first)

| Live rank | Content rank† | Film | Documented connection (source) |
|---|---|---|---|
| 22 | 23 | **The Headless Ghost** (1959) | horror-comedy: IMDb genres Horror + Comedy (canonical); horror-comedy: TMDB genres Horror + Comedy; horror-comedy: Wikidata genre: comedy horror |
| 31 | 9 | **Tarantula** (1955) | body horror: Wikidata genre: body horror film |
| 50 | 46 | **The Mouse That Roared** (1959) | satire / parody: TMDB keyword: satire |
| 61 | 12 | **Zombieland** (2009) | horror-comedy: IMDb genres Horror + Comedy (canonical); horror-comedy: TMDB genres Horror + Comedy; horror-comedy: Wikidata genre: comedy horror |
| 78 | 29 | **Army of Darkness** (1992) | horror-comedy: IMDb genres Horror + Comedy (canonical); horror-comedy: TMDB genres Horror + Comedy; horror-comedy: Wikidata genre: comedy horror |
| 88 | 54 | **Naked Gun 33 1/3: The Final Insult** (1994) | satire / parody: TMDB keyword: parody; satire / parody: TMDB keyword: spoof |
| 93 | 92 | **Bill & Ted's Bogus Journey** (1991) | satire / parody: Wikidata genre: parody film |
| 111 | 2 | **Pen huo mei ren yu** (1970) | horror-comedy: IMDb genres Horror + Comedy (canonical) |
| 123 | 122 | **1941** (1979) | satire / parody: TMDB keyword: satire |
| 137 | 13 | **The Menu** (2022) | horror-comedy: IMDb genres Horror + Comedy (canonical); horror-comedy: TMDB genres Horror + Comedy; horror-comedy: Wikidata genre: comedy horror |
| 142 | 28 | **Dawn of the Dead** (2004) | satire / parody: TMDB keyword: dark comedy |
| 152 | 47 | **Alien: Resurrection** (1997) | horror-comedy: Wikidata genre: comedy horror film; satire / parody: Wikidata genre: black comedy film |
| 153 | 55 | **Dark Shadows** (2012) | horror-comedy: IMDb genres Horror + Comedy (canonical); horror-comedy: Wikidata genre: comedy horror |
| 165 | 7 | **Shaun of the Dead** (2004) | horror-comedy: IMDb genres Horror + Comedy (canonical); horror-comedy: TMDB genres Horror + Comedy; satire / parody: Wikidata genre: parody film |
| 169 | 115 | **Time Bandits** (1981) | satire / parody: TMDB keyword: satire |
| 175 | 136 | **Family Plot** (1976) | satire / parody: Wikidata genre: black comedy film; satire / parody: TMDB keyword: black comedy |

†content rank is the content-focused ranking among films meeting the minimum evidence rule (— = fails the rule).

Where the 22 documented films sit: **live** best 22, median 152, worst 221; with language/country/decade left out best 4, median 143; with all metadata left out best 3, median 34. Only 0 documented film(s) are in the live top 10 and 1 in the top 25.

### Insufficient metadata to tell (not the same as 'no connection')

These films have IMDb genres only for this purpose — no TMDB keywords and/or no Wikidata genres — so satire or body horror **cannot be checked**. Notably this includes the live top picks:

| Live rank | Film | Missing |
|---|---|---|
| 1 | Modern Problems (1981) | TMDB keywords |
| 3 | Not for Publication (1984) | TMDB keywords |
| 4 | To Die For (1988) | TMDB keywords |
| 14 | The Road to Reno (1938) | TMDB keywords |
| 16 | Father Came Too! (1964) | TMDB keywords |
| 34 | A Perfect Crime (1921) | TMDB keywords |
| 39 | I Take This Woman (1931) | TMDB keywords |
| 43 | Hearts and Spurs (1925) | TMDB keywords |
| 45 | The Golden Age of Comedy (1957) | TMDB keywords |
| 49 | Ned McCobb's Daughter (1928) | TMDB keywords |
**Where each film you marked falls** (so the marks are read against what the metadata can and cannot say):

| Film | Mark | Live rank | Metadata status |
|---|---|---|---|
| Modern Problems | Maybe | 1 | insufficient metadata to tell — missing TMDB keywords |
| Monkey Business | Poor | 38 | no documented connection (metadata sufficient) |
| Pen huo mei ren yu | Not sure | 111 | documented connection — horror-comedy: IMDb genres Horror + Comedy (canonical) |
| Not for Publication | Not sure | 3 | insufficient metadata to tell — missing TMDB keywords |
| Alien Predator | Poor | 2 | no documented connection (metadata sufficient) |

Two things follow from that table and nothing more: (1) a film can be live #1 or #3 with no keywords at all, so the pilot cannot check whether it is a satire or horror-comedy; (2) the **Not sure** marks are not rejections — one of them has a documented horror-comedy connection but a low live rank, the other cannot be checked. Whether better matches exist outside the 231 eligible films cannot be answered from this pool.

## 4. A Countess from Hong Kong — why the three percentages exceed 100%

Against *Masquerade in Vienna* it scores **0.185** from 8 available components. Each component contributes its similarity ÷ 8:

| Component | Similarity | Contribution |
|---|---|---|
| IMDb genres | +1.000 | +0.1250 |
| TMDB/Wikidata genres | +0.866 | +0.1083 |
| plot/overview text | +0.287 | +0.0359 |
| original language | +0.000 | +0.0000 |
| origin country | +0.000 | +0.0000 |
| decade | +0.000 | +0.0000 |
| ratings/popularity | -0.041 | -0.0051 |
| runtime/title type | -0.633 | -0.0791 |

Positives add to **0.2692**; negatives to **-0.0842**; net **0.185**. The displayed shares (68%, 59%, 19%) are each positive reason divided by the **net** score, so they add to **146%**. That is **offsetting, not an error**: runtime/title type has a *negative* similarity (-0.633 — it is standardised, so a film unlike the anchor's runtime/format scores below zero) and subtracts 0.079, and ratings/popularity subtracts a little more. Language, country and decade contribute exactly 0 (a German-language Austrian 1934 film vs an English-language British 1967 film). The pilot now says this on the page whenever negatives offset the shares.

## 5. All labelled films, pooled (Review 2 only, 16 films)

Mean rank of the films by mark, under each variant (lower = ranked higher). **16 films across 3 anchors is a hint, not a result**; Not sure is shown, not scored. Caution: these films were *chosen* by the live and content rankings (they are not a random sample), so a variant that resembles the content ranking will look better on them; this table cannot by itself say which scoring is right.

| Mark | n | Live | Without language/country/decade | Without all metadata* |
|---|---|---|---|---|
| Good | 6 | 11.8 | 9.8 | 4.0 |
| Maybe | 3 | 34.3 | 30.3 | 2.7 |
| Poor | 4 | 11.2 | 19.8 | 25.2 |
| Not sure | 3 | 42.3 | 6.7 | 38.3 |

## What this does and does not show

- The Westerns' high live rank for *In a Lonely Place* is largely language/country/decade (see the one-at-a-time table); the reasons shown for them were the same three metadata lines as for *I Confess*, which was a Good match. *Account Rendered* is held down by different components (chiefly country, then ratings/popularity) while decade helps it.
- Removing language/country/decade does **not** damage the *Masquerade in Vienna* results; removing all metadata reorders but does not discard them.
- For *The Stuff*, documented horror-comedy/satire films exist in the pool but the live score ranks most of them low, while several of its top picks cannot be checked for lack of metadata.
- Nothing here recommends changing the live score. A next test, if wanted, is a *minimum-signals-weighted* blend evaluated on Review 1 (still blind) — not tuned on these 16 marks.


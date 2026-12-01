# Minimum-evidence rule test (1910s copy) and a check set — 2026-12-01

Run in the existing isolated copy `film_completion_v2_decade2` (`python -m pipeline.postgres.decade_batch rule-test <work_dir>`).
Results: `pipeline/postgres/decade_batch2/rule_test_report.json`. Pre-registered **before scoring** (commit `d8700ba`): the rule,
`check_set.json` and `watchability.json`. Production, live scoring, watch history and both blind reviews: unchanged (checked
before/after). Not pushed.

**The rule** (`import-min-evidence@1`) applies to newly imported films only. An import may appear in "watch next" only with a usable
TMDB plot (an overview of at least 80 characters; taglines don't count) **and** one more content family: genres (IMDb or
TMDB/Wikidata), keywords from the scorer's vocabulary, or themes. Survival and format tags ("lost film", "silent film") never count as
content. Scores and the candidate pool stay as they are; an import that fails the rule is just left off the list, and a short list stays short.

## 1. The 25-film batch: same pool (256), same enriched build

7 of the 25 pass the rule, every one on plot + broad genres only. **None has a specific signal.**

| Anchor | Current top five | With the rule |
|---|---|---|
| *Where Is Coletti?* | The Cracksman; **Das Auge des Götzen** (import, 7 components); Brennende Betten; Shirli-myrli; Father Came Too! | The Cracksman; Brennende Betten; Shirli-myrli; Father Came Too!; The Fortune |
| *The Patchwork Girl of Oz* | **five imports scored on 2 of 11 components** (La pupilla, Verrat und Sühne, Miss Fluffy Ruffles, Yoshida goten, Il blasone maledetto) | His Majesty, the Scarecrow of Oz; Day Dreams*; The Last Egyptian; Your Obedient Servant*; A Fallen Idol* |
| *Tillie's Punctured Romance* | the same five 2-component imports | Day Dreams*; The Passionate Plumber; His Majesty, the Scarecrow of Oz; The Golden Age of Comedy; Show Folks |

\* imports that pass the rule

- **The 2-component picks all disappear.** That's 11 removals: 5 + 5 + 1.
- **What replaces them** is the next-ranked eligible films (#7–#16 before the rule). The replacement imports are *Day Dreams*,
  *Your Obedient Servant* and *A Fallen Idol*. All three pass on plot + broad genre, and two are reported lost (`watchability.json`).
- **No replacement has a specific connection to its anchor** beyond broad genre, era, language label or country. *His Majesty, the Scarecrow
  of Oz* has a real one, the same Oz series (see §3), but **no field the scorer reads records it**. Its evidence shows only shared
  genres, decade, language label, country and the director credit.
- The rule covers imports only, so *The Last Egyptian*, an existing pool film scored on 4 components, still appears.

## 2. Can the rule keep a good match? Check set chosen before scoring

| Film | Role | Viewing access (verified 2026-12-01) |
|---|---|---|
| *The Wizard of Oz* (1925) | **connected**: adapts L. Frank Baum's Oz, the source of *The Patchwork Girl of Oz* (made by Baum's own company) | Internet Archive, 85-min cut edition with an added soundtrack; completeness unverified |
| *Traffic in Souls* (1913) | **unrelated, same era**: crime drama, no documented link to any anchor | Internet Archive; file runs 68.5 min vs 88 min documented, completeness unverified |

Considered and left out: *Tillie Wakes Up* (1917). It's documented as Dressler's Tillie again and survives, but I found no verified viewing link.

Imported and enriched the same way as the batch (a new build, pool 258). Both are well described, so **both pass the rule**:

| | *Wizard of Oz* (connected) | *Traffic in Souls* (unrelated) |
|---|---|---|
| for *Patchwork Girl*: rank now → with rule | 35 → **20** | 33 → **18** |
| shared evidence | **specific: keyword "magic"**; genres Adventure, Comedy, Family, Fantasy | none specific; decade, "silent film", language label, country |
| plot similarity | 0.27 | 0.22 |
| for *Coletti*: rank now → with rule | 60 → 58 | **5 → 4** (decade, rating profile, Crime) |

**The rule doesn't separate a good match from an unrelated one; it only removes thin records.** The scorer ranks the unrelated film
*above* the connected one for *Patchwork Girl* and puts it in *Coletti*'s top five. The difference shows up only in the evidence split:
*Wizard* shares a specific subject with *Patchwork Girl* and *Traffic* doesn't. The documented reason they belong together, the
same Baum source, isn't in any field the scorer reads.

## 3. Picks with a concrete reason and a verified viewing link (spoiler-free)

1. ***His Majesty, the Scarecrow of Oz*** (1914) → if you liked ***The Patchwork Girl of Oz***. It's the next film from the same Oz
   Film Manufacturing Company: written by L. Frank Baum and, per IMDb, directed by J. Farrell MacDonald, who is also credited on
   *Patchwork Girl*. It already ranks #1 for *Patchwork Girl* in the live pool. **Watch:** [Internet Archive](https://archive.org/details/silent-his-majesty-the-scarecrow-of-oz)
   (55 min of a documented 59; sources disagree on whether footage is missing).
2. ***The Wizard of Oz*** (1925) → if you liked ***The Patchwork Girl of Oz***. Another Baum Oz adaptation with magic, fantasy and
   slapstick. Expect a loose, broad-comedy take on the book, not the 1939 film. **Watch:** [Internet Archive](https://archive.org/details/OliverHardyTheWizardOfOz1925)
   (the 85-min cut edition with an added soundtrack).

Nothing qualifies for *Where Is Coletti?* or *Tillie's Punctured Romance*. *Tillie Wakes Up* has the right connection but no verified link.
The 1910s batch's own films still yield no qualifying pick.

## 4. Survival and access (`watchability.json`, schema `watchability@1`)

Survival and access are recorded separately, every claim keeps its source, and conflicts are kept (for example *Day Dreams*: Wikipedia
"lost", Silent Era "unknown"). Access kinds are `verified_full_copy`, `verified_copy_completeness_unverified`, `verified_fragment` (*A Trip
Through China*: the 18-min reel), `clips_only` (*The Heart of Lincoln*), `commercial_release_reported` (*Tillie Wakes Up*: DVD noted)
and `none_found`. None of this is used as a similarity signal; "lost film" is treated as a survival claim, not content.

## 5. What this suggests (not done)

- **Use the rule** for imported films: it removes the thin-record takeover and loses nothing well described.
- **Gate "watch next" on a specific connection**, not on eligibility alone. Show a film there only when the evidence split finds a
  specific shared subject, keyword, theme or source. Otherwise leave it to Browse by decade.
- **Acquire "based on" and series links** (Wikidata P144 *based on*, P179 *part of the series*). They would capture the Oz/Baum kind of
  connection that no current field holds.
- Classifier fix in this pass: a shared "silent film" keyword was counted as specific; it is now period/format (2 report entries corrected, ranks unaffected).

Sources: [Oz Film Manufacturing Company](https://en.wikipedia.org/wiki/The_Oz_Film_Manufacturing_Company) ·
[His Majesty, the Scarecrow of Oz](https://en.wikipedia.org/wiki/His_Majesty,_the_Scarecrow_of_Oz) ·
[The Wizard of Oz (1925)](https://en.wikipedia.org/wiki/The_Wizard_of_Oz_(1925_film)) ·
[Wizard of Oz — Silent Era](https://www.silentera.com/PSFL/data/W/WizardOfOz1925.html) ·
[Traffic in Souls](https://en.wikipedia.org/wiki/Traffic_in_Souls) ·
[Traffic in Souls — Silent Era](https://silentera.com/PSFL/data/T/TrafficInSouls1913.html) ·
[Traffic in Souls — UCLA](https://www.cinema.ucla.edu/events/2012-05-10/traffic-souls-1913-where-are-my-children-1916) ·
[Tillie Wakes Up](https://en.wikipedia.org/wiki/Tillie_Wakes_Up) ·
[Tillie Wakes Up — Silent Era](https://for.silentera.com/PSFL/data/T/TillieWakesUp1917.html) ·
[Tillie Wakes Up — AFI](https://catalog.afi.com/catalog/moviedetails/16031)

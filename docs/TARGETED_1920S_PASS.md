# Targeted 1920s pass (anchors *Nosferatu* and *The Circus*) — 2026-12-01

Work was done in the isolated 1920s copy `film_completion_v2_decade3`; earlier copies are untouched. Production, live scoring, watch
history and both blind reviews: unchanged (checked). The six candidates remain unwatched in the ledger. Not pushed.
Files: `pipeline/postgres/targeted_1920s/` (`targeted_set.json` and `watchability.json`, both committed **before scoring** in `d25a3fb`;
`targeted_report.json`) and `pipeline/postgres/decade_batch3/same_decade_rule_test.json`.

## 1. Same-decade re-run of the 25-film batch (scorer and pool fixed)

Anchors *Nosferatu* (1922) and *The Circus* (1928), both watched. The question: do thin records crowd the top five when the anchor
shares their decade?

| Anchor | IMDb data only: imports in top five | Enriched: imports in top five | With the minimum-evidence rule |
|---|---|---|---|
| *The Circus* | **5 of 5**, each scored on 2 of 11 components (decade + runtime) | **5 of 5**, the same kind: these films have no TMDB or Wikidata record to add | **0**: replaced by *The Girl from Everywhere*, *The Pilgrim*, *The Divine Sinner*, *A Woman of Paris*, *A Perfect Crime* (existing pool) |
| *Nosferatu* | 3 of 5 (3–4 components) | 2, both well described: *The Street* #1, *I promessi sposi* #5 | unchanged; both pass the rule |

**Yes, the thin-record takeover recurs whenever the anchor's decade matches.** Enrichment fixes it only for films that have something to
enrich. The minimum-evidence rule removes it in every case tested, and it costs nothing well described.

## 2. Targeted candidates (chosen, ledger-checked and link-checked before scoring)

Excluded because you've watched them: *The Cabinet of Dr. Caligari*, *The Kid*, *The Gold Rush*. Links come only from curated
public-domain uploads (Internet Archive silent/feature film collections), never rips of commercial editions.

| Candidate | Anchor | Documented relationship | Shared subject | Shared filmmaker | Broad-similarity rank | Viewing |
|---|---|---|---|---|---|---|
| *Faust* (1926) | *Nosferatu* | none recorded | "German expressionism" (TMDB keyword); supernatural story (broad Fantasy/Horror) | **F. W. Murnau** (director) | **#1** | link verified · completeness unknown (106 of 107 min; release version not identified) |
| *Sunrise* (1927) | *Nosferatu* | none recorded | "German expressionism" (TMDB keyword) | **F. W. Murnau** (director) | **#2** | link verified · completeness unknown (94 of 94 min) |
| *The Unknown* (1927) | *The Circus* | none recorded | **circus** (keyword) | — | #9 (2nd with the rule) | link verified · **cut version** (the ~49-min shorter version; the ~68-min 2022 restoration is not freely available) |
| *He Who Gets Slapped* (1924) | *The Circus* | none recorded | **circus**, **unrequited love** (keywords) | — | #23 | link verified · completeness unknown (72 min vs 95 documented; projection speed or a cut) |
| *The Pilgrim* (1923) | *The Circus* | none recorded | — | **Charles Chaplin** (writer, director) | #11 (4th with the rule) | link verified · completeness unknown (41 of 47 min) |
| *A Woman of Paris* (1923) | *The Circus* | none recorded | — | **Charles Chaplin** (writer, director) | #13 | **no link found** (only 1–2-min clips uploaded) |

- **Documented relationships: none.** Wikidata records "based on" for *Sunrise* (Sudermann's *The Excursion to Tilsit*) and *He Who Gets
  Slapped* (Andreyev's play), plus production companies. Nothing links any candidate to an anchor. These connections are filmmakers and
  subjects, labelled as such and never presented as relationships.
- **The scorer gets *Nosferatu* right for the wrong reasons.** *Faust* and *Sunrise* rank #1 and #2, but its stated reasons are the German
  language label, German origin and the decade. It has no director component, so the real link, Murnau, appears only in the separate
  shared-filmmaker check.
- **Tone is carried by the description, not the label.** *The Unknown* shares the circus with *The Circus* but is a dark melodrama, and
  its description says so. Nothing in the scorer records tone, so the card has to.
- **Brazil:** under Lei 9.610/98 art. 44, audiovisual works are protected for 70 years from 1 January after publication, so these 1920s
  films themselves are public domain in Brazil. An added score or restoration can carry its own rights. The Internet Archive isn't
  region-locked, but **I couldn't test the links from a Brazilian connection**.

## 3. Suggestions (spoiler-free, concrete reason, checked link)

1. ***Faust*** (1926), after ***Nosferatu***. **Same director, F. W. Murnau**, and another supernatural story: Mephisto wagers over the soul of
   the scholar Faust. It's a different story from the vampire tale, made four years later at UFA. [Internet Archive](https://archive.org/details/faust.-1926):
   viewing link verified, completeness unknown (106 of 107 min).
2. ***The Unknown*** (1927), after ***The Circus***. **The same world, a travelling circus**, in a very different key. Lon Chaney plays a knife-thrower and Joan
   Crawford his partner. Where *The Circus* is a comedy, this is a dark melodrama. [Internet Archive](https://archive.org/details/the-unknown-1927-full-length):
   **cut version**, the ~49-min shorter version. The fuller 2022 restoration isn't freely available.
3. ***The Pilgrim*** (1923), after ***The Circus***. **Same filmmaker, Charles Chaplin**, writing, directing and starring: an escaped convict mistaken for a
   small-town parson. [Internet Archive](https://archive.org/details/the-pilgrim-1923-directed-by-charlie-chaplin): viewing link verified,
   completeness unknown (41 of 47 min).

These also qualify but are left out to keep the list at three: *He Who Gets Slapped* (circus and unrequited love, same as *The Circus*;
completeness unresolved, 72 of 95 min) and *Sunrise* (Murnau, but a different kind of story).

## 4. What this suggests (not done)

- The Related films card could show **three labelled rows**: *documented relationship*, *shared filmmaker* (IMDb credits), and *shared
  subject* (specific keywords and themes). For early cinema, the second and third are where the real connections are.
- Keep the minimum-evidence rule for any import. It's needed whenever an anchor's decade matches the imported films.

Sources:
- *The Unknown*: [Eastman](https://www.eastman.org/event/film-screenings/unknown-world-premiere-35mm-preservation) · [MoMA](https://www.moma.org/calendar/events/8371) · [NFPF](https://www.filmpreservation.org/blog/2023/9/6/the-nfpf-teams-with-silent-movie-day-to-screen-the-unknown) · [Wikipedia](https://en.wikipedia.org/wiki/The_Unknown_(1927_film))
- Brazilian law: [Lei 9.610/98 (Planalto)](https://planalto.gov.br/ccivil_03/leis/l9610.htm) · [Migalhas](https://www.migalhas.com.br/depeso/368767/o-direito-autoral-das-obras-audiovisuais)
- *Nosferatu* and Murnau: [BFI](https://www.bfi.org.uk/film/3d4cb177-731b-53ff-b7e3-41ef1bbd0c9d/nosferatu)

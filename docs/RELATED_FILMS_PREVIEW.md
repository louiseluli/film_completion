# "Related films" preview (1910s copy) — 2026-12-01

Built in the isolated copy `film_completion_v2_decade2`. Code: `pipeline/postgres/related_films.py`. Table:
`enrichment.title_relation_facts` (migration 052, applied to the copy and the test database only; **production doesn't have it**).
Output: `pipeline/postgres/decade_batch2/related_preview.json`. Raw Wikidata replies: `.../provenance_relations/`. Catalog facts:
`.../relations_catalog.json`. Production, live scores, watch history and both blind reviews: unchanged (checked). Broad similarity and
Browse by decade are untouched. Not pushed.

## What it records, and what it doesn't count

For each film, from Wikidata, with the raw replies kept:
- *based on* (P144);
- *part of the series* (P179);
- *follows* / *followed by* (P155/P156);
- *fictional universe* (P1434);
- *media franchise* (P8345);
- *production company* (P272);
- one hop further: the source work's series, fictional universe and author.

That's 5,273 facts for the 2,550 films that have a Wikidata item. Where Wikidata is silent, a **cited catalog fact** fills the gap (one so
far: *His Majesty, the Scarecrow of Oz* is set in Oz, per Silent Era and Wikipedia).

Relationship types stay **distinct**:

| Type | Means |
|---|---|
| same source work | both films are based on the same work |
| same series | both are in the same film series, or one directly follows the other |
| shared fictional world | same fictional universe, **or based on different works from the same series/universe** |
| same franchise | same media franchise |
| *context only* | same production company; source works by the same author. Shown, but **never by itself a reason to call films related** |

Three rules:
- A missing link means **unknown**, never "unrelated".
- Shared keywords and genres are never used.
- A "series" counts only if Wikidata classes it as one (film series, book series, trilogy, franchise, …). Lists don't count:
  "BBC's 100 Greatest Films of the 21st Century" is entered as a *series* on 22 of these films and would otherwise have linked
  *Let the Right One In* to a dozen unrelated films. 34 such targets were rejected.

## Test: the two Oz picks vs *Traffic in Souls* (anchor *The Patchwork Girl of Oz*)

| Film | Related? | Relationship | Source | Broad-similarity rank | Viewing access |
|---|---|---|---|---|---|
| *His Majesty, the Scarecrow of Oz* (1914) | **yes** | shared fictional world (Oz). *Context:* same production company, The Oz Film Manufacturing Company | Silent Era / Wikipedia (Oz setting), Wikidata (*Patchwork Girl*'s source, company) | 7 | Internet Archive copy, completeness unverified |
| *The Wizard of Oz* (1925) | **yes** | shared fictional world: **different books** (*The Patchwork Girl of Oz*; *The Wonderful Wizard of Oz*) from the same Oz book series. *Context:* both source books by L. Frank Baum | Wikidata (both films' *based on*, the books' series and universe) | 35 | Internet Archive, 85-min cut with added sound |
| *Traffic in Souls* (1913) | **no documented relationship** | — | — | 33 | Internet Archive copy, completeness unverified |

Broad similarity put the unrelated film (#33) ahead of the Baum film (#35). The Related list separates them correctly, and it labels
each Oz connection precisely: *Wizard* is the same world from a different book, not the same source; *Scarecrow* is the same world,
written for the screen, not based on a book. Neither connection comes from the shared "magic" keyword.

## Non-Oz check: *Nosferatu* (1922, watched)

| Related unwatched film | Relationship | Source | Broad rank |
|---|---|---|---|
| *Nosferatu* (2024) | same source work: *Dracula* (Bram Stoker) | Wikidata | 9 |
| *Dracula* (1992) | same source work: *Dracula* | Wikidata | 19 |
| *The Legend of the 7 Golden Vampires* (1974) | same source work: *Dracula*, as Wikidata states it | Wikidata | 48 |

Viewing access for these three was **not checked** (modern releases, outside this task). Caveat: Wikidata's *based on* for *7 Golden
Vampires* reflects its use of the Dracula character more than an adaptation of the novel. The preview shows the claim with its
source rather than judging it, and a finer distinction (adapts the work vs. uses its character) would need data Wikidata doesn't hold here.

## Coverage, honestly

- ***Tillie's Punctured Romance***: no relationship found. Wikidata records only its production company (no *based on* for the stage show
  *Tillie's Nightmare*), and *Tillie Wakes Up*, its documented follow-up, isn't in the pool.
- ***Where Is Coletti?***: no relationship facts at all, so every candidate is **unknown** (258), not unrelated.
- Across the whole pool: **30 watched→unwatched pairs over 26 unwatched films** have a qualifying relationship.

| Relationship type | Pairs |
|---|---|
| same series | 22 |
| shared world | 15 |
| same franchise | 10 |
| same source work | 9 |

Most are sequels and remakes (*Alien*→*Aliens*, *The Addams Family*→*Addams Family Values*, *28 Days Later*→*28 Weeks Later*,
*The Wizard of Oz* (1939)→(1925)).

## Something to watch now

***The Wizard of Oz*** (1925): the same Oz world as *The Patchwork Girl of Oz*, from a different Baum book. It's a loose, slapstick version.
[Internet Archive](https://archive.org/details/OliverHardyTheWizardOfOz1925): the 85-minute version with sound added.

## Next (not done)

- Add the preview to the pilot as a separate **Related films** section next to the existing recommendations. Broad similarity and Browse by decade stay as they are.
- Fill gaps with cited catalog facts only where a film matters (e.g. *Tillie*), and keep each fact's source.
- Then expand to another decade.

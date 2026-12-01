# Related films in the staging pilot — 2026-12-01

**Staging URL:** <http://127.0.0.1:8400/>. It runs the pilot against the isolated copy `film_completion_v2_decade2`, never production.
Start it with `scripts/run_staging_pilot.sh` (the script refuses any database not named `film_completion_v2_decade<N>`).
Open a film directly:

- Oz: <http://127.0.0.1:8400/#film=tt0004457> (*The Patchwork Girl of Oz*)
- Tillie: <http://127.0.0.1:8400/#film=tt0004707> (*Tillie's Punctured Romance*, 1914)
- Empty: <http://127.0.0.1:8400/#film=tt0003565> (*Where Is Coletti?*)
- Qualified link: <http://127.0.0.1:8400/#film=tt0013442> (*Nosferatu*, 1922)

Screenshots are in `docs/qa/related_films/` (`oz_patchwork_girl.png`, `tillie.png`, `empty_where_is_coletti.png`, `qualified_nosferatu.png`).

Production, live scores, watch history and both blind reviews are unchanged. Migrations 052/053 and the minimum-evidence rule are **not** on
production. Broad similarity and Browse by decade are unchanged. Not pushed.

## What the section does

- It's a separate **Related films** section on each film's page (`GET /api/related/{tconst}`; `pilot/related.py`). Each card names the
  documented relationship, with a link to each source.
- Relationship types stay distinct: *same source work*, *same series / follow-up*, *shared fictional world*, *same franchise*, and the
  qualified *uses the same characters*. Same production company or source author appears only as "Also: … (context only)".
- **Viewing access** is a separate line with four states: **Verified copy**, **Fragment**, **No link found**, **Not checked**. A **Watch**
  button appears only for a verified copy or fragment. A survival line lists each source's claim, with conflicts kept.
- Empty list: "**No documented links in this catalog.**" A missing link is never presented as "unrelated".
- Where the relationship table doesn't exist (production), the endpoint answers `{"available": false}` and the page shows no section.

## The three states

| State | Film | What staging shows |
|---|---|---|
| **Oz** | *The Patchwork Girl of Oz* | *His Majesty, the Scarecrow of Oz*: shared fictional world (Oz), sources Silent Era/Wikipedia and Wikidata; context: same production company; **Verified copy, Watch**. *The Wizard of Oz* (1925): shared fictional world, different Baum books in the same Oz series, Wikidata; **Verified copy, Watch**. *Traffic in Souls* is not listed. |
| **Tillie** | *Tillie's Punctured Romance* (1914) | *Tillie Wakes Up* (1917): same series / follow-up, "Marie Dressler plays Tillie again (a quasi-sequel; Tillie is now married)", source Wikipedia / AFI Catalog; **No link found** (DVD release noted by Silent Era), **no Watch button**. The 1928 same-titled W. C. Fields film is **not listed**. |
| **Empty** | *Where Is Coletti?* | "No documented links in this catalog." Neither Wikidata nor the catalog records any relationship for this film. |

## The Tillie catalog test

- **Targeted staging import** of *Tillie Wakes Up* (tt0008679) and the 1928 *Tillie's Punctured Romance* (tt0019478). Both films are
  unwatched. Each is imported (IMDb) and enriched (TMDB, Wikidata) into the staging copy only.
- **Wikidata records no relationship for either film.** The follow-up comes from one **catalog fact**: Wikipedia, citing AFI. The AFI
  page itself refuses automated access (HTTP 403), so I read the claim through Wikipedia and search summaries, and the fact says so.
- **The 1928 film** is stored as a documented non-relationship (`distinct_from`; Wikipedia: "nothing to do with the 1914 film aside
  from sharing the same title"). It never appears as related. A test covers the collision.

## The qualified *Dracula* link

Wikidata states *The Legend of the 7 Golden Vampires* is "based on *Dracula*". That raw claim is kept unchanged in the data and shown on the
card as "(raw claim: both based on Dracula)". The card's label is the qualified reading, "**Uses the same characters (qualified)**: uses
characters created by Bram Stoker; not an adaptation of the novel", sourced to The Hammer Graveyard. *Nosferatu* (2024) and *Dracula*
(1992) remain "same source work".

## Changes in this pass

- **New:** `pilot/related.py`; the `/api/related/{tconst}` endpoint; the page section and `#film=` links; `scripts/run_staging_pilot.sh`.
- **Migration 053** (display/qualifier columns, plus `distinct_from`), applied to the staging copy and the test database only.
- **Catalog additions:** the Tillie follow-up, the *7 Golden Vampires* qualifier, and the 1928 title collision.
- **Fixes:**
  - a raw claim is now shown only under a qualified Wikidata fact, since a catalog fact *is* the claim;
  - a cursor-ordering bug in the targeted import, which had lost the Wikidata IDs;
  - one survival claim relabelled "web search summary (original source not pinned down)".
- **Tests:** relationship and qualifier logic, access states, payload (follow-up shown, collision absent, empty message, no section
  without the table), and browser (cards, sources, Watch only when verified, empty, hidden section, `#film=` link).

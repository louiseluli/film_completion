# Why 31 films could not be classified for *The Stuff* — read-only audit

2026-11-30. Read-only against `film_completion_v2` (Postgres, read-only session) and the acquisition SQLite (`mode=ro`). Nothing written.
No candidate names (they come from a blind review). Reproduce with the scratch script described at the end.

The Review 2 diagnostic called a film *insufficient metadata* when it lacked **TMDB keywords or Wikidata genres**, the two sources
that can document "horror comedy / satire / body horror" beyond IMDb's broad genres. Pool: the same 231 eligible unwatched films,
frozen build `pg_watched_v12_ddd_mood_fix_20261003` (22 connected, 178 with no connection documented in the sources checked, **31 insufficient**).

## Where each missing signal stops

| Signal | Count (of 31) | Meaning |
|---|---|---|
| TMDB keywords: full TMDB detail **was fetched**, TMDB lists **no keywords** | **28** | missing at the source |
| TMDB keywords: no TMDB match for the IMDb id | 2 | missing at the source (identity) |
| TMDB keywords: present and in the build | 1 | (insufficient only because Wikidata genres are missing) |
| Wikidata genres: present in Postgres **and** in the frozen build | 24 | fine — these films were flagged only for lacking keywords |
| Wikidata genres: **no Wikidata item known** (TMDB carries no Wikidata id) | **6** | missing link, not necessarily missing data |
| Wikidata genres: item fetched, has no genre claims | 1 | missing at the source |

- **Nothing is stored-but-lost.** SQLite and Postgres hold the same rows for these films (4 keyword rows, 44 Wikidata-genre rows in each),
  and every stored signal is available in the frozen build (keyword vector 1/31, extended genres 28/31, themes 1/31, plot embedding 29/31).
  So no rebuild or sync would change anything; the gaps are upstream.
- Both signals are missing for **6** films. 29 of 31 have TMDB plot text; all 31 have IMDb genres; 20 have DoesTheDogDie content.

## Smallest fixes worth testing

1. **Resolve the Wikidata item by IMDb id (P345) when TMDB has none** — affects the 6 films with no Wikidata link. The pipeline today
   only learns a film's Wikidata id from TMDB's external ids; the same P345 lookup already used elsewhere in the repo would find items
   TMDB does not list. One network call per film; it adds genres only if the item has genre claims. Not run (existing data only).
2. **Classification rule, not data**: "insufficient" required *both* keywords and Wikidata genres. 25 of the 31 have at least one
   specific source (24 with Wikidata genres in which no horror-comedy/satire/body-horror connection is documented, 1 with keywords). Counting a film as
   classifiable when *either* specific source exists would leave **6** truly unclassifiable — a change to the diagnostic, not to scoring.
3. TMDB keywords cannot be recovered from any source the pipeline has (IMDb bulk files carry no keywords); for 28 films the honest state
   is "TMDB has none".

Reproduce: `PYTHONPATH=. python <scratchpad>/audit31/audit.py` (uses `pilot.ranking_diagnostic.Scored` with its reveal guard).

**Wording rule.** "No connection documented in that source" means only that the source's tags do not record one; it is never evidence that the film has no such connection.

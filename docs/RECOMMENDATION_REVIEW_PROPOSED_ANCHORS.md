# Proposed anchors for the recommendation review

Generated 2026-11-22 from the live pilot (feature build `pg_watched_v12_ddd_mood_fix_20261003`). Five films with the richest descriptive data, spread across decades, genres and directors, plus one deliberately sparse title. Chosen from coverage and spread only -- no rating or preference signal. Recommendations are **unwatched** titles; reasons are the largest real contributions to each score. Open the pilot (see the handoff, section 20) to try any of them.

**What to judge.** The scoring is unchanged (equal weight per available component), so for many rich anchors the three biggest reasons are generic -- same language, country, decade, runtime. The pilot therefore also prints a separate "Strongest content reasons" line (genre, themes, keywords, plot text) whenever generic signals crowd the top three. The unwatched pool is 231 films, which limits how close a match can be.

## Camille (1936) -- rich data
Drama, Romance; 14 of 17 feature components.

- **Zoo in Budapest (1933)** -- score 0.65, 9 components. Same original language (en) (17%); Same origin country (US) (17%); From the same decade (1930s) (17%)
- **The Toast of New York (1937)** -- score 0.61, 9 components. Same original language (en) (18%); Same origin country (US) (18%); From the same decade (1930s) (18%)
- **Vigil in the Night (1940)** -- score 0.60, 9 components. Same original language (en) (19%); Same origin country (US) (19%); Shares the genre(s) Drama, Romance (19%)

## The African Queen (1951) -- rich data
Adventure, Drama, Romance; 14 of 17 feature components.

- **A King in New York (1957)** -- score 0.63, 10 components. Same original language (en) (16%); From the same decade (1950s) (16%); Similar runtime and title format (16%)
- **I Confess (1953)** -- score 0.56, 10 components. Same original language (en) (18%); From the same decade (1950s) (18%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (16%)
- **The Chaplin Revue (1959)** -- score 0.55, 9 components. Same original language (en) (20%); From the same decade (1950s) (20%); Same origin country (GB, US) (20%)

## A Clockwork Orange (1971) -- rich data
Crime, Sci-Fi; 14 of 17 feature components.

- **The Exorcist (1973)** -- score 0.57, 11 components. Same original language (en) (16%); Same origin country (US) (16%); From the same decade (1970s) (16%)
- **Pitch Black (2000)** -- score 0.56, 10 components. Same original language (en) (18%); Same origin country (US) (18%); Similar runtime and title format (18%)
- **Life (2017)** -- score 0.54, 10 components. Same original language (en) (19%); Same origin country (US) (19%); Similar runtime and title format (17%)

## The Fresh Prince of Bel-Air (1990) -- SPARSE data (on purpose)
Comedy; 5 of 17 feature components. Missing: TMDB keywords, TMDB/Wikidata genres, Wikidata themes, origin country, original language, plot/overview text.
TMDB detail now exists for it, but the frozen feature build predates that, so scoring cannot use it.

- **Army of Darkness (1992)** -- score 0.66, 4 components. From the same decade (1990s) (38%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (37%); Shares the genre(s) Comedy (27%)
- **The Hudsucker Proxy (1994)** -- score 0.55, 4 components. From the same decade (1990s) (46%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (43%); Shares the genre(s) Comedy (26%)
- **Oscar (1991)** -- score 0.53, 4 components. From the same decade (1990s) (47%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (37%); Shares the genre(s) Comedy (33%)

## Frida (2002) -- rich data
Biography, Drama, Romance; 14 of 17 feature components.

- **Shooter (2007)** -- score 0.58, 10 components. Same original language (en) (17%); Same origin country (US) (17%); From the same decade (2000s) (17%)
- **The Gay Divorcee (1934)** -- score 0.56, 10 components. Same original language (en) (18%); Same origin country (US) (18%); Similar DoesTheDogDie content-warning profile (18%)
- **Pitch Black (2000)** -- score 0.54, 10 components. Same original language (en) (19%); Same origin country (US) (19%); From the same decade (2000s) (19%)

## Another Round (2020) -- rich data
Comedy, Drama; 14 of 17 feature components.

- **Frankenstein (2025)** -- score 0.43, 10 components. From the same decade (2020s) (23%); Similar runtime and title format (23%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (19%)
- **The Menu (2022)** -- score 0.42, 10 components. From the same decade (2020s) (24%); Similar runtime and title format (23%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (18%)
- **A King in New York (1957)** -- score 0.38, 10 components. Shares the genre(s) Comedy, Drama (26%); Similar runtime and title format (25%); Shares the extended classification(s) Comedy, Drama, comedy film, drama film (21%)

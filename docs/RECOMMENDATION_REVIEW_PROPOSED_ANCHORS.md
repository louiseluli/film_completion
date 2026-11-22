# Proposed anchors for the recommendation review (Films view)

Generated 2026-11-22 from the live pilot (feature build `pg_watched_v12_ddd_mood_fix_20261003`), Films view, unwatched pool. Five films with the richest descriptive data, spread across decades, genres and directors, plus *Night Creatures* as the lower-coverage film. Chosen from coverage and spread only -- no rating or preference signal. *The Fresh Prince of Bel-Air* moved to the TV view. Reasons are the largest real contributions to each score.

**What to judge.** Scoring is unchanged (equal weight per available component), so for many rich anchors the three biggest reasons are generic -- same language, country, decade, runtime. The pilot also prints a separate "Strongest content reasons" line (genre, themes, keywords, plot text) when generic signals crowd the top. The unwatched Films pool is 231 titles, which limits how close a match can be.

## Camille (1936) -- rich data
Film; Drama, Romance; 14 of 17 feature components.

- **Zoo in Budapest (1933)** -- score 0.65, 9 components. Same original language (en) (17%); Same origin country (US) (17%); From the same decade (1930s) (17%)
- **The Toast of New York (1937)** -- score 0.61, 9 components. Same original language (en) (18%); Same origin country (US) (18%); From the same decade (1930s) (18%)
- **Vigil in the Night (1940)** -- score 0.60, 9 components. Same original language (en) (19%); Same origin country (US) (19%); Shares the genre(s) Drama, Romance (19%)

## The African Queen (1951) -- rich data
Film; Adventure, Drama, Romance; 14 of 17 feature components.

- **A King in New York (1957)** -- score 0.63, 10 components. Same original language (en) (16%); From the same decade (1950s) (16%); Similar runtime and title format (16%)
- **I Confess (1953)** -- score 0.56, 10 components. Same original language (en) (18%); From the same decade (1950s) (18%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (16%)
- **The Chaplin Revue (1959)** -- score 0.55, 9 components. Same original language (en) (20%); From the same decade (1950s) (20%); Same origin country (GB, US) (20%)

## Night Creatures (1962) -- lower coverage (on purpose)
Film; Action, Adventure, Drama; 10 of 17 feature components. Missing: DoesTheDogDie content topics, TMDB keywords, Wikidata themes.

- **Bitter Harvest (1963)** -- score 0.68, 8 components. Same original language (en) (18%); Same origin country (GB) (18%); From the same decade (1960s) (18%)
- **The Big Day (1960)** -- score 0.67, 8 components. Same original language (en) (19%); From the same decade (1960s) (19%); Similar runtime and title format (18%)
- **Father Came Too! (1964)** -- score 0.57, 8 components. Same original language (en) (22%); From the same decade (1960s) (22%); Similar runtime and title format (19%)

## A Clockwork Orange (1971) -- rich data
Film; Crime, Sci-Fi; 14 of 17 feature components.

- **The Exorcist (1973)** -- score 0.57, 11 components. Same original language (en) (16%); Same origin country (US) (16%); From the same decade (1970s) (16%)
- **Pitch Black (2000)** -- score 0.56, 10 components. Same original language (en) (18%); Same origin country (US) (18%); Similar runtime and title format (18%)
- **Life (2017)** -- score 0.54, 10 components. Same original language (en) (19%); Same origin country (US) (19%); Similar runtime and title format (17%)

## Frida (2002) -- rich data
Film; Biography, Drama, Romance; 14 of 17 feature components.

- **Shooter (2007)** -- score 0.58, 10 components. Same original language (en) (17%); Same origin country (US) (17%); From the same decade (2000s) (17%)
- **The Gay Divorcee (1934)** -- score 0.56, 10 components. Same original language (en) (18%); Same origin country (US) (18%); Similar DoesTheDogDie content-warning profile (18%)
- **Pitch Black (2000)** -- score 0.54, 10 components. Same original language (en) (19%); Same origin country (US) (19%); From the same decade (2000s) (19%)

## Another Round (2020) -- rich data
Film; Comedy, Drama; 14 of 17 feature components.

- **Frankenstein (2025)** -- score 0.43, 10 components. From the same decade (2020s) (23%); Similar runtime and title format (23%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (19%)
- **The Menu (2022)** -- score 0.42, 10 components. From the same decade (2020s) (24%); Similar runtime and title format (23%); Similar rating/vote-count/popularity profile (not necessarily similar critical reception) (18%)
- **A King in New York (1957)** -- score 0.38, 10 components. Shares the genre(s) Comedy, Drama (26%); Similar runtime and title format (25%); Shares the extended classification(s) Comedy, Drama, comedy film, drama film (21%)

# Decade round — masked preview (read-only dry run)

Generated 2026-11-30 from production data, read-only (`python -m pilot.decade_round preview`). **Nothing was frozen anywhere**: the round exists only as this plan; Reviews 1 and 2, live scoring and production are untouched. Candidate names and ids are hidden; anchors are films already watched.

Round `decade-2026-11` — variant `live-minus-decade@1`

- Pinned build: `pg_watched_v12_ddd_mood_fix_20261003`; eligible films: 231 (fingerprint `28e05af432254d95…`); variant fingerprint `b2d87c9a14015ed1…`; rules fingerprint `dc8fce496ea218f5…`

### Anchor: Thir13en Ghosts (2001)  — Film
- Checks: baseline top five = live endpoint **yes**; first 10 match **yes**; only `era_vector` omitted **yes**; same candidates in both runs **yes**; exact tie at the cutoff: {'live': False, 'without_decade': False}
- Lists: 2 shared (shown once), 3 live-only, 3 without-decade-only
- 8 films shown in this shuffled order; what the reviewer sees for each (names hidden):

Reviewer view, in the frozen display order (no group, rank or score is shown to the reviewer):

- Film 1: year, type, runtime, genres, directors, plot, cast, tagline, keywords×4, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 2: year, type, runtime, genres, directors, plot, cast, tagline, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 3: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 4: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 5: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 6: year, type, runtime, genres, directors, plot, cast, tagline, keywords×9, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 7: year, type, runtime, genres, directors, plot, cast, tagline, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 8: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure

Controller-only structure (sorted by group, then rank; not in display order, no names):

| group | live rank → without-decade rank |
|---|---|
| shared | 1 → 1 |
| shared | 5 → 5 |
| live_only | 2 → 14 |
| live_only | 3 → 13 |
| live_only | 4 → 24 |
| variant_only | 6 → 2 |
| variant_only | 9 → 3 |
| variant_only | 13 → 4 |

### Anchor: My Favorite Wife (1940)  — Film
- Checks: baseline top five = live endpoint **yes**; first 10 match **yes**; only `era_vector` omitted **yes**; same candidates in both runs **yes**; exact tie at the cutoff: {'live': False, 'without_decade': False}
- Lists: 4 shared (shown once), 1 live-only, 1 without-decade-only
- 6 films shown in this shuffled order; what the reviewer sees for each (names hidden):

Reviewer view, in the frozen display order (no group, rank or score is shown to the reviewer):

- Film 1: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 2: year, type, runtime, genres, directors, plot, cast, tagline, keywords×3, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 3: year, type, runtime, genres, directors, plot, cast, tagline, keywords×5, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 4: year, type, runtime, genres, directors, plot, tagline, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 5: year, type, runtime, genres, directors, plot, cast, keywords×1, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 6: year, type, runtime, genres, directors, plot, cast, language, country, IMDb link; marks Good / Maybe / Poor / Not sure

Controller-only structure (sorted by group, then rank; not in display order, no names):

| group | live rank → without-decade rank |
|---|---|
| shared | 1 → 4 |
| shared | 2 → 1 |
| shared | 4 → 2 |
| shared | 5 → 5 |
| live_only | 3 → 17 |
| variant_only | 6 → 3 |

### Anchor: The Wicker Man (1973)  — Film
- Checks: baseline top five = live endpoint **yes**; first 10 match **yes**; only `era_vector` omitted **yes**; same candidates in both runs **yes**; exact tie at the cutoff: {'live': False, 'without_decade': False}
- Lists: 4 shared (shown once), 1 live-only, 1 without-decade-only
- 6 films shown in this shuffled order; what the reviewer sees for each (names hidden):

Reviewer view, in the frozen display order (no group, rank or score is shown to the reviewer):

- Film 1: year, type, runtime, genres, directors, plot, cast, tagline, keywords×3, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 2: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 3: year, type, runtime, genres, directors, plot, cast, tagline, keywords×5, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 4: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 5: year, type, runtime, genres, directors, plot, cast, tagline, keywords×10, language, country, IMDb link; marks Good / Maybe / Poor / Not sure
- Film 6: year, type, runtime, genres, directors, plot, cast, language, country, IMDb link; marks Good / Maybe / Poor / Not sure

Controller-only structure (sorted by group, then rank; not in display order, no names):

| group | live rank → without-decade rank |
|---|---|
| shared | 1 → 4 |
| shared | 3 → 1 |
| shared | 4 → 3 |
| shared | 5 → 2 |
| live_only | 2 → 16 |
| variant_only | 7 → 5 |

**Hidden until the anchor is revealed:** ranks, scores, reasons, and which ranking picked each film. Ratings and popularity are never shown.

**Reading rule (fixed before any mark):**
- per_anchor: variant wins an anchor only with MORE Good and FEWER Poor than live among exclusive picks; live wins by the same test the other way; otherwise no winner. An anchor whose lists are identical has no difference to judge.
- round: the variant 'shows promise' only if it wins at least 2 of the 3 anchors (live promise is reported the same way).
- separate_counts: Good, Maybe, Poor and Not sure are always reported separately; Maybe and Not sure are never merged or dropped.
- fragility: a win is FRAGILE if counting the loser's Not sure marks as Good and the winner's Not sure marks as Poor would remove it; a round verdict that depends on a fragile win is reported as fragile.
- consequence: even a promising result earns another test, never a scoring change; live scoring stays as is.
- no_pooling: no composite score, no pooled percentage across anchors, no significance claim.

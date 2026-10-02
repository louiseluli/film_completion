"""Plain-language shared-feature explanations, derived directly from
the raw underlying evidence (genre names, theme labels, director
names, keyword strings) rather than from the abstract similarity
vectors -- a cosine score on a one-hot vector doesn't carry labels,
and re-deriving the real overlap directly is the only way to state
"both are X" honestly."""
from __future__ import annotations


def shared_features(cur, anchor_tconst: str, candidate_tconst: str) -> dict:
    cur.execute(
        "SELECT tconst, genre FROM core.title_genres_imdb WHERE tconst = ANY(%s)",
        ([anchor_tconst, candidate_tconst],),
    )
    imdb_genres: dict[str, set] = {}
    for t, g in cur.fetchall():
        imdb_genres.setdefault(t, set()).add(g)
    shared_imdb_genres = sorted(imdb_genres.get(anchor_tconst, set()) & imdb_genres.get(candidate_tconst, set()))

    cur.execute(
        "SELECT tcm.tconst, p.primary_name FROM core.title_crew_members tcm "
        "JOIN core.persons p ON p.nconst = tcm.nconst "
        "WHERE tcm.role = 'director' AND tcm.tconst = ANY(%s)", ([anchor_tconst, candidate_tconst],),
    )
    directors: dict[str, set] = {}
    for t, name in cur.fetchall():
        directors.setdefault(t, set()).add(name)
    shared_directors = sorted(directors.get(anchor_tconst, set()) & directors.get(candidate_tconst, set()))

    cur.execute(
        "SELECT tconst, theme_label FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)",
        ([anchor_tconst, candidate_tconst],),
    )
    themes: dict[str, set] = {}
    for t, label in cur.fetchall():
        themes.setdefault(t, set()).add(label or "")
    shared_themes = sorted((themes.get(anchor_tconst, set()) & themes.get(candidate_tconst, set())) - {""})

    cur.execute(
        "SELECT tconst, keyword FROM enrichment.tmdb_keywords WHERE tconst = ANY(%s)",
        ([anchor_tconst, candidate_tconst],),
    )
    keywords: dict[str, set] = {}
    for t, kw in cur.fetchall():
        keywords.setdefault(t, set()).add(kw)
    shared_keywords = sorted(keywords.get(anchor_tconst, set()) & keywords.get(candidate_tconst, set()))[:5]

    cur.execute("SELECT tconst, start_year FROM core.titles WHERE tconst = ANY(%s)", ([anchor_tconst, candidate_tconst],))
    years = dict(cur.fetchall())
    anchor_decade = (years.get(anchor_tconst) // 10 * 10) if years.get(anchor_tconst) else None
    candidate_decade = (years.get(candidate_tconst) // 10 * 10) if years.get(candidate_tconst) else None
    same_decade = anchor_decade is not None and anchor_decade == candidate_decade

    cur.execute(
        "SELECT tconst, original_language FROM enrichment.tmdb_detail WHERE tconst = ANY(%s)",
        ([anchor_tconst, candidate_tconst],),
    )
    langs = dict(cur.fetchall())
    same_language = (
        langs.get(anchor_tconst) is not None and langs.get(anchor_tconst) == langs.get(candidate_tconst)
    )

    return {
        "shared_imdb_genres": shared_imdb_genres,
        "shared_directors": shared_directors,
        "shared_themes": shared_themes,
        "shared_keywords": shared_keywords,
        "same_decade": same_decade,
        "decade": candidate_decade if same_decade else None,
        "same_language": same_language,
        "language": langs.get(candidate_tconst) if same_language else None,
    }


def explanation_text(shared: dict) -> str:
    parts = []
    if shared["shared_directors"]:
        parts.append(f"directed by {', '.join(shared['shared_directors'])}")
    if shared["shared_imdb_genres"]:
        parts.append(f"shares the genre(s) {', '.join(shared['shared_imdb_genres'])}")
    if shared["shared_themes"]:
        parts.append(f"shares the theme(s) {', '.join(shared['shared_themes'])}")
    if shared["same_decade"] and shared["decade"]:
        parts.append(f"from the same decade ({shared['decade']}s)")
    if shared["shared_keywords"]:
        parts.append(f"shares keywords: {', '.join(shared['shared_keywords'])}")
    if shared["same_language"] and shared["language"]:
        parts.append(f"same original language ({shared['language']})")
    if not parts:
        return "Similar overall profile, but no single standout shared feature to name."
    return "Both " + "; ".join(parts) + "."

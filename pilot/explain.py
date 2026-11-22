"""Plain-language shared-feature explanations, derived directly from
the raw underlying evidence (genre names, theme labels, director
names, keyword strings) rather than from the abstract similarity
vectors -- a cosine score on a one-hot vector doesn't carry labels,
and re-deriving the real overlap directly is the only way to state
"both are X" honestly."""
from __future__ import annotations

from pilot.similarity import SIMILARITY_COMPONENTS, COMPONENT_LABELS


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
        "SELECT genre, 'tmdb' AS src FROM enrichment.tmdb_genres WHERE tconst=%s "
        "UNION SELECT genre_label, 'wikidata' FROM enrichment.wikidata_genres WHERE tconst=%s",
        (anchor_tconst, anchor_tconst),
    )
    anchor_ext_genres = {r[0] for r in cur.fetchall() if r[0]}
    cur.execute(
        "SELECT genre, 'tmdb' AS src FROM enrichment.tmdb_genres WHERE tconst=%s "
        "UNION SELECT genre_label, 'wikidata' FROM enrichment.wikidata_genres WHERE tconst=%s",
        (candidate_tconst, candidate_tconst),
    )
    candidate_ext_genres = {r[0] for r in cur.fetchall() if r[0]}
    shared_extended_genres = sorted(anchor_ext_genres & candidate_ext_genres)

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
        "SELECT tconst, original_language, origin_country FROM enrichment.tmdb_detail WHERE tconst = ANY(%s)",
        ([anchor_tconst, candidate_tconst],),
    )
    langs, countries = {}, {}
    for t, lang, origin in cur.fetchall():
        langs[t] = lang
        countries[t] = set(origin or [])
    same_language = (
        langs.get(anchor_tconst) is not None and langs.get(anchor_tconst) == langs.get(candidate_tconst)
    )
    shared_countries = sorted(countries.get(anchor_tconst, set()) & countries.get(candidate_tconst, set()))

    return {
        "shared_imdb_genres": shared_imdb_genres,
        "shared_directors": shared_directors,
        "shared_extended_genres": shared_extended_genres,
        "shared_themes": shared_themes,
        "shared_keywords": shared_keywords,
        "same_decade": same_decade,
        "decade": candidate_decade if same_decade else None,
        "same_language": same_language,
        "language": langs.get(candidate_tconst) if same_language else None,
        "shared_countries": shared_countries,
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


def _driver_text(component: str, score: float, shared: dict) -> str:
    """Text for one real driver. Components with a crisp overlap fact
    (genre, theme, keyword, decade, language, country) state it
    directly. Components with no discrete fact to name (text embedding,
    mood, quality, metadata) are described by what they actually
    measure -- and, for quality specifically, deliberately NOT as
    "equally acclaimed": a quality_vector match is a z-scored distance
    across [imdb_rating, imdb_votes, tmdb_rating, tmdb_votes,
    popularity] -- two films can score similarly there while having
    very different critical receptions (e.g. both very high-vote-count,
    one beloved and one polarizing), so the text says what was actually
    compared, not what it might be mistaken to mean."""
    if component == "imdb_genre_vector" and shared["shared_imdb_genres"]:
        return f"Shares the genre(s) {', '.join(shared['shared_imdb_genres'])}"
    if component == "extended_genre_vector" and shared["shared_extended_genres"]:
        return f"Shares the extended classification(s) {', '.join(shared['shared_extended_genres'])}"
    if component == "theme_vector" and shared["shared_themes"]:
        return f"Shares the theme(s) {', '.join(shared['shared_themes'])}"
    if component == "enrichment_keyword_vector" and shared["shared_keywords"]:
        return f"Shares keywords: {', '.join(shared['shared_keywords'])}"
    if component == "era_vector" and shared["same_decade"]:
        return f"From the same decade ({shared['decade']}s)"
    if component == "language_vector" and shared["same_language"]:
        return f"Same original language ({shared['language']})"
    if component == "country_vector" and shared["shared_countries"]:
        return f"Same origin country ({', '.join(shared['shared_countries'])})"
    if component == "combined_text_embedding":
        return "Similar plot/overview text" if score > 0.5 else "Some overlap in plot/overview text"
    if component == "mood_content_vector":
        return "Similar DoesTheDogDie content-warning profile"
    if component == "quality_vector":
        return "Similar rating/vote-count/popularity profile (not necessarily similar critical reception)"
    if component == "metadata_vector":
        return "Similar runtime and title format"
    return None


def build_explanation(cur, anchor_tconst: str, candidate_tconst: str, component_scores: dict) -> dict:
    """The driver/supporting-context split: a fact only counts as a
    ranking driver if pilot.similarity.SimilarityEngine actually scored
    the corresponding component for this pair (component_scores[name]
    is not None) -- never because the fact happens to be true. Every
    key actually present in component_scores is considered (in
    practice, production always passes the full SIMILARITY_COMPONENTS
    set), so the explanation never silently drops a real top
    contributor (a past bug: country/DDD/text/quality could out-rank
    genre for a pair but never appeared in the text at all). Drivers
    are ranked by their real measured contribution -- similarity *
    effective_weight, where effective_weight is 1/n_components_used
    for every available component (SimilarityEngine's actual,
    equal-weighted scoring rule; see pilot.similarity.overall_similarity)
    -- so sum(contribution for every component, available or not)
    reconstructs the real overall score exactly. shared_directors has
    no entry among the scored components at all, so it can never be a
    driver, only supporting context, regardless of how similar two
    films are."""
    shared = shared_features(cur, anchor_tconst, candidate_tconst)

    n = sum(1 for v in component_scores.values() if v is not None)
    total = len(component_scores)
    effective_weight = (1.0 / n) if n else 0.0

    drivers = []
    breakdown = []
    for component, score in component_scores.items():
        label = COMPONENT_LABELS.get(component, component)
        if score is None:
            breakdown.append({
                "component": component, "label": label,
                "raw_similarity": None, "effective_weight": 0.0, "contribution": 0.0, "available": False,
            })
            continue
        contribution = score * effective_weight
        breakdown.append({
            "component": component, "label": label,
            "raw_similarity": round(score, 4), "effective_weight": round(effective_weight, 4),
            "contribution": round(contribution, 4), "available": True,
        })
        text = _driver_text(component, score, shared)
        if text:
            drivers.append((contribution, score, text, component))
    drivers.sort(key=lambda x: x[0], reverse=True)

    supporting_context = []
    if shared["shared_directors"]:
        supporting_context.append(f"Also directed by {', '.join(shared['shared_directors'])}")

    if drivers:
        explanation = "Ranked highly because: " + "; ".join(d[2] for d in drivers[:4]) + "."
    else:
        explanation = "No single component drove this ranking strongly -- an overall profile match."
    if supporting_context:
        explanation += " " + "; ".join(supporting_context) + "."

    # Coverage note: states the redistribution MECHANISM (each available
    # component's weight grows to fill the gap left by unavailable ones,
    # per pilot.similarity.overall_similarity's equal-weighting rule) --
    # never a derived confidence percentage, and never a reason to hide
    # or exclude a sparse-coverage result. A real example that prompted
    # this: a 4-of-11-component pair and a 10-of-11-component pair can
    # show similar overall scores, but the 4-component one is built from
    # substantially less evidence, which the bare score alone doesn't
    # convey -- the component_breakdown table has the per-component
    # numbers; this sentence states what that table implies in words.
    if n == total:
        explanation += f" ({n} of {total} components available for this pair.)"
    elif n > 0:
        explanation += (
            f" ({n} of {total} components available for this pair -- each available component's "
            f"weight is increased to fill the gap, so this reflects less total evidence than a pair "
            f"with fuller coverage, not necessarily a weaker match.)"
        )
    else:
        explanation += f" (0 of {total} components available for this pair.)"

    return {
        "explanation": explanation,
        "ranking_drivers": [
            {"label": text, "raw_similarity": round(s, 4), "contribution": round(c, 4), "component": comp}
            for c, s, text, comp in drivers
        ],
        "supporting_context": supporting_context,
        "component_breakdown": breakdown,
        "coverage": {"n_available": n, "n_total": total},
        "shared": shared,
    }

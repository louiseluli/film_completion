"""READ-ONLY comparison: the live ranking versus a content-focused ranking, over the SAME
eligible candidates.

Nothing here changes scoring, the feature build, or any stored data. It exists so a reviewer can
see where the live score (equal weight over up to 11 components, several of them metadata: language,
country, decade, runtime/format, ratings) puts a title high mostly because of metadata, and what a
ranking by what the film is *about* would do instead.

Content signals (four, equally weighted among those that are available for the pair):
  plot      combined_text_embedding        (TMDB overview/tagline text)
  genres    imdb_genre_vector + extended_genre_vector   (mean of whichever exist)
  keywords  enrichment_keyword_vector      (TMDB keywords)
  themes    theme_vector                   (Wikidata themes)

MINIMUM EVIDENCE RULE (for the "qualifying" rankings): a candidate qualifies only if PLOT is
available for the pair AND at least one other content family is too. IMDb genres and the
supplemental TMDB/Wikidata genres count as ONE family ("genres") for this rule -- two genre sources
do not make two kinds of evidence -- but each keeps its own source label and value in the output.
A signal that is missing is reported as missing; an available signal with no overlap is a real 0.0.

Same rules as the live engine: a signal missing for the anchor OR the candidate is left out of
that pair's average, never treated as a zero -- so a title with only genres is scored on genres
alone. That is exactly why the comparison also reports, per result, WHICH signals were missing and
on whose side, and adds a third list restricted to candidates that have every signal the anchor
has, to show which results only rank because their other signals are absent.
"""
from __future__ import annotations

from pilot.dedup import exclude_anchor_and_duplicate_titles
from pilot.media import FILMS, check_media
from pilot.recommendation_service import candidate_pool, latest_build_id
from pilot.similarity import SimilarityEngine
from pilot.watched_membership import UNWATCHED, VALID_STATUSES

SIGNALS = {
    "plot": ("combined_text_embedding",),
    "genres": ("imdb_genre_vector", "extended_genre_vector"),
    "keywords": ("enrichment_keyword_vector",),
    "themes": ("theme_vector",),
}
SIGNAL_LABELS = {"plot": "plot/overview text", "genres": "genres (IMDb + TMDB/Wikidata)",
                 "keywords": "TMDB keywords", "themes": "Wikidata themes"}


def _signal_values(component_scores: dict) -> dict[str, float | None]:
    out = {}
    for signal, components in SIGNALS.items():
        vals = [component_scores[c] for c in components if component_scores.get(c) is not None]
        out[signal] = sum(vals) / len(vals) if vals else None
    return out


def _content_score(values: dict) -> tuple[float | None, int]:
    usable = [v for v in values.values() if v is not None]
    return (sum(usable) / len(usable), len(usable)) if usable else (None, 0)


def compare_rankings(
    cur, anchor_tconst: str, *, status: str = UNWATCHED, media: str = FILMS, include_unreleased: bool = False,
    top_n: int = 5,
) -> dict:
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {VALID_STATUSES}, got {status!r}")
    check_media(media)
    build_id = latest_build_id(cur)
    cur.execute("SELECT tconst FROM core.titles")
    all_tconsts = [r[0] for r in cur.fetchall()]
    if anchor_tconst not in all_tconsts:
        raise LookupError(f"{anchor_tconst} is not a known title.")

    # The very same eligible set, pool and engine the live recommendations use.
    pool = candidate_pool(cur, media, status, include_unreleased, all_tconsts=all_tconsts)
    eligible = pool["eligible"]
    eligible_set = set(eligible)
    engine = SimilarityEngine(cur, build_id, list({anchor_tconst, *eligible}))
    scored = [r for r in engine.recommend(anchor_tconst, top_n=len(eligible) + 1) if r["tconst"] in eligible_set]

    cur.execute("SELECT tconst, primary_title, start_year, title_type FROM core.titles WHERE tconst = ANY(%s)",
                ([anchor_tconst] + [r["tconst"] for r in scored],))
    meta = {t: (title, year, ttype) for t, title, year, ttype in cur.fetchall()}
    key_by_tconst = {t: (title, year) for t, (title, year, _tt) in meta.items()}

    anchor_has = {
        signal: any(engine._vec_for(anchor_tconst, c) is not None for c in components)
        for signal, components in SIGNALS.items()
    }

    rows = {}
    for r in scored:
        values = _signal_values(r["component_scores"])
        score, n_used = _content_score(values)
        missing = []
        for signal, components in SIGNALS.items():
            if values[signal] is None:
                cand_has = any(engine._vec_for(r["tconst"], c) is not None for c in components)
                missing.append({"signal": signal, "side": "anchor" if not anchor_has[signal] else "candidate",
                                "candidate_also_lacks": (not cand_has) if not anchor_has[signal] else None})
        rows[r["tconst"]] = {
            "tconst": r["tconst"], "primary_title": meta[r["tconst"]][0], "start_year": meta[r["tconst"]][1],
            "title_type": meta[r["tconst"]][2],
            "current_score": r["score"], "current_components_used": r["n_components_used"],
            "content_score": score, "content_signals_used": n_used,
            "signal_values": {k: (round(v, 3) if v is not None else None) for k, v in values.items()},
            "missing_signals": missing,
            "candidate_missing": [m["signal"] for m in missing if m["side"] == "candidate"],
            "component_scores": r["component_scores"],
        }

    for t, rw in rows.items():
        cs = next(r for r in scored if r["tconst"] == t)["component_scores"]
        rw["genre_by_source"] = {"imdb": cs.get("imdb_genre_vector"), "tmdb_wikidata": cs.get("extended_genre_vector")}
        rw["signal_states"] = {k: ("missing" if v is None else "available") for k, v in rw["signal_values"].items()}
        rw["zero_overlap_signals"] = [k for k, v in rw["signal_values"].items() if v is not None and v <= 0.0]
        others = [k for k in ("genres", "keywords", "themes") if rw["signal_values"][k] is not None]
        rw["qualifies"] = rw["signal_values"]["plot"] is not None and bool(others)
        rw["fails_rule_because"] = (
            None if rw["qualifies"] else
            ("no plot text for this pair" if rw["signal_values"]["plot"] is None
             else "plot only: no genre, keyword or theme signal for this pair")
        )

    # Live order = engine order (score desc), then the same duplicate/anchor-title exclusion the live
    # recommendations apply. Content order is built the same way from the content score.
    current_order = exclude_anchor_and_duplicate_titles(key_by_tconst[anchor_tconst], scored, key_by_tconst.get)
    current_rank = {r["tconst"]: i + 1 for i, r in enumerate(current_order)}

    def order_by_content(candidates: list[dict]) -> list[dict]:
        ranked = sorted((c for c in candidates if c["content_score"] is not None),
                        key=lambda c: (-c["content_score"], c["tconst"]))
        return exclude_anchor_and_duplicate_titles(key_by_tconst[anchor_tconst], ranked, key_by_tconst.get)

    content_order = order_by_content(list(rows.values()))
    content_rank = {c["tconst"]: i + 1 for i, c in enumerate(content_order)}

    # Candidates that have EVERY signal the anchor has: no result in this list is helped or hurt by a
    # missing signal, so it shows what the content ranking looks like on level ground.
    anchor_signals = [s for s, has in anchor_has.items() if has]
    full = [c for c in rows.values() if not c["candidate_missing"]]
    full_order = order_by_content(full)
    full_rank = {c["tconst"]: i + 1 for i, c in enumerate(full_order)}

    def row(tconst: str) -> dict:
        r = dict(rows[tconst])
        r["current_rank"] = current_rank.get(tconst)
        r["content_rank"] = content_rank.get(tconst)
        r["full_coverage_content_rank"] = full_rank.get(tconst)
        r["rests_on_partial_signals"] = bool(r["candidate_missing"])
        # thin = few signals RELATIVE TO WHAT THE ANCHOR HAS (two of two is complete, two of four is not)
        r["thin_content_score"] = r["content_signals_used"] <= 2 and r["content_signals_used"] < len(anchor_signals)
        return r

    qualifying = [c for c in rows.values() if c["qualifies"]]
    qualifying_set = {c["tconst"] for c in qualifying}
    qual_content_order = order_by_content(qualifying)
    qual_content_rank = {c["tconst"]: i + 1 for i, c in enumerate(qual_content_order)}
    live_qualifying_order = [r for r in current_order if r["tconst"] in qualifying_set]
    live_qualifying_rank = {r["tconst"]: i + 1 for i, r in enumerate(live_qualifying_order)}

    def qrow(tconst: str) -> dict:
        r = row(tconst)
        r["live_rank_among_qualifying"] = live_qualifying_rank.get(tconst)
        r["content_rank_among_qualifying"] = qual_content_rank.get(tconst)
        return r

    live_top_qualifying = [qrow(r["tconst"]) for r in live_qualifying_order[:top_n]]
    content_top_qualifying = [qrow(c["tconst"]) for c in qual_content_order[:top_n]]
    failing = [c for c in rows.values() if not c["qualifies"]]
    failing_breakdown = {
        "no_plot": sum(1 for c in failing if c["signal_values"]["plot"] is None),
        "plot_only": sum(1 for c in failing if c["signal_values"]["plot"] is not None),
    }
    current_top = [qrow(r["tconst"]) for r in current_order[:top_n]]
    content_top = [row(c["tconst"]) for c in content_order[:top_n]]
    full_top = [row(c["tconst"]) for c in full_order[:top_n]]

    cur_set, con_set, full_set = ({x["tconst"] for x in lst} for lst in (current_top, content_top, full_top))
    coverage = {
        signal: {
            "label": SIGNAL_LABELS[signal], "anchor_has": anchor_has[signal],
            "candidates_with_signal": sum(1 for c in rows.values() if c["signal_values"][signal] is not None),
        } for signal in SIGNALS
    }
    notes = []
    lacking = [SIGNAL_LABELS[s] for s, has in anchor_has.items() if not has]
    if lacking:
        notes.append(
            f"The anchor itself has no {', '.join(lacking)}, so for EVERY candidate that signal is unavailable and the "
            f"content comparison rests on {', '.join(SIGNAL_LABELS[s] for s in anchor_signals)} only."
        )
    partial_in_content = [x["primary_title"] for x in content_top if x["rests_on_partial_signals"]]
    if partial_in_content:
        notes.append(
            f"{len(partial_in_content)} of the content top {top_n} ({'; '.join(partial_in_content)}) rank on fewer signals "
            f"than the anchor has, because the candidate itself lacks some."
        )
    only_partial = [x["primary_title"] for x in content_top if x["tconst"] not in full_set]
    if only_partial:
        notes.append(
            f"Not in the top {top_n} among candidates with full signal coverage: {'; '.join(only_partial)} -- their place depends on a missing signal."
        )
    n_anchor_signals = len(anchor_signals)
    thin_content = [f"{x['primary_title']} ({x['content_signals_used']} signal{'s' if x['content_signals_used'] != 1 else ''})"
                    for x in content_top if x["content_signals_used"] <= 2 and n_anchor_signals > 2]
    if thin_content:
        notes.append(
            f"Averaging only the signals that exist lets thinly-covered titles rank first on content: "
            f"{'; '.join(thin_content)}. A high content score from one or two signals is weaker evidence than a "
            f"moderate score from all {n_anchor_signals}."
        )
    thin_current = [x["primary_title"] for x in current_top if x["thin_content_score"]]
    if thin_current and n_anchor_signals > 2:
        notes.append(
            f"Current top-{top_n} results whose content score rests on only 1-2 signals: {'; '.join(thin_current)}."
        )
    if n_anchor_signals <= 2:
        best_current = min((x["content_rank"] or 10**9) for x in current_top)
        notes.append(
            f"With only {n_anchor_signals} content signals available for this anchor, the current top {top_n} sit at content "
            f"ranks {', '.join(str(x['content_rank']) for x in current_top)} of {len(content_order)}: their live rank "
            f"therefore rests mostly on the non-content components (language, country, decade, runtime/format, ratings), not on plot or genre overlap."
        )

    top_sets = {
        "live_all": {x["tconst"] for x in current_top},
        "live_qualifying": {x["tconst"] for x in live_top_qualifying},
        "content_qualifying": {x["tconst"] for x in content_top_qualifying},
    }
    rule_overlaps = {
        "exclusion_effect_live_all_vs_live_qualifying": len(top_sets["live_all"] & top_sets["live_qualifying"]),
        "scoring_effect_live_qualifying_vs_content_qualifying": len(top_sets["live_qualifying"] & top_sets["content_qualifying"]),
        "live_all_vs_content_qualifying": len(top_sets["live_all"] & top_sets["content_qualifying"]),
        "top_n": top_n,
    }
    return {
        "minimum_evidence_rule": {
            "text": "plot must be available for the pair AND at least one other content family (genres, keywords or themes); "
                    "IMDb and TMDB/Wikidata genres are one family for the rule but keep separate source labels",
            "qualifying_count": len(qualifying), "failing_count": len(failing), "failing_breakdown": failing_breakdown,
            # context only (not applied): how many would qualify if two OTHER families were required
            "stricter_rule_plot_plus_two_other_families": sum(
                1 for c in rows.values()
                if c["signal_values"]["plot"] is not None
                and sum(1 for k in ("genres", "keywords", "themes") if c["signal_values"][k] is not None) >= 2),
            "live_top_among_qualifying": live_top_qualifying, "content_top_among_qualifying": content_top_qualifying,
            "overlaps": rule_overlaps,
        },
        "anchor": {"tconst": anchor_tconst, "primary_title": meta[anchor_tconst][0], "start_year": meta[anchor_tconst][1],
                   "title_type": meta[anchor_tconst][2]},
        "build_id": build_id, "status": status, "media": media, "include_unreleased": include_unreleased,
        "candidate_pool_breakdown": pool["breakdown"], "scored_candidates": len(scored),
        "content_scored_candidates": len(content_order), "candidates_with_full_signal_coverage": len(full),
        "method": {
            "current": "live score: equal weight over the (up to 11) scored components available for the pair",
            "content": "equal weight over the content signals available for the pair: " + "; ".join(
                f"{SIGNAL_LABELS[k]} = {' + '.join(v)}" for k, v in SIGNALS.items()),
            "full_coverage": "content ranking restricted to candidates that have every content signal the anchor has",
            "read_only": True,
        },
        "rank_maps": {"live_rank_all": current_rank, "content_rank_among_qualifying": qual_content_rank,
                      "live_rank_among_qualifying": live_qualifying_rank},
        "signal_coverage": coverage, "current_top": current_top, "content_top": content_top,
        "content_top_full_coverage": full_top,
        "overlap": {"current_vs_content": len(cur_set & con_set), "content_vs_full_coverage": len(con_set & full_set),
                    "top_n": top_n},
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Markdown report (read-only; `python -m pilot.content_comparison tt... tt... > report.md`)
# ---------------------------------------------------------------------------

def _cell(v, digits=2):
    """missing is NOT zero: an available signal with no overlap is shown as 0.00 (no overlap)."""
    if v is None:
        return "*missing*"
    return f"{v:.{digits}f} (no overlap)" if v <= 0.0 else f"{v:.{digits}f}"


def _table(rows: list[dict], *, content_rank_key: str = "content_rank_among_qualifying") -> list[str]:
    out = ["| # | Title | Live rank: all / among qualifying | Content rank among qualifying / score | plot | IMDb genres | TMDB/Wikidata genres | keywords | themes |",
           "|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        sv, gs = r["signal_values"], r["genre_by_source"]
        qual = r.get("live_rank_among_qualifying")
        out.append(
            f"| {i} | **{r['primary_title']}** ({r['start_year']}) | {r['current_rank']} / {qual if qual else 'fails rule'} | "
            f"{r.get(content_rank_key) or 'fails rule'} / {_cell(r['content_score'])} ({r['content_signals_used']} of 4 families) | "
            f"{_cell(sv['plot'])} | {_cell(gs['imdb'])} | {_cell(gs['tmdb_wikidata'])} | {_cell(sv['keywords'])} | {_cell(sv['themes'])} |"
        )
    return out


def render_markdown(results: list[dict]) -> str:
    first = results[0]
    b0 = first["candidate_pool_breakdown"]
    rule = first["minimum_evidence_rule"]["text"]
    lines = [
        "# Ranking review: live score vs. a content-focused alternative with a minimum evidence rule",
        "",
        f"Read-only. Generated 2026-11-23 from feature build `{first['build_id']}`, **{first['media']} view, {first['status']} pool**: "
        f"the same **{b0['eligible']} eligible films** the pilot ranks ({b0['in_catalog_for_view_and_status']} in the catalog"
        + (f"; excluded: {', '.join(e['primary_title'] + ' (TMDB ' + e['release_status'] + ')' for e in b0['excluded'])}" if b0["excluded"] else "") + "). "
        "Nothing here changes scoring, the feature build or any stored data.",
        "",
        "## Method",
        "",
        "- **Live** = the score the pilot shows: equal-weight average over the (up to 11) scored components available for the pair, "
        "including metadata (language, country, decade, runtime/format, ratings/popularity).",
        "- **Content** = equal-weight average over the available content families: plot/overview text; genres; TMDB keywords; Wikidata themes. "
        "IMDb genres and TMDB/Wikidata genres are **one family** (their values are averaged for the score) but are shown separately with their sources.",
        f"- **Minimum evidence rule**: {rule}.",
        "- **Missing is not zero.** *missing* means the signal could not be compared for that pair (left out of the average); "
        "*0.00 (no overlap)* means it was compared and nothing was shared.",
        "- To tell exclusion from scoring, three lists per anchor: the live top five over all eligible films; the live top five among only the "
        "qualifying films (the same live scores, rule applied); and the content top five among the qualifying films. "
        "If the first two differ, the rule changed the list; if the last two differ, scoring did.",
        "",
    ]
    for r in results:
        a, m = r["anchor"], r["minimum_evidence_rule"]
        o = m["overlaps"]
        lines += [f"## {a['primary_title']} ({a['start_year']})", ""]
        lines += [
            f"**Rule outcome:** {m['qualifying_count']} of {r['scored_candidates']} candidates qualify; **{m['failing_count']} fail** "
            f"({m['failing_breakdown']['no_plot']} with no plot text for the pair, {m['failing_breakdown']['plot_only']} with plot but no other family). "
            f"For context, requiring plot plus *two* other families would leave {m['stricter_rule_plot_plus_two_other_families']}"
            + (" (this anchor has no keywords or themes, so only plot and genres can ever be compared and no candidate could meet it)."
               if sum(1 for v in r["signal_coverage"].values() if v["anchor_has"]) < 3 else "."),
            "",
            f"**Where the change comes from:** exclusion — the live top five and the live top five among qualifying share **{o['exclusion_effect_live_all_vs_live_qualifying']} of {o['top_n']}**; "
            f"scoring — the live top five among qualifying and the content top five share **{o['scoring_effect_live_qualifying_vs_content_qualifying']} of {o['top_n']}**.",
            "",
        ]
        cov = r["signal_coverage"]
        lines += ["| Signal | Anchor has it | Candidates where it is usable for the pair |", "|---|---|---|"]
        for k, v in cov.items():
            lines.append(f"| {v['label']} | {'yes' if v['anchor_has'] else '**no**'} | {v['candidates_with_signal']} |")
        lines += ["", "### Live top five (all eligible films)", ""] + _table(r["current_top"]) + [""]
        lines += ["### Live top five among qualifying films", ""] + _table(m["live_top_among_qualifying"]) + [""]
        lines += ["### Content top five among qualifying films", ""] + _table(m["content_top_among_qualifying"]) + [""]
        thin = [x["primary_title"] for x in m["content_top_among_qualifying"] if x["content_signals_used"] <= 2 and len([k for k, v in cov.items() if v["anchor_has"]]) > 2]
        notes = [n for n in r["notes"] if "Averaging only" not in n and "Not in the top" not in n and "rank on fewer signals" not in n]
        if thin:
            notes.append(f"{len(thin)} of the content top five ({'; '.join(thin)}) pass the rule on exactly two families (plot + genres) because keywords and themes are missing for them.")
        lines += ["### Notes", ""] + [f"- {n}" for n in notes] + [""]
    return "\n".join(lines)


if __name__ == "__main__":
    import os
    import sys

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    conn.set_session(readonly=True)
    cur = conn.cursor()
    print(render_markdown([compare_rankings(cur, t) for t in sys.argv[1:]]))

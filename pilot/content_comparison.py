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
        }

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

    current_top = [row(r["tconst"]) for r in current_order[:top_n]]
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

    return {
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
        "signal_coverage": coverage, "current_top": current_top, "content_top": content_top,
        "content_top_full_coverage": full_top,
        "overlap": {"current_vs_content": len(cur_set & con_set), "content_vs_full_coverage": len(con_set & full_set),
                    "top_n": top_n},
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Markdown report (read-only; `python -m pilot.content_comparison tt... tt... > report.md`)
# ---------------------------------------------------------------------------

def _fmt(v, digits=2):
    return "—" if v is None else f"{v:.{digits}f}"


def _table(rows: list[dict]) -> list[str]:
    out = ["| # | Title | Live rank / score | Content rank / score | plot | genres | keywords | themes | Missing signals |",
           "|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        sv = r["signal_values"]
        missing = "; ".join(f"{m['signal']} ({m['side']})" for m in r["missing_signals"]) or "none"
        flag = " ⚠" if r["rests_on_partial_signals"] or r["thin_content_score"] else ""
        out.append(
            f"| {i} | **{r['primary_title']}** ({r['start_year']}){flag} | {r['current_rank']} / {_fmt(r['current_score'])} "
            f"({r['current_components_used']} comp.) | {r['content_rank'] or '—'} / {_fmt(r['content_score'])} "
            f"({r['content_signals_used']} of 4) | {_fmt(sv['plot'])} | {_fmt(sv['genres'])} | {_fmt(sv['keywords'])} | "
            f"{_fmt(sv['themes'])} | {missing} |"
        )
    return out


def render_markdown(results: list[dict]) -> str:
    first = results[0]
    b0 = first["candidate_pool_breakdown"]
    lines = [
        "# Ranking review: live score vs. a content-focused comparison",
        "",
        f"Read-only. Generated 2026-11-22 from feature build `{first['build_id']}`, **{first['media']} view, {first['status']} pool**. "
        "Nothing here changes scoring, the feature build or any stored data.",
        "",
        "## How to read this",
        "",
        "- **Live** = what the pilot shows today: an equal-weight average over the (up to 11) scored components available for the pair, "
        "including metadata (language, country, decade, runtime/format, ratings/popularity).",
        "- **Content** = an equal-weight average over four content signals, only those available for the pair: plot/overview text "
        "(TMDB overview), genres (IMDb and TMDB/Wikidata, averaged), TMDB keywords, Wikidata themes.",
        "- Both rank the **same eligible candidates** (" + f"{b0['eligible']} of {b0['in_catalog_for_view_and_status']} {first['status']} films"
        + (f"; excluded: {', '.join(e['primary_title'] + ' (' + e['release_status'] + ')' for e in b0['excluded'])}" if b0["excluded"] else "") + ").",
        "- A missing signal is **left out** of the average, never counted as zero. So a title with one signal can score high on content from "
        "that one number. ⚠ marks results that rest on partial signals; the third table re-ranks on level ground (only candidates that "
        "have every signal the anchor has).",
        "",
    ]
    for r in results:
        a = r["anchor"]
        lines += [f"## {a['primary_title']} ({a['start_year']})", ""]
        cov = r["signal_coverage"]
        lines += ["**Signal coverage** (how many of the {n} eligible candidates have each signal):".format(n=r["scored_candidates"]), "",
                  "| Signal | Anchor has it | Candidates where it is usable for the pair |", "|---|---|---|"]
        for k, v in cov.items():
            lines.append(f"| {v['label']} | {'yes' if v['anchor_has'] else '**no**'} | {v['candidates_with_signal']} |")
        lines += ["", f"Candidates with every signal the anchor has: **{r['candidates_with_full_signal_coverage']}** of {r['scored_candidates']}. "
                  f"Overlap of the live top {r['overlap']['top_n']} with the content top {r['overlap']['top_n']}: "
                  f"**{r['overlap']['current_vs_content']}**.", ""]
        lines += [
            "**At a glance.** The live top five sit at content ranks "
            + ", ".join(str(x["content_rank"] or "—") for x in r["current_top"]) + f" of {r['content_scored_candidates']}; the content top five sit at live ranks "
            + ", ".join(str(x["current_rank"]) for x in r["content_top"]) + f" of {r['scored_candidates']}.", ""]
        lines += ["### Live top five", ""] + _table(r["current_top"]) + [""]
        lines += ["### Content top five (all eligible candidates)", ""] + _table(r["content_top"]) + [""]
        lines += ["### Content top five among candidates with full signal coverage", ""] + _table(r["content_top_full_coverage"]) + [""]
        lines += ["### What changes because a signal is missing", ""] + [f"- {n}" for n in r["notes"]] + [""]
    return "\n".join(lines)


if __name__ == "__main__":
    import os
    import sys

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    conn.set_session(readonly=True)
    cur = conn.cursor()
    print(render_markdown([compare_rankings(cur, t) for t in sys.argv[1:]]))

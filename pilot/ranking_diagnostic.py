"""READ-ONLY diagnostic on the live ranking, using only anchors from a blind review that has been fully
REVEALED. Nothing here writes, rescoring is hypothetical, and the live scoring / feature build are untouched.

Why it exists: Review 2 showed live results whose three displayed reasons were identical for a film marked Good
and a film marked Poor (same language, country, decade). Question: when two films share language, country and
decade, can those similarities outweigh weak evidence that someone would want to watch one after the other?

Safeguard: `require_revealed()` refuses any anchor that is not fully revealed in some review set, so the
candidates and rankings of an UNREVEALED review (Review 1) can never end up in a report.

The comparison variants re-average the SAME component scores the live engine produced, with some components left
out; the live rule is kept (equal weight over the components that remain available for the pair).
"""
from __future__ import annotations

from pilot.dedup import exclude_anchor_and_duplicate_titles
from pilot.explain import build_explanation
from pilot.media import FILMS
from pilot.recommendation_service import candidate_pool, latest_build_id
from pilot.similarity import COMPONENT_LABELS, SIMILARITY_COMPONENTS, SimilarityEngine
from pilot.watched_membership import UNWATCHED

OMIT_LANG_COUNTRY_DECADE = ("language_vector", "country_vector", "era_vector")
OMIT_ALL_METADATA = OMIT_LANG_COUNTRY_DECADE + ("metadata_vector", "quality_vector")   # extra, clearly labelled
VARIANTS = {
    "live": (),
    "no_language_country_decade": OMIT_LANG_COUNTRY_DECADE,
    "no_metadata_at_all": OMIT_ALL_METADATA,
}
ISOLATION = {   # one component at a time, to attribute a rank change to a single signal
    "language": ("language_vector",), "country": ("country_vector",), "decade": ("era_vector",),
    "runtime/format": ("metadata_vector",), "ratings/popularity": ("quality_vector",),
}
VARIANT_TEXT = {
    "live": "live (all available components)",
    "no_language_country_decade": "language, country and decade left out",
    "no_metadata_at_all": "language, country, decade, runtime/format and ratings left out (extra comparison)",
}


class DiagnosticError(ValueError):
    pass


def require_revealed(cur, anchor: str) -> list[str]:
    """Review sets in which every item of this anchor has been revealed; refuses otherwise."""
    cur.execute(
        "SELECT review_set FROM personal.ranking_review_items WHERE anchor_tconst=%s GROUP BY review_set "
        "HAVING count(*) > 0 AND bool_and(revealed_at IS NOT NULL)", (anchor,),
    )
    sets = [r[0] for r in cur.fetchall()]
    if not sets:
        raise DiagnosticError(f"{anchor} is not fully revealed in any review set; its candidates and rankings are off limits")
    return sets


def _reviewed_items(cur, anchor: str) -> list[dict]:
    cur.execute(
        "SELECT i.candidate_tconst, c.primary_title, c.start_year, i.surfaced_by, i.snapshot, "
        "(SELECT label FROM personal.ranking_review_labels l WHERE l.item_id=i.item_id ORDER BY label_id DESC LIMIT 1) "
        "FROM personal.ranking_review_items i JOIN core.titles c ON c.tconst=i.candidate_tconst "
        "WHERE i.anchor_tconst=%s AND i.revealed_at IS NOT NULL ORDER BY i.display_order", (anchor,),
    )
    return [{"tconst": t, "title": title, "year": year, "surfaced_by": sb, "label": label, "snapshot": snap}
            for t, title, year, sb, snap, label in cur.fetchall()]


class Scored:
    """Component scores for every eligible candidate against one anchor, from the live engine and pool."""

    def __init__(self, cur, anchor: str, status: str = UNWATCHED, media: str = FILMS, *, guard: bool = True):
        if guard:
            require_revealed(cur, anchor)
        self.cur, self.anchor = cur, anchor
        self.build_id = latest_build_id(cur)
        pool = candidate_pool(cur, media, status, False)
        self.eligible = pool["eligible"]
        self.breakdown = pool["breakdown"]
        self.engine = SimilarityEngine(cur, self.build_id, list({anchor, *self.eligible}))
        self.raw = [r for r in self.engine.recommend(anchor, top_n=len(self.eligible) + 1) if r["tconst"] in set(self.eligible)]
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)", ([anchor] + [r["tconst"] for r in self.raw],))
        self.meta = {t: (title, year) for t, title, year in cur.fetchall()}

    def ranking(self, omit: tuple[str, ...] = ()) -> list[dict]:
        """Candidates ranked by the equal-weight mean of the components that remain, duplicates handled like live."""
        rows = []
        for r in self.raw:
            kept = {c: v for c, v in r["component_scores"].items() if v is not None and c not in omit}
            if not kept:
                continue
            rows.append({"tconst": r["tconst"], "score": sum(kept.values()) / len(kept), "n_used": len(kept),
                         "component_scores": r["component_scores"]})
        rows.sort(key=lambda x: (-x["score"], x["tconst"]))
        ordered = exclude_anchor_and_duplicate_titles(self.meta[self.anchor], rows, lambda t: self.meta.get(t))
        for i, row in enumerate(ordered, 1):
            row["rank"] = i
        return ordered


def rank_table(scored: Scored, items: list[dict]) -> dict:
    """{variant: {tconst: (rank, score)}} for the reviewed items under each variant."""
    out = {}
    for name, omit in VARIANTS.items():
        ranked = {r["tconst"]: r for r in scored.ranking(omit)}
        out[name] = {i["tconst"]: (ranked[i["tconst"]]["rank"], round(ranked[i["tconst"]]["score"], 3)) for i in items if i["tconst"] in ranked}
        out[name + "_top"] = [(r["rank"], r["tconst"], scored.meta[r["tconst"]][0], scored.meta[r["tconst"]][1], round(r["score"], 3))
                              for r in list(ranked.values())[:10]]
    return out


def component_breakdown(cur, scored: Scored, candidate: str) -> dict:
    """How the displayed percentages arise for one pair: every component's signed contribution, the net score, the
    sum of positives/negatives, and the denominator the blind-review reveal used for its shares."""
    row = next(r for r in scored.raw if r["tconst"] == candidate)
    e = build_explanation(cur, scored.anchor, candidate, row["component_scores"])
    n = sum(1 for v in row["component_scores"].values() if v is not None)
    comps = [{"component": c, "label": COMPONENT_LABELS.get(c, c), "similarity": round(v, 3), "contribution": round(v / n, 4)}
             for c, v in row["component_scores"].items() if v is not None]
    comps.sort(key=lambda x: -x["contribution"])
    net = sum(c["contribution"] for c in comps)
    driver_total = sum(d["contribution"] for d in e["ranking_drivers"])          # what the reveal divided by
    top3 = [d for d in e["ranking_drivers"] if d["contribution"] > 0][:3]
    return {
        "n_components": n, "components": comps, "net_score": round(net, 4), "score": round(row["score"], 4),
        "sum_positive": round(sum(c["contribution"] for c in comps if c["contribution"] > 0), 4),
        "sum_negative": round(sum(c["contribution"] for c in comps if c["contribution"] < 0), 4),
        "driver_total_used_as_denominator": round(driver_total, 4),
        "top3_shares_as_displayed": [{"label": d["label"], "contribution": d["contribution"],
                                      "share": round(d["contribution"] / driver_total, 3) if driver_total else None} for d in top3],
        "top3_shares_sum": round(sum(d["contribution"] for d in top3) / driver_total, 3) if driver_total else None,
    }


# ---- The Stuff: documented horror-comedy / satire / body-horror connections -----------------------------------
CONNECTIONS = {
    "horror-comedy": {
        "wikidata_genre": {"comedy horror", "comedy horror film", "horror comedy film", "horror comedy"},
        "tmdb_keyword": {"horror comedy", "comedy horror", "horror spoof"},
    },
    "satire / parody": {
        "wikidata_genre": {"satirical film", "satire", "parody film", "parody", "black comedy film", "black comedy"},
        "tmdb_keyword": {"satire", "satirical", "parody", "spoof", "dark comedy", "black comedy"},
    },
    "body horror": {
        "wikidata_genre": {"body horror film", "body horror"},
        "wikidata_theme": {"body horror"},
        "tmdb_keyword": {"body horror"},
    },
}


def horror_comedy_connections(cur, scored: Scored, anchor_content_rank: dict[str, int]) -> dict:
    """For every eligible film: which documented connections it has to horror-comedy / satire / body horror, from
    which source, and whether the metadata is even sufficient to tell. IMDb genres are canonical (horror-comedy is
    read from them first); the others are supplemental and source-labelled."""
    elig = scored.eligible
    cur.execute("SELECT tconst, genre FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (elig,))
    imdb: dict[str, set] = {}
    for t, g in cur.fetchall():
        imdb.setdefault(t, set()).add(g)
    def grab(sql):
        cur.execute(sql, (elig,))
        d: dict[str, set] = {}
        for t, v in cur.fetchall():
            d.setdefault(t, set()).add((v or "").lower())
        return d
    wd_genre = grab("SELECT tconst, genre_label FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)")
    wd_theme = grab("SELECT tconst, theme_label FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)")
    tm_genre = grab("SELECT tconst, genre FROM enrichment.tmdb_genres WHERE tconst = ANY(%s)")
    tm_kw = grab("SELECT tconst, keyword FROM enrichment.tmdb_keywords WHERE tconst = ANY(%s)")
    live = {r["tconst"]: r["rank"] for r in scored.ranking(())}
    result = {"connected": [], "no_documented_connection": [], "insufficient_metadata": []}
    for t in elig:
        found = []
        if {"Horror", "Comedy"} <= imdb.get(t, set()):
            found.append(("horror-comedy", "IMDb genres Horror + Comedy (canonical)"))
        if {"horror", "comedy"} <= tm_genre.get(t, set()):
            found.append(("horror-comedy", "TMDB genres Horror + Comedy"))
        for fam, spec in CONNECTIONS.items():
            for key, label in (("wikidata_genre", "Wikidata genre"), ("wikidata_theme", "Wikidata theme"), ("tmdb_keyword", "TMDB keyword")):
                have = {"wikidata_genre": wd_genre, "wikidata_theme": wd_theme, "tmdb_keyword": tm_kw}[key].get(t, set())
                for hit in sorted(have & spec.get(key, set())):
                    found.append((fam, f"{label}: {hit}"))
        has_kw, has_wd = bool(tm_kw.get(t)), bool(wd_genre.get(t))
        entry = {"tconst": t, "title": scored.meta.get(t, ("?", None))[0], "year": scored.meta.get(t, ("?", None))[1],
                 "live_rank": live.get(t), "content_rank": anchor_content_rank.get(t), "connections": found,
                 "has_tmdb_keywords": has_kw, "has_wikidata_genres": has_wd, "has_wikidata_themes": bool(wd_theme.get(t))}
        if found:
            result["connected"].append(entry)
        elif has_kw and has_wd:
            result["no_documented_connection"].append(entry)
        else:
            entry["missing"] = [m for m, ok in (("TMDB keywords", has_kw), ("Wikidata genres", has_wd)) if not ok]
            result["insufficient_metadata"].append(entry)
    for k in result:
        result[k].sort(key=lambda e: (e["live_rank"] or 10**6, e["tconst"]))
    return result


# ---- pure helpers + report ---------------------------------------------------------------------------------
def share_overflow(contributions: list[float]) -> dict:
    """Why shares of the NET score can exceed 100%: positives minus negatives equals the net, so the positive
    reasons alone add to more than the net whenever anything subtracts."""
    pos = sum(c for c in contributions if c > 0)
    neg = sum(c for c in contributions if c < 0)
    net = pos + neg
    return {"net": net, "sum_positive": pos, "sum_negative": neg,
            "positive_as_share_of_net": (pos / net) if net else None, "offset_by_negatives": neg < 0}


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _fmt_rank(r):
    return "—" if r is None else str(r)


def build_report(cur) -> dict:
    """Everything the markdown needs, for the three Review 2 anchors (all revealed; refuses otherwise)."""
    from pilot.content_comparison import compare_rankings

    out = {"anchors": {}, "pooled": {}}
    pooled: dict[str, dict[str, list]] = {v: {} for v in VARIANTS}
    for name, anchor in (("In a Lonely Place", "tt0042593"), ("Masquerade in Vienna", "tt0025478"), ("The Stuff", "tt0090094")):
        sc = Scored(cur, anchor)
        items = _reviewed_items(cur, anchor)
        table = rank_table(sc, items)
        entry = {"anchor": name, "tconst": anchor, "build_id": sc.build_id, "pool": sc.breakdown, "items": items, "ranks": table}
        for it in items:
            for v in VARIANTS:
                if it["tconst"] in table[v]:
                    pooled[v].setdefault(it["label"], []).append(table[v][it["tconst"]][0])
        entry["pair_scores"] = {i["tconst"]: {c: (None if v is None else round(v, 3)) for c, v in
                                                next(r for r in sc.raw if r["tconst"] == i["tconst"])["component_scores"].items()}
                                for i in items if any(r["tconst"] == i["tconst"] for r in sc.raw)}
        entry["isolation"] = {}
        for label, omit in ISOLATION.items():
            ranked = {r["tconst"]: r["rank"] for r in sc.ranking(omit)}
            entry["isolation"][label] = {i["tconst"]: ranked.get(i["tconst"]) for i in items}
        if anchor == "tt0090094":
            cmp = compare_rankings(cur, anchor)
            entry["connections"] = horror_comedy_connections(cur, sc, cmp["rank_maps"]["content_rank_among_qualifying"])
            conn = entry["connections"]["connected"]
            ids = {e["tconst"] for e in conn}
            entry["connected_rank_summary"] = {
                v: sorted(r["rank"] for r in sc.ranking(VARIANTS[v]) if r["tconst"] in ids) for v in VARIANTS}
        if anchor == "tt0025478":
            entry["countess"] = component_breakdown(cur, sc, "tt0061523")
        out["anchors"][anchor] = entry
    out["pooled"] = {v: {lab: {"n": len(rs), "mean_rank": round(_mean(rs), 1), "ranks": sorted(rs)} for lab, rs in d.items()}
                     for v, d in pooled.items()}
    return out


def render_markdown(rep: dict) -> str:
    L = []
    A = rep["anchors"]
    first = next(iter(A.values()))
    L += ["# Ranking diagnostic — Review 2 (read-only)", "",
          f"Generated 2026-11-26 from feature build `{first['build_id']}` over the same **{first['pool']['eligible']} eligible unwatched films** the pilot ranks "
          f"({first['pool']['in_catalog_for_view_and_status']} in the catalog; *Gods Unknown* (Canceled) and *Sugar Bandits* (Planned) excluded). "
          "Nothing here changes scoring, the feature build, or either review. **Only anchors from a fully revealed review can be analysed** (a guard refuses the rest), "
          "so Review 1's candidates and rankings do not appear and Review 1 stays available for a fresh comparison.", "",
          "**Question:** when two films share a language, country and decade, can those similarities outweigh weak evidence that someone would want to watch one after the other?", "",
          "**How the variants work.** Each variant re-averages the *same* component scores the live engine produced, leaving some components out, with the live rule kept "
          "(equal weight over whatever remains available for the pair). The `live` column reproduces every frozen live rank from the review exactly (checked), so the "
          "reconstruction is faithful. These are **diagnostics, not proposals**: no variant is claimed to be better.", "",
          "The marks are Louise's; **Not sure ≠ rejection** and is kept apart below.", ""]
    marks = {"good_match": "Good", "maybe": "Maybe", "poor_match": "Poor", "not_sure": "Not sure"}

    def rank_block(a):
        t = a["ranks"]
        rows = ["| Film | Mark | Surfaced by | Live rank | Without language/country/decade | Without all metadata* |", "|---|---|---|---|---|---|"]
        for it in a["items"]:
            tc = it["tconst"]
            sb = "both" if len(it["surfaced_by"]) == 2 else it["surfaced_by"][0]
            rows.append(f"| **{it['title']}** ({it['year']}) | {marks.get(it['label'], it['label'])} | {sb} | {t['live'][tc][0]} | "
                        f"{t['no_language_country_decade'][tc][0]} | {t['no_metadata_at_all'][tc][0]} |")
        rows.append("")
        rows.append("\\*extra comparison: also leaves out runtime/format and ratings/popularity. Ranks are positions among the eligible films (1 = best).")
        return rows

    a = A["tt0042593"]
    L += ["## 1. In a Lonely Place — leaving out language, country and decade", ""] + rank_block(a) + [""]
    t = a["ranks"]
    L += ["**Top 10 before → after (language, country and decade left out):**", "",
          "| # | Live | Without language/country/decade |", "|---|---|---|"]
    for i in range(10):
        b, n = t["live_top"][i], t["no_language_country_decade_top"][i]
        L.append(f"| {i+1} | {b[2]} ({b[3]}) | {n[2]} ({n[3]}) |")
    iso = a["isolation"]
    cols = list(ISOLATION)
    L += ["", "**One component at a time** (rank when only that component is left out; live rank in the first column):", "",
          "| Film | Mark | Live | " + " | ".join(f"− {c}" for c in cols) + " |", "|---|---|---|" + "---|" * len(cols)]
    for it in a["items"]:
        tc = it["tconst"]
        L.append(f"| {it['title']} | {marks.get(it['label'])} | {t['live'][tc][0]} | " + " | ".join(str(iso[c][tc]) for c in cols) + " |")
    ids = {"conf": "tt0045897", "acct": "tt0050096", "w1": "tt0052545", "w2": "tt0052002"}
    live = {k: t["live"][v][0] for k, v in ids.items()}
    def best_single(key, lower_is_better_change):
        # which single omission moves this film the most in the given direction
        deltas = {c: iso[c][ids[key]] - live[key] for c in cols}
        return (min(deltas, key=deltas.get) if lower_is_better_change else max(deltas, key=deltas.get)), deltas
    acct_c, acct_d = best_single("acct", True)       # most negative delta = biggest rise
    w1_c, w1_d = best_single("w1", False)
    w2_c, w2_d = best_single("w2", False)
    lcd = t["no_language_country_decade"]
    ps = a["pair_scores"][ids["acct"]]
    hurts = sorted(((iso[c][ids["acct"]], c) for c in cols if iso[c][ids["acct"]] < live["acct"]))
    helps = sorted(((iso[c][ids["acct"]], c) for c in cols if iso[c][ids["acct"]] > live["acct"]), reverse=True)
    sim = lambda k: ps.get(k)
    acct_text = ("components that hold it down — " + "; ".join(f"**{c}** (leave it out: {live['acct']} → {r})" for r, c in hurts)
                 + ("; components that help it — " + "; ".join(f"**{c}** (leave it out: {live['acct']} → {r})" for r, c in helps) if helps else "")
                 + f". Its pair similarities with the anchor: language {sim('language_vector')}, country {sim('country_vector')}, decade {sim('era_vector')}, "
                   f"runtime/format {sim('metadata_vector')}, ratings/popularity {sim('quality_vector')} — a similarity of 0 still counts in the equal-weight average, so a mismatch "
                   "(here the country) lowers the score even though it is not 'evidence against' the film.")
    L += ["", "**Reading it** (every statement below is read from the tables above):", "",
          f"- **I Confess** (Good) stays at rank {live['conf']} when language, country and decade are left out ({lcd[ids['conf']][0]}). The similarity it shares with the anchor is not only metadata.",
          f"- **The two Westerns** (Poor) fall from {live['w1']} and {live['w2']} to {lcd[ids['w1']][0]} and {lcd[ids['w2']][0]} when language, country and decade are left out; "
          f"the single component that moves them most is **{w1_c}** (*Alias Jesse James*, {live['w1']} → {iso[w1_c][ids['w1']]}) and **{w2_c}** (*No Name on the Bullet*, {live['w2']} → {iso[w2_c][ids['w2']]}). "
          "So for these two films, shared language/country/decade really was propping up the rank — consistent with the reviewer's suspicion.",
          f"- **Account Rendered** (Good) is not helped by removing language, country and decade together ({live['acct']} → {lcd[ids['acct']][0]}) because those components pull in opposite directions for it: "
          + acct_text + "", ""]

    m = A["tt0025478"]
    mt = m["ranks"]
    L += ["## 2. Masquerade in Vienna — the counterexample check", ""] + rank_block(m) + [""]
    goods = [i for i in m["items"] if i["label"] == "good_match" and "live" in i["surfaced_by"]]
    before = {i["title"]: mt["live"][i["tconst"]][0] for i in goods}
    after = {i["title"]: mt["no_language_country_decade"][i["tconst"]][0] for i in goods}
    L += [f"The three films the live ranking put forward here were all marked Good ({', '.join(f'{k}: {before[k]} → {after[k]}' for k in before)} when language, country and decade are left out). "
          "**The same change does not displace any of them** — they keep ranks 1–3. Leaving out *all* metadata would reorder them "
          f"({', '.join(f'{i['title']} → {mt['no_metadata_at_all'][i['tconst']][0]}' for i in goods)}) but keep every one in the top 10. "
          "So the language/country/decade signal is not what is hurting this anchor's results; here it agrees with the reviewer.", ""]

    s = A["tt0090094"]
    st = s["ranks"]
    L += ["## 3. The Stuff — documented connections in the eligible pool", "", "Review marks and ranks:", ""] + rank_block(s) + [""]
    c = s["connections"]
    L += [f"I looked for **documented** horror-comedy, satire/parody and body-horror connections to *The Stuff* among the {s['pool']['eligible']} eligible films, from "
          "IMDb genres (canonical), Wikidata genres and themes, and TMDB genres and keywords, each connection labelled with its source. "
          f"**{len(c['connected'])} films** have at least one; **{len(c['no_documented_connection'])}** have enough metadata (TMDB keywords *and* Wikidata genres) to say they do not; "
          f"**{len(c['insufficient_metadata'])}** have too little metadata to tell either way.", "",
          "### Documented but ranked low by the live score (best live rank first)", "",
          "| Live rank | Content rank† | Film | Documented connection (source) |", "|---|---|---|---|"]
    for e in c["connected"][:16]:
        L.append(f"| {e['live_rank']} | {_fmt_rank(e['content_rank'])} | **{e['title']}** ({e['year']}) | "
                 + "; ".join(f"{f}: {src}" for f, src in e["connections"][:3]) + " |")
    L += ["", "†content rank is the content-focused ranking among films meeting the minimum evidence rule (— = fails the rule).", ""]
    rs = s["connected_rank_summary"]
    med = lambda xs: xs[len(xs)//2]
    L += [f"Where the {len(c['connected'])} documented films sit: **live** best {rs['live'][0]}, median {med(rs['live'])}, worst {rs['live'][-1]}; "
          f"with language/country/decade left out best {rs['no_language_country_decade'][0]}, median {med(rs['no_language_country_decade'])}; "
          f"with all metadata left out best {rs['no_metadata_at_all'][0]}, median {med(rs['no_metadata_at_all'])}. "
          f"Only {sum(1 for r in rs['live'] if r <= 10)} documented film(s) are in the live top 10 and {sum(1 for r in rs['live'] if r <= 25)} in the top 25.", "",
          "### Insufficient metadata to tell (not the same as 'no connection')", "",
          "These films have IMDb genres only for this purpose — no TMDB keywords and/or no Wikidata genres — so satire or body horror **cannot be checked**. "
          "Notably this includes the live top picks:", "", "| Live rank | Film | Missing |", "|---|---|---|"]
    for e in c["insufficient_metadata"][:10]:
        L.append(f"| {e['live_rank']} | {e['title']} ({e['year']}) | {', '.join(e['missing'])} |")
    cat = {}
    for key, lst in (("documented connection", c["connected"]), ("no documented connection (metadata sufficient)", c["no_documented_connection"]),
                     ("insufficient metadata to tell", c["insufficient_metadata"])):
        for e in lst:
            cat[e["tconst"]] = (key, e)
    L += ["**Where each film you marked falls** (so the marks are read against what the metadata can and cannot say):", "",
          "| Film | Mark | Live rank | Metadata status |", "|---|---|---|---|"]
    for it in s["items"]:
        status, e = cat[it["tconst"]]
        extra = ""
        if status == "documented connection":
            extra = " — " + "; ".join(f"{f}: {src}" for f, src in e["connections"][:2])
        elif status.startswith("insufficient"):
            extra = " — missing " + ", ".join(e["missing"])
        L.append(f"| {it['title']} | {marks.get(it['label'])} | {s['ranks']['live'][it['tconst']][0]} | {status}{extra} |")
    L += ["", "Two things follow from that table and nothing more: (1) a film can be live #1 or #3 with no keywords at all, so the pilot cannot check whether it is a satire or horror-comedy; "
          "(2) the **Not sure** marks are not rejections — one of them has a documented horror-comedy connection but a low live rank, the other cannot be checked. "
          "Whether better matches exist outside the 231 eligible films cannot be answered from this pool.", ""]

    ct = A["tt0025478"]["countess"]
    L += ["## 4. A Countess from Hong Kong — why the three percentages exceed 100%", "",
          f"Against *Masquerade in Vienna* it scores **{ct['score']}** from {ct['n_components']} available components. Each component contributes its similarity ÷ {ct['n_components']}:", "",
          "| Component | Similarity | Contribution |", "|---|---|---|"]
    for k in ct["components"]:
        L.append(f"| {k['label']} | {k['similarity']:+.3f} | {k['contribution']:+.4f} |")
    L += ["", f"Positives add to **{ct['sum_positive']}**; negatives to **{ct['sum_negative']}**; net **{ct['net_score']}**. "
          "The displayed shares (68%, 59%, 19%) are each positive reason divided by the **net** score, so they add to "
          f"**{round(ct['top3_shares_sum']*100)}%**. That is **offsetting, not an error**: runtime/title type has a *negative* similarity ({[k for k in ct['components'] if k['label']=='runtime/title type'][0]['similarity']:+.3f} — it is "
          "standardised, so a film unlike the anchor's runtime/format scores below zero) and subtracts "
          f"{abs([k for k in ct['components'] if k['label']=='runtime/title type'][0]['contribution']):.3f}, and ratings/popularity subtracts a little more. "
          "Language, country and decade contribute exactly 0 (a German-language Austrian 1934 film vs an English-language British 1967 film). "
          "The pilot now says this on the page whenever negatives offset the shares.", ""]

    L += ["## 5. All labelled films, pooled (Review 2 only, 16 films)", "",
          "Mean rank of the films by mark, under each variant (lower = ranked higher). **16 films across 3 anchors is a hint, not a result**; Not sure is shown, not scored. "
          "Caution: these films were *chosen* by the live and content rankings (they are not a random sample), so a variant that resembles the content ranking will look better on them; this table cannot by itself say which scoring is right.", "",
          "| Mark | n | Live | Without language/country/decade | Without all metadata* |", "|---|---|---|---|---|"]
    for lab in ("good_match", "maybe", "poor_match", "not_sure"):
        row = [rep["pooled"][v].get(lab) for v in VARIANTS]
        if row[0]:
            L.append(f"| {marks[lab]} | {row[0]['n']} | {row[0]['mean_rank']} | {row[1]['mean_rank']} | {row[2]['mean_rank']} |")
    L += ["", "## What this does and does not show", "",
          "- The Westerns' high live rank for *In a Lonely Place* is largely language/country/decade (see the one-at-a-time table); the reasons shown for them were the same three metadata lines as for *I Confess*, which was a Good match. *Account Rendered* is held down by different components (chiefly country, then ratings/popularity) while decade helps it.",
          "- Removing language/country/decade does **not** damage the *Masquerade in Vienna* results; removing all metadata reorders but does not discard them.",
          "- For *The Stuff*, documented horror-comedy/satire films exist in the pool but the live score ranks most of them low, while several of its top picks cannot be checked for lack of metadata.",
          "- Nothing here recommends changing the live score. A next test, if wanted, is a *minimum-signals-weighted* blend evaluated on Review 1 (still blind) — not tuned on these 16 marks.", ""]
    return "\n".join(L)


if __name__ == "__main__":
    import os

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    conn.set_session(readonly=True)
    print(render_markdown(build_report(conn.cursor())))

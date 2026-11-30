"""A short BLIND ranking review: for each anchor, a shuffled mix of titles surfaced by the live
ranking and by the content-focused ranking (with its minimum-evidence rule), shown WITHOUT saying
which ranking surfaced which. The reviewer marks each Good match / Maybe / Poor match / Not sure;
only after every title of an anchor is marked can its reasons and surfacing ranking be revealed,
and the labels are then locked.

The set is frozen in personal.ranking_review_items (migration 050) when first started, so the ranks,
scores and reasons the reviewer later sees are exactly what existed when the set was built. Nothing
here changes scoring or any feature build; the outcomes are for deciding whether a scoring change
is worth proposing -- they never apply one.
"""
from __future__ import annotations

import json
import random

from pilot.content_comparison import compare_rankings
from pilot.explain import build_explanation
from pilot.media import type_label

REVIEW_SET_ID = "blind-2026-11"
DEFAULT_ANCHORS = ("tt0028683", "tt0056277", "tt10288566")   # Camille, Night Creatures, Another Round
# A second, separate set (its own review_set id, items and labels; the first is never touched):
# In a Lonely Place (1950), Masquerade in Vienna (original title "Maskerade", 1934), The Stuff (1985)
REVIEW_SET_2 = "blind-2026-11-b"
ANCHORS_2 = ("tt0042593", "tt0025478", "tt0090094")
SET_ANCHORS = {REVIEW_SET_ID: DEFAULT_ANCHORS, REVIEW_SET_2: ANCHORS_2}
LABELS = ("good_match", "maybe", "poor_match", "not_sure")
LABEL_TEXT = {"good_match": "Good match", "maybe": "Maybe", "poor_match": "Poor match", "not_sure": "Not sure"}
PER_LIST = 3


class BlindReviewError(ValueError):
    pass


def _drivers(cur, anchor: str, candidate: str, component_scores: dict) -> list[dict]:
    e = build_explanation(cur, anchor, candidate, component_scores)
    drivers = [d for d in e["ranking_drivers"] if d["contribution"] > 0][:3]
    total = sum(d["contribution"] for d in e["ranking_drivers"]) or 1.0
    return [{"label": d["label"], "share": round(d["contribution"] / total, 3)} for d in drivers]


def verify_anchors(cur, anchors: tuple[str, ...]) -> list[dict]:
    """The exact IMDb entry, watched status and feature coverage of each anchor, read from the data. Raises
    if an anchor is not a known film, so a set is never built on the wrong title."""
    from pilot.media import FILM_TYPES
    from pilot.recommendation_service import latest_build_id
    from pilot.similarity import SIMILARITY_COMPONENTS
    from pilot.watched_membership import get_watched_tconsts

    build_id = latest_build_id(cur)
    watched = get_watched_tconsts(cur)
    out = []
    for tconst in anchors:
        cur.execute("SELECT primary_title, original_title, start_year, title_type, runtime_minutes FROM core.titles WHERE tconst=%s", (tconst,))
        row = cur.fetchone()
        if row is None:
            raise LookupError(f"{tconst} is not in the catalog")
        title, original, year, ttype, runtime = row
        if ttype not in FILM_TYPES:
            raise BlindReviewError(f"{tconst} ({title}) is a {ttype}, not a film -- the review ranks the Films view")
        card = _title_card(cur, tconst)
        cur.execute("SELECT component, available FROM features.coverage_masks WHERE build_id=%s AND tconst=%s", (build_id, tconst))
        masks = dict(cur.fetchall())
        scored = {c: masks.get(c, False) for c in SIMILARITY_COMPONENTS}
        out.append({
            "tconst": tconst, "primary_title": title, "original_title": original, "start_year": year, "title_type": ttype,
            "runtime_minutes": runtime, "directors": card["directors"], "imdb_genres": card["imdb_genres"],
            "watched": tconst in watched, "feature_build": build_id,
            "stored_components_available": sum(1 for v in masks.values() if v), "stored_components_total": len(masks),
            "scored_components_available": sum(1 for v in scored.values() if v), "scored_components_total": len(scored),
            "missing_scored_components": sorted(c for c, v in scored.items() if not v),
        })
    return out


def ensure_set(cur, review_set: str = REVIEW_SET_ID, anchors: tuple[str, ...] | None = None) -> bool:
    """Builds and freezes the set once (idempotent). Returns True if it created it. A set that already
    exists is never changed, so the earlier review and any saved marks are untouched."""
    cur.execute("SELECT count(*) FROM personal.ranking_review_items WHERE review_set=%s", (review_set,))
    if cur.fetchone()[0]:
        return False
    from pilot.decade_round import ROUND_SET
    if review_set == ROUND_SET:
        return False             # the decade round is frozen only by an explicit build (decade_round.build_round), never by a page click
    anchors = tuple(anchors or SET_ANCHORS.get(review_set, DEFAULT_ANCHORS))
    verify_anchors(cur, anchors)
    for anchor in anchors:
        cmp = compare_rankings(cur, anchor, top_n=5)
        live_list = cmp["current_top"]                                            # live top five, all eligible films
        content_list = cmp["minimum_evidence_rule"]["content_top_among_qualifying"]
        chosen: dict[str, dict] = {}
        for lst in (live_list[:PER_LIST], content_list[:PER_LIST]):
            for x in lst:
                chosen.setdefault(x["tconst"], x)
        live_set = {x["tconst"] for x in live_list}
        content_set = {x["tconst"] for x in content_list}
        order = sorted(chosen)                                                    # deterministic base order ...
        random.Random(f"{review_set}:{anchor}").shuffle(order)                    # ... then a seeded shuffle: not grouped by ranking
        for position, tconst in enumerate(order, 1):
            x = chosen[tconst]
            surfaced = [name for name, members in (("live", live_set), ("content", content_set)) if tconst in members]
            snapshot = {
                "live_rank_all": x["current_rank"], "live_rank_among_qualifying": x.get("live_rank_among_qualifying"),
                "content_rank_among_qualifying": x.get("content_rank_among_qualifying"),
                "live_score": round(x["current_score"], 4), "live_components_used": x["current_components_used"],
                "content_score": None if x["content_score"] is None else round(x["content_score"], 4),
                "content_families_used": x["content_signals_used"], "signal_values": x["signal_values"],
                "signal_states": x["signal_states"], "genre_by_source": x["genre_by_source"],
                "zero_overlap_signals": x["zero_overlap_signals"], "qualifies": x["qualifies"],
                "fails_rule_because": x["fails_rule_because"],
                "live_reasons": _drivers(cur, anchor, tconst, x["component_scores"]),
            }
            cur.execute(
                "INSERT INTO personal.ranking_review_items (review_set, anchor_tconst, candidate_tconst, display_order, "
                "surfaced_by, build_id, snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (review_set, anchor, tconst, position, surfaced, cmp["build_id"], json.dumps(snapshot)),
            )
    return True


def _title_card(cur, tconst: str) -> dict:
    cur.execute("SELECT primary_title, start_year, title_type, runtime_minutes FROM core.titles WHERE tconst=%s", (tconst,))
    title, year, ttype, runtime = cur.fetchone()
    cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst=%s ORDER BY rank", (tconst,))
    genres = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT p.primary_name FROM core.title_crew_members c JOIN core.persons p ON p.nconst=c.nconst "
                "WHERE c.tconst=%s AND c.role='director' ORDER BY p.primary_name", (tconst,))
    directors = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT overview, tagline, original_language, origin_country FROM enrichment.tmdb_detail WHERE tconst=%s", (tconst,))
    row = cur.fetchone()
    overview = ((row[0] or "").strip() if row else "")
    if len(overview) > 420:
        overview = overview[:417].rsplit(" ", 1)[0] + "..."
    tagline = ((row[1] or "").strip() if row else "") or None
    language = (row[2] or None) if row else None
    country = None
    if row and row[3]:
        raw = row[3]                                   # jsonb arrives already parsed (a list); text would need parsing
        try:
            codes = raw if isinstance(raw, list) else json.loads(raw)
            country = ", ".join(str(c) for c in codes) or None
        except (TypeError, ValueError):
            country = None
    # Plain facts that help someone judge a film they have not seen. IMDb is canonical for the cast;
    # keywords, tagline, language and country are TMDB and are labelled as such on the page. Deliberately NOT
    # included: ratings/popularity (they would bias a "would I like it" mark, and feed the live score) and
    # anything about how a ranking treated the film.
    cur.execute(
        "SELECT p.primary_name FROM core.title_principals tp JOIN core.persons p ON p.nconst = tp.nconst "
        "WHERE tp.tconst=%s AND tp.category IN ('actor', 'actress') ORDER BY tp.ordering LIMIT 4", (tconst,),
    )
    cast = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT keyword FROM enrichment.tmdb_keywords WHERE tconst=%s ORDER BY keyword LIMIT 10", (tconst,))
    keywords = [r[0] for r in cur.fetchall()]
    return {"tconst": tconst, "primary_title": title, "start_year": year, "title_type": ttype,
            "title_type_label": type_label(ttype), "runtime_minutes": runtime, "imdb_genres": genres,
            "directors": directors[:3], "overview": overview or None, "cast": cast, "tagline": tagline,
            "tmdb_keywords": keywords, "original_language": language, "origin_country": country,
            "imdb_url": f"https://www.imdb.com/title/{tconst}/"}


def _latest_labels(cur, item_ids: list[int]) -> dict[int, dict]:
    cur.execute(
        "SELECT DISTINCT ON (item_id) item_id, label, note FROM personal.ranking_review_labels "
        "WHERE item_id = ANY(%s) ORDER BY item_id, label_id DESC", (item_ids,),
    )
    return {i: {"label": label, "note": note} for i, label, note in cur.fetchall()}


def blind_payload(cur, review_set: str = REVIEW_SET_ID) -> dict:
    """What the reviewer is shown. By construction it carries NO ranking information: no ranks, scores,
    reasons or which-list-surfaced-it -- those exist only in reveal_payload, after an anchor is complete."""
    cur.execute(
        "SELECT item_id, anchor_tconst, candidate_tconst, display_order, revealed_at FROM personal.ranking_review_items "
        "WHERE review_set=%s ORDER BY anchor_tconst, display_order", (review_set,),
    )
    rows = cur.fetchall()
    if not rows:
        return {"review_set": review_set, "started": False, "anchors": []}
    labels = _latest_labels(cur, [r[0] for r in rows])
    by_anchor: dict[str, list] = {}
    for item_id, anchor, cand, order, revealed_at in rows:
        by_anchor.setdefault(anchor, []).append((item_id, cand, order, revealed_at))
    anchors = []
    for anchor, items in by_anchor.items():
        revealed = all(i[3] is not None for i in items)
        rated = sum(1 for i in items if i[0] in labels)
        anchors.append({
            "anchor": _title_card(cur, anchor), "revealed": revealed, "rated": rated, "total": len(items),
            "all_rated": rated == len(items),
            "items": [{**_title_card(cur, cand), "item_id": item_id, "display_order": order,
                       "label": labels.get(item_id, {}).get("label"), "note": labels.get(item_id, {}).get("note"),
                       "locked": revealed} for item_id, cand, order, _ in items],
        })
    first_item = {}
    for item_id, anchor, *_ in rows:
        first_item.setdefault(anchor, item_id)
    anchors.sort(key=lambda a: first_item[a["anchor"]["tconst"]])                  # creation order of the set
    return {"review_set": review_set, "started": True, "anchors": anchors,
            "labels": [{"value": k, "text": LABEL_TEXT[k]} for k in LABELS]}


def save_label(cur, item_id: int, label: str, note: str | None = None) -> None:
    if label not in LABELS:
        raise BlindReviewError(f"label must be one of {LABELS}")
    cur.execute("SELECT revealed_at FROM personal.ranking_review_items WHERE item_id=%s", (item_id,))
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"No review item {item_id}")
    if row[0] is not None:
        raise BlindReviewError("This anchor's reasons were already revealed, so its labels are locked.")
    cur.execute("INSERT INTO personal.ranking_review_labels (item_id, label, note) VALUES (%s,%s,%s)", (item_id, label, note))


def reveal(cur, review_set: str, anchor: str) -> dict:
    cur.execute("SELECT item_id, candidate_tconst, surfaced_by, snapshot, revealed_at FROM personal.ranking_review_items "
                "WHERE review_set=%s AND anchor_tconst=%s ORDER BY display_order", (review_set, anchor))
    items = cur.fetchall()
    if not items:
        raise LookupError(f"No review items for {anchor} in {review_set}")
    labels = _latest_labels(cur, [i[0] for i in items])
    if any(i[0] not in labels for i in items):
        raise BlindReviewError("Mark every title for this anchor (Good match / Maybe / Poor match / Not sure) before revealing.")
    cur.execute("UPDATE personal.ranking_review_items SET revealed_at = COALESCE(revealed_at, now()) "
                "WHERE review_set=%s AND anchor_tconst=%s", (review_set, anchor))
    # How the displayed shares arise, computed fresh (read-only, same frozen build): the percentages are shares of the
    # NET score, so when a component subtracts, the positive reasons add to more than 100%. Never lets a failure here
    # block a reveal.
    breakdowns: dict[str, dict] = {}
    try:
        from pilot.ranking_diagnostic import Scored, component_breakdown
        scored = Scored(cur, anchor, guard=False)
        for _id, cand, *_rest in items:
            if any(r["tconst"] == cand for r in scored.raw):
                b = component_breakdown(cur, scored, cand)
                breakdowns[cand] = {
                    "score": b["score"], "sum_positive": b["sum_positive"], "sum_negative": b["sum_negative"],
                    "negatives": [{"label": c["label"], "contribution": c["contribution"]} for c in b["components"] if c["contribution"] < 0],
                }
    except Exception:                                                              # diagnostics only
        breakdowns = {}
    out = []
    for item_id, cand, surfaced, snapshot, _ in items:
        out.append({"live_breakdown": breakdowns.get(cand),
            "item_id": item_id, "candidate": _title_card(cur, cand), "surfaced_by": surfaced,
            "surfaced_by_text": _surfaced_text(surfaced),
            "label": labels[item_id]["label"], "label_text": LABEL_TEXT[labels[item_id]["label"]], "snapshot": snapshot,
        })
    return {"anchor": _title_card(cur, anchor), "items": out}


def _surfaced_text(surfaced: list[str]) -> str:
    if len(surfaced) == 2:
        return "both rankings"
    return {"live": "live ranking only", "content": "content-focused ranking only",
            "no_decade": "the ranking without decade only"}.get(surfaced[0], surfaced[0])


def outcomes(cur, review_set: str = REVIEW_SET_ID) -> dict:
    """Labels grouped by which ranking surfaced each title -- revealed anchors only. 'Not sure' is kept
    but excluded from the good-match rate. No scoring recommendation is made here: with few labels any
    difference is a hint, not a result, and the numbers say how many there are."""
    from pilot.decade_round import ROUND_SET, round_outcomes
    if review_set == ROUND_SET:
        return round_outcomes(cur, review_set)
    cur.execute(
        "SELECT i.item_id, i.anchor_tconst, i.surfaced_by FROM personal.ranking_review_items i "
        "WHERE i.review_set=%s AND i.revealed_at IS NOT NULL", (review_set,),
    )
    items = cur.fetchall()
    labels = _latest_labels(cur, [i[0] for i in items]) if items else {}

    def group_name(surfaced):
        return "both" if len(surfaced) == 2 else ("live_only" if surfaced == ["live"] else "content_only")

    def blank():
        return {**{k: 0 for k in LABELS}, "labelled": 0}

    groups = {g: blank() for g in ("live_only", "content_only", "both")}
    per_anchor: dict[str, dict] = {}
    for item_id, anchor, surfaced in items:
        if item_id not in labels:
            continue
        lab = labels[item_id]["label"]
        for bucket in (groups[group_name(surfaced)], per_anchor.setdefault(anchor, {g: blank() for g in groups})[group_name(surfaced)]):
            bucket[lab] += 1
            bucket["labelled"] += 1

    def rate(b):
        judged = b["good_match"] + b["maybe"] + b["poor_match"]
        return None if not judged else round(b["good_match"] / judged, 3)

    for g in groups.values():
        g["good_match_rate_excluding_not_sure"] = rate(g)
    return {"review_set": review_set, "revealed_labelled_titles": sum(g["labelled"] for g in groups.values()),
            "by_surfacing_ranking": groups, "by_anchor": per_anchor,
            "caution": "Each group holds only a handful of titles; treat differences as hints, not results."}

"""The "Related films" section: documented relationships (same source work / series / fictional world / franchise, or a
qualified link such as "uses the same characters"), each with its source, and viewing access shown SEPARATELY.

Read-only. Separate from broad similarity and from Browse by decade, which stay as they are. Available only where the
relationship table exists (staging/isolated copies); elsewhere the endpoint answers {"available": false} and the page hides the
section. A missing link means "no documented link in this catalog", never "unrelated"; keywords and genres are never used.
"""
from __future__ import annotations

import json
import os
import re

EMPTY_MESSAGE = "No documented links in this catalog."
TYPE_LABELS = {
    "same_source_work": "Same source work",
    "same_series": "Same series / follow-up",
    "shared_fictional_world": "Shared fictional world",
    "same_franchise": "Same franchise",
    "uses_same_characters": "Uses the same characters (qualified)",
    "same_production_company": "Same production company",
    "same_source_author": "Source works by the same author",
}
ACCESS_LABELS = {                                  # shown after "Viewing:" on each card
    "verified_copy": "Verified copy",
    "fragment": "Fragment",
    "no_link_found": "No link found",
    "not_checked": "Not checked",
}
# A verified LINK is not a verified COMPLETE film: the label says which one we actually know.
COMPLETENESS_LABELS = {
    "complete": "Verified complete copy",
    "cut": "Viewing link verified · cut version",
    "unknown": "Viewing link verified · completeness unknown",
}
DEFAULT_WATCHABILITY = os.path.join(os.path.dirname(__file__), "..", "pipeline", "postgres", "decade_batch2", "watchability.json")


def load_watchability(path: str | None = None) -> dict:
    path = path or os.environ.get("FILM_COMPLETION_WATCHABILITY_PATH") or DEFAULT_WATCHABILITY
    try:
        with open(path) as f:
            return json.load(f).get("films", {})
    except (OSError, ValueError):
        return {}


def access_state(record: dict | None) -> dict:
    """Four states only. A Watch link is offered for a verified copy or a verified fragment -- nothing else."""
    if not record:
        return {"state": "not_checked", "label": ACCESS_LABELS["not_checked"], "url": None, "note": None}
    access = record.get("access") or []
    by_kind = {a.get("kind"): a for a in access}
    for kind in ("verified_full_copy", "verified_copy_completeness_unverified"):
        if kind in by_kind and by_kind[kind].get("url"):
            a = by_kind[kind]
            # only an explicit 'complete' (or the full-copy kind) earns "complete"; anything else is at best a verified link
            completeness = a.get("completeness") or ("complete" if kind == "verified_full_copy" else "unknown")
            if completeness not in COMPLETENESS_LABELS:
                completeness = "unknown"
            return {"state": "verified_copy", "completeness": completeness, "label": COMPLETENESS_LABELS[completeness],
                    "url": a["url"], "where": a.get("where"), "note": a.get("completeness_note") or a.get("notes")}
    if "verified_fragment" in by_kind and by_kind["verified_fragment"].get("url"):
        a = by_kind["verified_fragment"]
        return {"state": "fragment", "completeness": "fragment", "label": ACCESS_LABELS["fragment"], "url": a["url"],
                "where": a.get("where"), "note": a.get("completeness_note") or a.get("notes")}
    notes = [a.get("where") or a.get("notes") for a in access if a.get("kind") in ("clips_only", "commercial_release_reported")]
    return {"state": "no_link_found", "label": ACCESS_LABELS["no_link_found"], "url": None,
            "note": "; ".join(n for n in notes if n) or None}


def _parse_sources(items: list[str]) -> list[dict]:
    out = []
    for s in items:
        m = re.match(r"^(.*?)\s*<(https?://[^>]+)>$", s)
        out.append({"name": m.group(1), "url": m.group(2)} if m else {"name": s, "url": None})
    return out


def table_available(cur) -> bool:
    cur.execute("SELECT to_regclass('enrichment.title_relation_facts') IS NOT NULL")
    return bool(cur.fetchone()[0])


def related_payload(cur, tconst: str, watchability: dict | None = None) -> dict:
    from pilot.recommendation_service import candidate_pool
    from pipeline.postgres.related_films import facts_from_db, related_preview

    if not table_available(cur):
        return {"available": False}
    watchability = load_watchability() if watchability is None else watchability
    pool = candidate_pool(cur, "films", "unwatched", False)["eligible"]
    cur.execute("SELECT 1 FROM core.titles WHERE tconst=%s", (tconst,))
    if cur.fetchone() is None:
        raise LookupError(f"{tconst} is not a known title.")
    preview = related_preview(cur, tconst, [t for t in pool if t != tconst], {}, {})
    by_t, _ = facts_from_db(cur)
    cards = []
    for r in preview["related"]:
        rec = watchability.get(r["tconst"])
        cards.append({
            "tconst": r["tconst"], "title": r["title"], "year": r["year"],
            "relationships": [{"type": x["type"], "type_label": TYPE_LABELS.get(x["type"], x["type"]), "detail": x["detail"],
                               "qualified": x.get("qualified", False), "raw_claim": x.get("raw_claim"),
                               "sources": _parse_sources(x["sources"])} for x in r["relationships"]],
            "context": [{"type_label": TYPE_LABELS.get(x["type"], x["type"]), "detail": x["detail"]} for x in r["context_only"]],
            "access": access_state(rec),
            "survival": [{"source": s.get("source"), "claim": s.get("claim"), "url": s.get("url")} for s in (rec or {}).get("survival", [])],
        })
    return {
        "available": True, "tconst": tconst, "scope": "unwatched films in this catalog", "related": cards,
        "empty_message": EMPTY_MESSAGE if not cards else None,
        "anchor_has_relationship_data": bool(by_t.get(tconst)),
        "note": "Documented links only, each with its source. A film missing here is not shown to be unrelated -- the catalog has no "
                "documented link. Viewing access is shown separately. Broad similarity and Browse by decade are unchanged.",
    }

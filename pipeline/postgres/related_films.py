"""READ-ONLY preview of "Related films": documented relationships between films, kept apart from broad similarity.

Relationship types are kept DISTINCT and never merged:
  same_source_work        both films are based on (Wikidata P144) the SAME work
  same_series             both films are part of (P179) the same film series, or one directly follows the other (P155/P156)
  shared_fictional_world  same fictional universe (P1434), or based on DIFFERENT works that belong to the same series / universe
                          (two hops: film -P144-> work -P179/P1434-> series/universe)
  same_franchise          same media franchise (P8345)
  same_production_company P272 -- shown as context only; never by itself a reason to call two films related
A relationship needs a source (Wikidata, or a cited film catalog for links Wikidata lacks). A missing link means UNKNOWN, never
"unrelated". Shared keywords or genres are never relationship evidence. Writes go only to an isolated decade database.
"""
from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from datetime import datetime, timezone

FILM_PROPS = {"P144": "based_on", "P179": "part_of_series", "P155": "follows", "P156": "followed_by",
              "P1434": "fictional_universe", "P8345": "media_franchise", "P272": "production_company"}
SOURCE_HOP_PROPS = {"P179": "source_part_of_series", "P1434": "source_fictional_universe", "P50": "source_author"}


def _sparql(sparql: str) -> dict:
    import requests

    from pipeline.postgres.build_candidate_manifest_a2 import WIKIDATA_ENDPOINT, WIKIDATA_UA

    for attempt in range(4):                       # the public endpoint times out under load: back off, then fail loudly
        r = requests.post(WIKIDATA_ENDPOINT, data={"query": sparql, "format": "json"}, headers={"User-Agent": WIKIDATA_UA}, timeout=120)
        if r.status_code == 200:
            return r.json()
        if r.status_code not in (429, 500, 502, 503, 504):
            r.raise_for_status()
        time.sleep(10 * (attempt + 1))
    raise RuntimeError("Wikidata query failed after retries")


def fetch_wikidata_relations(qids: list[str], provenance_dir: str, batch: int = 200) -> list[dict]:
    """Two label-free SPARQL queries per batch (direct properties; based-on work -> its series/universe/author), raw replies
    kept as provenance; labels resolved afterwards with the existing batched label lookup."""
    import pipeline.enrich as enrich

    os.makedirs(provenance_dir, exist_ok=True)
    rows: list[dict] = []
    qids = sorted(set(qids))
    for i in range(0, len(qids), batch):
        values = " ".join(f"wd:{q}" for q in qids[i:i + batch])
        direct = (f"SELECT ?film ?p ?target WHERE {{ VALUES ?film {{ {values} }} VALUES ?p {{ {' '.join('wdt:' + p for p in FILM_PROPS)} }} "
                  f"?film ?p ?target . }}")
        hop = (f"SELECT ?film ?via ?p ?target WHERE {{ VALUES ?film {{ {values} }} VALUES ?p {{ {' '.join('wdt:' + p for p in SOURCE_HOP_PROPS)} }} "
               f"?film wdt:P144 ?via . ?via ?p ?target . }}")
        for name, q in (("direct", direct), ("hop", hop)):
            data = _sparql(q)
            with open(os.path.join(provenance_dir, f"{name}_{i // batch:03d}.json"), "w") as f:
                json.dump({"fetched_at": datetime.now(timezone.utc).isoformat(), "query": q, "response": data}, f)
            for b in data["results"]["bindings"]:
                pid = b["p"]["value"].rsplit("/", 1)[-1]
                target = b["target"]["value"].rsplit("/", 1)[-1]
                if not target.startswith("Q"):
                    continue
                rows.append({"film_qid": b["film"]["value"].rsplit("/", 1)[-1], "property": pid,
                             "kind": FILM_PROPS.get(pid) if name == "direct" else SOURCE_HOP_PROPS[pid],
                             "target_qid": target, "via_qid": b["via"]["value"].rsplit("/", 1)[-1] if "via" in b else None})
            time.sleep(1.0)
    label_qids = sorted({r["target_qid"] for r in rows} | {r["via_qid"] for r in rows if r["via_qid"]})
    labels: dict[str, str] = {}
    for j in range(0, len(label_qids), 50):
        labels.update(enrich.wikidata_get_labels(label_qids[j:j + 50]))
    for r in rows:
        r["target_label"] = labels.get(r["target_qid"])
        r["via_label"] = labels.get(r["via_qid"]) if r["via_qid"] else None
    return rows


QUALIFYING = ("same_source_work", "same_series", "shared_fictional_world", "same_franchise", "uses_same_characters")
# What a "series" / "franchise" target must BE (Wikidata P31) for the link to count. Lists, bibliographies, brands, characters and
# single works are rejected: e.g. "BBC's 100 Greatest Films of the 21st Century" is used as P179 but is a list, not a series.
SERIES_CLASSES = {"Q24856", "Q13593818", "Q277759", "Q1667921", "Q130371093", "Q2656974", "Q7725310", "Q67655225", "Q2617970",
                  "Q867335", "Q1443637", "Q56884562", "Q3275581", "Q149010", "Q17710986", "Q10608125", "Q17710980", "Q14406742",
                  "Q196600", "Q21192427"}
FRANCHISE_CLASSES = {"Q196600", "Q130371093", "Q3275581"} | SERIES_CLASSES


def is_valid_series(fact: dict, allowed: set = SERIES_CLASSES) -> bool:
    return bool(set(fact.get("target_classes") or []) & allowed)
CONTEXT_ONLY = ("same_production_company", "same_source_author")


def facts_by_film(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        out[r["film_qid"]].append(r)
    return out


def relationships(a_qid: str, a: list[dict], b_qid: str, b: list[dict]) -> list[dict]:
    """Every documented relationship between two films, each with the facts and sources behind it. Distinct types are never
    merged; nothing is inferred from genres or keywords; no fact on either side means 'unknown', not 'unrelated'."""
    def by(kind, facts):
        return {f["target_qid"]: f for f in facts if f["kind"] == kind}
    out = []

    def add(kind, detail, facts):
        """A fact may carry a QUALIFIED reading (display_type/label, with its own source). The raw claim is kept alongside."""
        sources = {(f.get("source") or "Wikidata") + (f" <{f['source_url']}>" if f.get("source_url") else "") for f in facts}
        q = next((f for f in facts if f.get("display_type")), None)
        if q:
            if q.get("qualifier_source"):
                sources.add(q["qualifier_source"] + (f" <{q['qualifier_url']}>" if q.get("qualifier_url") else ""))
            # a raw claim exists only when a cited source QUALIFIES someone else's statement (e.g. a Wikidata "based on");
            # a catalog fact that is itself the claim has nothing beneath it to show
            out.append({"type": q["display_type"], "detail": q.get("display_label") or detail, "qualified": bool(q.get("qualifier_source")),
                        "raw_claim": detail if q.get("qualifier_source") else None, "labelled": True, "sources": sorted(sources)})
        else:
            out.append({"type": kind, "detail": detail, "qualified": False, "sources": sorted(sources)})

    a_src, b_src = by("based_on", a), by("based_on", b)
    for q in a_src.keys() & b_src.keys():
        add("same_source_work", f"both based on {a_src[q].get('target_label') or q}", [a_src[q], b_src[q]])
    a_ser, b_ser = by("part_of_series", a), by("part_of_series", b)
    for q in a_ser.keys() & b_ser.keys():
        if not is_valid_series(a_ser[q]):
            continue
        add("same_series", f"both part of {a_ser[q].get('target_label') or q}", [a_ser[q], b_ser[q]])
    for kind, rel in (("follows", "follows"), ("followed_by", "is followed by")):
        for f in a:
            if f["kind"] == kind and f["target_qid"] == b_qid:
                add("same_series", f"directly {rel} the other film", [f])
        for f in b:
            if f["kind"] == kind and f["target_qid"] == a_qid:
                add("same_series", f"the other film directly {rel} this one", [f])
    # shared fictional world: same universe on the film itself, or different source works sharing a series / universe
    a_uni = {**by("fictional_universe", a), **by("source_fictional_universe", a)}
    b_uni = {**by("fictional_universe", b), **by("source_fictional_universe", b)}
    for q in a_uni.keys() & b_uni.keys():
        add("shared_fictional_world", f"both set in {a_uni[q].get('target_label') or q}", [a_uni[q], b_uni[q]])
    a_sser, b_sser = by("source_part_of_series", a), by("source_part_of_series", b)
    for q in a_sser.keys() & b_sser.keys():
        if a_sser[q]["via_qid"] != b_sser[q]["via_qid"] and is_valid_series(a_sser[q]):
            add("shared_fictional_world", f"based on different works ({a_sser[q].get('via_label')}; {b_sser[q].get('via_label')}) "
                f"from the same series, {a_sser[q].get('target_label') or q}", [a_sser[q], b_sser[q]])
    a_fr, b_fr = by("media_franchise", a), by("media_franchise", b)
    for q in a_fr.keys() & b_fr.keys():
        if not is_valid_series(a_fr[q], FRANCHISE_CLASSES):
            continue
        add("same_franchise", f"same media franchise, {a_fr[q].get('target_label') or q}", [a_fr[q], b_fr[q]])
    a_pc, b_pc = by("production_company", a), by("production_company", b)
    for q in a_pc.keys() & b_pc.keys():
        add("same_production_company", f"same production company, {a_pc[q].get('target_label') or q}", [a_pc[q], b_pc[q]])
    a_au, b_au = by("source_author", a), by("source_author", b)
    for q in a_au.keys() & b_au.keys():
        add("same_source_author", f"source works by the same author, {a_au[q].get('target_label') or q}", [a_au[q], b_au[q]])
    seen, uniq = set(), []
    for r in out:
        key = (r["type"], r["detail"].replace("the other film directly", "x").replace("directly", "x"))
        if r["type"] == "same_series" and "follow" in r["detail"] and not r.get("labelled"):
            key = ("same_series", "direct sequel link")
            r = {**r, "detail": "one film directly follows the other (sequel/prequel)"}
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq


# ---- persistence (isolated copy only) and the preview --------------------------------------------------------------
def load_facts(iso_conn, rows: list[dict], qid_by_tconst: dict[str, str], classes: dict[str, list], catalog) -> dict:
    """`catalog` is the relations_catalog.json dict (facts, qualifications, title_collisions) or, for older callers, its facts list."""
    if isinstance(catalog, dict):
        cat_facts, quals, collisions = catalog.get("facts", []), catalog.get("qualifications", []), catalog.get("title_collisions", [])
    else:
        cat_facts, quals, collisions = catalog, [], []
    from pipeline.postgres.decade_batch import isolated_db_guard

    cur = iso_conn.cursor()
    cur.execute("SELECT current_database()")
    isolated_db_guard("x/" + cur.fetchone()[0])
    cur.execute("SELECT tconst FROM core.titles")
    present = {r[0] for r in cur.fetchall()}               # facts only for films that exist in THIS copy
    tconst_by_qid: dict[str, list[str]] = defaultdict(list)
    for t, q in qid_by_tconst.items():
        if t in present:
            tconst_by_qid[q].append(t)
    cat_facts = [f for f in cat_facts if f["tconst"] in present]
    collisions = [f for f in collisions if f["tconst"] in present]
    quals = [q for q in quals if q["tconst"] in present]
    cur.execute("DELETE FROM enrichment.title_relation_facts")
    n = 0
    for r in rows:
        for t in tconst_by_qid.get(r["film_qid"], []):
            cur.execute("INSERT INTO enrichment.title_relation_facts (tconst, film_qid, kind, target_qid, target_label, target_classes, via_qid, "
                        "via_label, source, source_url) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'Wikidata',%s)",
                        (t, r["film_qid"], r["kind"], r["target_qid"], r.get("target_label"), classes.get(r["target_qid"]), r.get("via_qid"),
                         r.get("via_label"), f"https://www.wikidata.org/wiki/{r['film_qid']}"))
            n += 1
    for f in cat_facts + collisions:
        cur.execute("INSERT INTO enrichment.title_relation_facts (tconst, film_qid, kind, target_qid, target_label, target_classes, source, "
                    "source_url, note, display_type, display_label) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (f["tconst"], qid_by_tconst.get(f["tconst"]), f["kind"], f.get("target_qid"), f.get("target_label"),
                     classes.get(f.get("target_qid")), f["source"], f.get("source_url"), f.get("note"),
                     f.get("display_type"), f.get("display_label")))
    qualified = 0
    for q in quals:                                   # a qualified READING of a raw fact; the raw columns are never rewritten
        cur.execute("UPDATE enrichment.title_relation_facts SET display_type=%s, display_label=%s, qualifier_source=%s, qualifier_url=%s "
                    "WHERE tconst=%s AND kind=%s AND target_qid=%s",
                    (q["display_type"], q["display_label"], q["qualifier_source"], q.get("qualifier_url"), q["tconst"], q["kind"], q["target_qid"]))
        qualified += cur.rowcount
    iso_conn.commit()
    return {"wikidata_facts": n, "catalog_facts": len(cat_facts), "qualified_facts": qualified, "title_collisions": len(collisions)}


def facts_from_db(cur) -> tuple[dict[str, list[dict]], dict[str, str]]:
    """Facts keyed by tconst (so catalog facts on films without a QID still count)."""
    cur.execute("SELECT tconst, film_qid, kind, target_qid, target_label, target_classes, via_qid, via_label, source, source_url, "
                "display_type, display_label, qualifier_source, qualifier_url FROM enrichment.title_relation_facts WHERE kind <> 'distinct_from'")
    by_t: dict[str, list[dict]] = defaultdict(list)
    qid: dict[str, str] = {}
    for t, fq, kind, tq, tl, tc, vq, vl, src, url, dt, dl, qs, qu in cur.fetchall():
        by_t[t].append({"film_qid": fq, "kind": kind, "target_qid": tq, "target_label": tl, "target_classes": tc or [],
                        "via_qid": vq, "via_label": vl, "source": src, "source_url": url,
                        "display_type": dt, "display_label": dl, "qualifier_source": qs, "qualifier_url": qu})
        if fq:
            qid[t] = fq
    return by_t, qid


def related_preview(cur, anchor: str, candidates: list[str], broad_rank: dict[str, int], watchability: dict) -> dict:
    by_t, qid = facts_from_db(cur)
    cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)", (candidates + [anchor],))
    meta = {t: (n, y) for t, n, y in cur.fetchall()}
    related, none_documented, unknown = [], 0, 0
    for c in candidates:
        if c == anchor:
            continue
        if not by_t.get(c) or not by_t.get(anchor):
            unknown += 1
            continue
        rels = relationships(qid.get(anchor, anchor), by_t[anchor], qid.get(c, c), by_t[c])
        q = [r for r in rels if r["type"] in QUALIFYING]
        if not q:
            none_documented += 1
            continue
        w = watchability.get(c)
        related.append({"tconst": c, "title": meta[c][0], "year": meta[c][1],
                        "relationships": q, "context_only": [r for r in rels if r["type"] in CONTEXT_ONLY],
                        "viewing_access": (w or {}).get("access") or "not checked",
                        "survival": (w or {}).get("survival") or "not checked",
                        "broad_similarity_rank": broad_rank.get(c)})
    order = {k: i for i, k in enumerate(QUALIFYING)}
    related.sort(key=lambda r: (min(order[x["type"]] for x in r["relationships"]), r["broad_similarity_rank"] or 10**6))
    return {"anchor": anchor, "anchor_title": meta[anchor][0], "related": related,
            "candidates_with_no_documented_relationship": none_documented,
            "candidates_unknown_no_relationship_data": unknown,
            "note": "no documented relationship means unknown, not unrelated; shared keywords or genres are never used here"}


# ---- targeted staging import (isolated copy only) -------------------------------------------------------------------
def fetch_classes(target_qids: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    qs = sorted(set(target_qids))
    for i in range(0, len(qs), 200):
        d = _sparql("SELECT ?s ?c WHERE { VALUES ?s { %s } ?s wdt:P31 ?c . }" % " ".join("wd:" + q for q in qs[i:i + 200]))
        for b in d["results"]["bindings"]:
            out[b["s"]["value"].rsplit("/", 1)[-1]].append(b["c"]["value"].rsplit("/", 1)[-1])
    return dict(out)


def targeted_import(iso_conn, work_dir: str, tconsts: list[str], provenance_dir: str) -> dict:
    """Imports exactly these films into the isolated copy (IMDb canonical), enriches them from the copy's SQLite clone (cache
    first, providers for gaps) and returns their Wikidata ids. Never touches production; refuses watched films."""
    import sqlite3

    import psycopg2

    from pipeline.postgres.build_candidate_manifest_a2 import PINNED_SNAPSHOT_DIR, PINNED_SNAPSHOT_ID
    from pipeline.postgres.decade_batch import enrich_clone, field_coverage, isolated_db_guard, sync_to_isolated
    from pipeline.postgres.import_imdb_candidates import import_candidate_titles

    cur = iso_conn.cursor()
    cur.execute("SELECT current_database()")
    isolated_db_guard("x/" + cur.fetchone()[0])
    prod = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    prod.set_session(readonly=True)
    pc = prod.cursor()
    pc.execute("SELECT DISTINCT tconst FROM personal.watch_sessions WHERE tconst = ANY(%s)", (tconsts,))
    if pc.fetchall():
        raise RuntimeError("a targeted-import film is watched")
    prod.close()
    rep = import_candidate_titles(iso_conn, PINNED_SNAPSHOT_DIR, PINNED_SNAPSHOT_ID, tconsts, datetime.now(timezone.utc).isoformat())
    iso_conn.commit()
    sconn = sqlite3.connect(os.path.join(work_dir, "acquisition_clone.db"))
    enr = enrich_clone(sconn, [{"tconst": t} for t in tconsts], provenance_dir)
    sync_to_isolated(sconn, iso_conn, tconsts, enr["wikidata_p345"]["qids"])
    sconn.close()
    coverage = field_coverage(cur, tconsts)
    cur.execute("SELECT tconst, wikidata_id FROM enrichment.wikidata_facts WHERE tconst = ANY(%s) AND wikidata_id IS NOT NULL", (tconsts,))
    qids = dict(cur.fetchall())                     # read BEFORE any other query reuses the cursor
    return {"imported": rep.tconsts_found_in_basics, "enrichment": enr, "coverage": coverage, "qid_by_tconst": qids}


def batch_relationship_report(cur, batch: list[str]) -> dict:
    """For each batch film: qualifying relationships to WATCHED films and to other films in the copy, with details."""
    by_t, qid = facts_from_db(cur)
    cur.execute("SELECT DISTINCT tconst FROM personal.watch_sessions")
    watched = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT tconst, primary_title, start_year FROM core.titles")
    meta = {t: (n, y) for t, n, y in cur.fetchall()}
    out = {}
    for b in batch:
        if not by_t.get(b):
            out[b] = {"has_relationship_data": False, "to_watched": [], "to_other": []}
            continue
        to_w, to_o = [], []
        for other, facts in by_t.items():
            if other == b:
                continue
            q = [r for r in relationships(qid.get(b, b), by_t[b], qid.get(other, other), facts) if r["type"] in QUALIFYING]
            if q:
                entry = {"tconst": other, "title": meta.get(other, ("?", None))[0], "year": meta.get(other, ("?", None))[1],
                         "relationships": q}
                (to_w if other in watched else to_o).append(entry)
        out[b] = {"has_relationship_data": True, "to_watched": to_w, "to_other": to_o}
    return out


# ---- three separately-labelled kinds of connection ----------------------------------------------------------------
FILMMAKER_ROLES = ("director", "writer")


def shared_filmmakers(cur, a: str, b: str) -> list[dict]:
    """People credited as director or writer on BOTH films (IMDb canonical credits). Never merged with relationships or subjects."""
    cur.execute("SELECT c1.nconst, p.primary_name, c1.role, c2.role FROM core.title_crew_members c1 "
                "JOIN core.title_crew_members c2 ON c2.nconst = c1.nconst AND c2.tconst = %s "
                "JOIN core.persons p ON p.nconst = c1.nconst WHERE c1.tconst = %s AND c1.role = ANY(%s) AND c2.role = ANY(%s)",
                (b, a, list(FILMMAKER_ROLES), list(FILMMAKER_ROLES)))
    out: dict[str, dict] = {}
    for n, name, r1, r2 in cur.fetchall():
        e = out.setdefault(n, {"nconst": n, "name": name, "roles": set()})
        e["roles"] |= {r1, r2}
    return [{"nconst": e["nconst"], "name": e["name"], "roles": sorted(e["roles"]), "source": "IMDb credits"} for e in out.values()]


def connection_kinds(cur, anchor: str, cand: str, component_scores: dict) -> dict:
    """documented_relationships (Wikidata / cited catalog), shared_subjects (specific shared labels: keywords, themes, subgenres beyond
    broad genre/period/production), shared_filmmakers (IMDb director/writer credits) -- reported side by side, never combined."""
    from pipeline.postgres.decade_batch import drivers

    by_t, qid = facts_from_db(cur)
    rels = []
    if by_t.get(anchor) and by_t.get(cand):
        rels = [r for r in relationships(qid.get(anchor, anchor), by_t[anchor], qid.get(cand, cand), by_t[cand]) if r["type"] in QUALIFYING]
    ev = drivers(cur, anchor, cand, component_scores)
    return {"documented_relationships": rels, "shared_subjects": ev["evidence"]["specific"],
            "broad_or_period": ev["evidence"]["broad_genres"] + ev["evidence"]["period_format"],
            "shared_filmmakers": shared_filmmakers(cur, anchor, cand), "score_drivers": ev["top_drivers"]}

"""Decade-by-decade enrichment of UNWATCHED films, run against an ISOLATED copy of film_completion_v2.

Question it answers: if we take the oldest unwatched films decade by decade, can enrichment make them recommendable --
and what is still missing? The scorer, its weights and the feature-builder code stay exactly as they are; only the data
the scorer sees changes.

Rules (from the controller's batch order):
  * inventory from the PINNED IMDb snapshot (hash-verified), unwatched by the watch ledger, adult titles and titles without a
    year excluded; features (movie, video) and shorts (short) counted separately; TV (tvSeries/tvMiniSeries/tvEpisode/
    tvSpecial/tvShort/tvMovie) left out of this batch;
  * the batch is the earliest non-empty decade, up to 25 titles, in a fixed hash order -- never by popularity or by how much
    metadata a title already has;
  * IMDb is canonical for identity, year, type, genres and credits; TMDB and Wikidata add plot, keywords, subgenres, themes,
    each labelled; Cinemorgue evidence stays spoiler-gated and out of ranking; nothing is inferred (in particular no spoken
    language is inferred for a silent film from its country or intertitles).
Every write goes to the isolated database named by FILM_COMPLETION_DECADE_DATABASE_URL and to a private SQLite clone; the
production Postgres database, the acquisition SQLite and the watch history are only read.
"""
from __future__ import annotations

import hashlib
import os
from collections import Counter, defaultdict

from pipeline.postgres.build_candidate_manifest_a2 import (
    PINNED_SNAPSHOT_ID, nn, read_tsv_rows, verify_pinned_snapshot, watched_tconsts_from_ledger,
)

BATCH_SALT = "decade-enrich-1"
BATCH_SIZE = 25
FEATURE_TYPES = ("movie", "video")
SHORT_TYPES = ("short",)
SNAPSHOT_YEAR = int(PINNED_SNAPSHOT_ID[:4])


def group_of(title_type: str) -> str | None:
    if title_type in FEATURE_TYPES:
        return "feature"
    if title_type in SHORT_TYPES:
        return "short"
    return None                                                   # TV and anything else: out of this batch


def hash_order(tconst: str) -> str:
    return hashlib.sha256(f"{BATCH_SALT}:{tconst}".encode()).hexdigest()


def decade_inventory(prod_cur) -> dict:
    """Counts by decade and group, split into 'in the pilot already' and 'available to import'. Read-only."""
    verify_pinned_snapshot(prod_cur)
    watched = watched_tconsts_from_ledger(prod_cur)
    prod_cur.execute("SELECT tconst FROM core.titles")
    in_pilot = {r[0] for r in prod_cur.fetchall()}
    counts: dict = defaultdict(lambda: defaultdict(Counter))
    excluded = Counter()
    members: dict = defaultdict(lambda: defaultdict(list))
    for row, idx in read_tsv_rows("title.basics.tsv.gz"):
        g = group_of(row[idx["titleType"]])
        if g is None:
            continue
        t = row[idx["tconst"]]
        year = nn(row[idx["startYear"]])
        if row[idx["isAdult"]] == "1":
            excluded["adult"] += 1
            continue
        if year is None:
            excluded["no_year"] += 1
            continue
        if int(year) > SNAPSHOT_YEAR:
            excluded["future_year"] += 1
            continue
        if t in watched:
            excluded["watched"] += 1
            continue
        decade = int(year) // 10 * 10
        where = "in_pilot" if t in in_pilot else "available_to_import"
        counts[g][decade][where] += 1
        members[g][decade].append((t, row[idx["primaryTitle"]], int(year), row[idx["titleType"]], where))
    return {"snapshot": PINNED_SNAPSHOT_ID, "excluded": dict(excluded),
            "counts": {g: {d: dict(c) for d, c in sorted(ds.items())} for g, ds in counts.items()}, "members": members}


def select_batch(inventory: dict, group: str = "feature", size: int = BATCH_SIZE, decade: int | None = None) -> dict:
    """Earliest non-empty decade of the group (or the named decade); up to `size` titles in the fixed hash order."""
    decades = sorted(d for d, c in inventory["counts"].get(group, {}).items() if sum(c.values()))
    decade = decades[0] if decade is None else decade
    if decade not in decades:
        raise ValueError(f"no {group} titles in the {decade}s")
    pool = inventory["members"][group][decade]
    chosen = sorted(pool, key=lambda m: hash_order(m[0]))[:size]
    return {"group": group, "decade": decade, "available_in_decade": len(pool), "selected": len(chosen),
            "titles": [{"tconst": t, "title": title, "year": y, "title_type": tt, "status": w} for t, title, y, tt, w in chosen]}


# ---- the run ----------------------------------------------------------------------------------------------------
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

ANCHOR_COUNT = 3
MODEL = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"      # the revision the frozen build resolved "main" to
USABLE_PLOT_CHARS = 80                                            # a usable plot = a TMDB overview (not the tagline) of at least ~one sentence
SILENT_ERA_LAST_YEAR = 1929                                       # language labels before this are flagged, never taken as spoken language
CONTENT_COMPONENTS = {
    "plot": "combined_text_embedding",
    "broad_genres": "imdb_genre_vector",                          # IMDb's ~28 broad genres
    "subgenres": "extended_genre_vector",                         # TMDB + Wikidata genres (specific: e.g. 'boxing film')
    "keywords": "enrichment_keyword_vector",                      # TMDB keywords
    "themes": "theme_vector",                                     # Wikidata themes / main subjects
}


# Pre-declared before the rule test was run. Applies to NEWLY IMPORTED films only; films already in the pilot pool are unaffected.
MIN_EVIDENCE_RULE = {
    "id": "import-min-evidence@1",
    "eligible_if": "a usable TMDB plot (overview of at least 80 characters; taglines do not count) AND at least one other content "
                   "family available in the build: genres (IMDb, or TMDB/Wikidata -- one family), keywords in the scorer's vocabulary, or themes",
    "not_content": "survival/format tags ('lost film', 'silent film', 'black and white', 'short film') never count as content",
    "scope": "newly imported films only; scores and the candidate pool are unchanged -- ineligible imports are left out of the list",
    "short_lists": "if fewer than five films qualify, the list is left short",
}
WATCHABILITY_TAGS = {"lost film", "silent film", "black and white", "short film"}
# keywords that describe how a film was MADE, not what it is about: never a shared subject
PRODUCTION_TAGS = {"woman director", "independent film", "based on novel or book", "based on play or musical"}


def content_families(cur, build_id: str, tconsts: list[str]) -> dict[str, dict]:
    """Per title, the content families the rule looks at, judged from LABELS (so survival/format tags never count):
    usable plot (overview only), genres (IMDb or TMDB/Wikidata), content keywords (in the scorer's top-500 vocabulary as the
    builder computes it, minus watchability tags), themes; plus whether a subgenre/keyword/theme is SPECIFIC."""
    cur.execute(f"SELECT tconst FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND length(coalesce(overview,'')) >= {USABLE_PLOT_CHARS}", (tconsts,))
    plot = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT DISTINCT tconst FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (tconsts,))
    imdb_g = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT tconst, genre FROM enrichment.tmdb_genres WHERE tconst = ANY(%s) UNION ALL "
                "SELECT tconst, coalesce(genre_label, genre_qid) FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)", (tconsts, tconsts))
    ext: dict[str, list] = defaultdict(list)
    for t, g in cur.fetchall():
        ext[t].append(g)
    cur.execute("SELECT keyword FROM enrichment.tmdb_keywords")
    vocab = {k for k, _ in Counter(r[0] for r in cur.fetchall()).most_common(500)}
    cur.execute("SELECT tconst, keyword FROM enrichment.tmdb_keywords WHERE tconst = ANY(%s)", (tconsts,))
    kws: dict[str, list] = defaultdict(list)
    for t, k in cur.fetchall():
        if k in vocab and k.lower() not in WATCHABILITY_TAGS | PRODUCTION_TAGS:
            kws[t].append(k)
    cur.execute("SELECT DISTINCT tconst FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)", (tconsts,))
    themes = {r[0] for r in cur.fetchall()}
    out = {}
    for t in tconsts:
        genre_labels = [g for g in ext.get(t, []) if g.lower() not in WATCHABILITY_TAGS]
        fams = [f for f, ok in (("genres", t in imdb_g or bool(genre_labels)), ("keywords", bool(kws.get(t))), ("themes", t in themes)) if ok]
        specific = classify_shared({"shared_extended_genres": ext.get(t, [])})["specific"] + [f"keyword: {k}" for k in kws.get(t, [])] \
            + (["themes"] if t in themes else [])
        out[t] = {"usable_plot": t in plot, "other_families": fams, "specific": specific,
                  "eligible": t in plot and bool(fams)}
    return out


def isolated_db_guard(url: str) -> str:
    """Every write in this module goes to a database whose name says it is the decade experiment -- never production."""
    name = url.rsplit("/", 1)[-1].split("?")[0]
    if not re.fullmatch(r"film_completion_v2_decade\d+", name):
        raise RuntimeError(f"refusing to write to {name!r}: not an isolated decade-batch database")
    return name


def _pg_bin(env: dict, base: list[str]) -> str:
    """Client tools must match the server's major version (pg_dump refuses an older client)."""
    major = subprocess.run(["psql", *base, "-d", "postgres", "-Atc", "SHOW server_version_num"], env=env,
                           capture_output=True, text=True, check=True).stdout.strip()[:2]
    path = f"/opt/homebrew/opt/postgresql@{major}/bin"
    if not os.path.exists(os.path.join(path, "pg_dump")):
        raise RuntimeError(f"no PostgreSQL {major} client tools found at {path}")
    return path


def create_isolated_copy(name: str, dump_dir: str) -> dict:
    """pg_dump of production (read-only) restored into a NEW database `name`. Refuses if `name` already exists."""
    if not re.fullmatch(r"film_completion_v2_decade\d+", name):
        raise RuntimeError("isolated copies must be named film_completion_v2_decade<N>")
    env = {**os.environ, "PGPASSWORD": os.environ["FILM_COMPLETION_PG_ADMIN_PASSWORD"]}
    base = ["-U", "film_completion_admin", "-h", "localhost"]
    pg_bin = _pg_bin(env, base)
    exists = subprocess.run([os.path.join(pg_bin, "psql"), *base, "-d", "postgres", "-Atc", f"SELECT 1 FROM pg_database WHERE datname='{name}'"],
                            env=env, capture_output=True, text=True, check=True).stdout.strip()
    if exists:
        raise RuntimeError(f"{name} already exists; drop it deliberately before re-creating")
    os.makedirs(dump_dir, exist_ok=True)
    dump = os.path.join(dump_dir, "film_completion_v2.dump")
    t0 = time.time()
    subprocess.run([os.path.join(pg_bin, "pg_dump"), *base, "-d", "film_completion_v2", "-Fc", "-f", dump], env=env, check=True)
    subprocess.run([os.path.join(pg_bin, "createdb"), *base, "-O", "film_completion_admin", name], env=env, check=True)
    subprocess.run([os.path.join(pg_bin, "pg_restore"), *base, "-d", name, "--no-owner", "--role=film_completion_admin", dump], env=env, check=True)
    return {"database": name, "dump": dump, "seconds": round(time.time() - t0, 1)}


def clone_sqlite(src: str, dest: str) -> dict:
    """APFS copy-on-write clone of the acquisition SQLite; provider results are written to the clone only."""
    if os.path.exists(dest):
        raise RuntimeError(f"{dest} exists")
    for side in ("-wal", "-shm"):
        if os.path.exists(src + side) and os.path.getsize(src + side) > 0 and side == "-wal":
            raise RuntimeError("source SQLite has a non-empty WAL; refusing to clone a possibly inconsistent file")
    subprocess.run(["cp", "-c", src, dest], check=True)
    c = sqlite3.connect(dest)
    ok = c.execute("PRAGMA quick_check").fetchone()[0]
    c.close()
    return {"clone": dest, "quick_check": ok}


def pick_anchors(prod_cur) -> list[dict]:
    """Fixed rule: the earliest watched feature films (movie/video), by year then id. Nearest era to the batch."""
    prod_cur.execute(
        "SELECT t.tconst, t.primary_title, t.start_year FROM core.titles t WHERE t.tconst IN "
        "(SELECT DISTINCT tconst FROM personal.watch_sessions) AND t.title_type = ANY(%s) AND t.start_year IS NOT NULL "
        "ORDER BY t.start_year, t.tconst LIMIT %s", (list(FEATURE_TYPES), ANCHOR_COUNT))
    return [{"tconst": t, "title": title, "year": y} for t, title, y in prod_cur.fetchall()]


# ---- coverage ---------------------------------------------------------------------------------------------------
def field_coverage(iso_cur, tconsts: list[str]) -> dict:
    """Per-field coverage for the batch titles in the isolated database, labelled by source."""
    def count(sql):
        iso_cur.execute(sql, (tconsts,))
        return iso_cur.fetchone()[0]
    return {
        "imdb_in_catalog": count("SELECT count(*) FROM core.titles WHERE tconst = ANY(%s)"),
        "imdb_runtime": count("SELECT count(*) FROM core.titles WHERE tconst = ANY(%s) AND runtime_minutes IS NOT NULL"),
        "imdb_genres": count("SELECT count(DISTINCT tconst) FROM core.title_genres_imdb WHERE tconst = ANY(%s)"),
        "imdb_directors": count("SELECT count(DISTINCT tconst) FROM core.title_crew_members WHERE tconst = ANY(%s) AND role='director'"),
        "imdb_principal_cast": count("SELECT count(DISTINCT tconst) FROM core.title_principals WHERE tconst = ANY(%s) AND category IN ('actor','actress','self')"),
        "imdb_rating": count("SELECT count(*) FROM core.ratings WHERE tconst = ANY(%s)"),
        "tmdb_matched": count("SELECT count(*) FROM enrichment.tmdb_identity WHERE tconst = ANY(%s) AND tmdb_id IS NOT NULL"),
        "tmdb_plot_any": count("SELECT count(*) FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND coalesce(overview,'') <> ''"),
        "tmdb_plot_usable": count(f"SELECT count(*) FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND length(coalesce(overview,'')) >= {USABLE_PLOT_CHARS}"),
        "tmdb_tagline": count("SELECT count(*) FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND coalesce(tagline,'') <> ''"),
        "tmdb_genres": count("SELECT count(DISTINCT tconst) FROM enrichment.tmdb_genres WHERE tconst = ANY(%s)"),
        "tmdb_keywords": count("SELECT count(DISTINCT tconst) FROM enrichment.tmdb_keywords WHERE tconst = ANY(%s)"),
        "tmdb_language": count("SELECT count(*) FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND original_language IS NOT NULL"),
        "wikidata_item": count("SELECT count(*) FROM enrichment.wikidata_facts WHERE tconst = ANY(%s) AND wikidata_id IS NOT NULL"),
        "wikidata_genres": count("SELECT count(DISTINCT tconst) FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)"),
        "wikidata_themes": count("SELECT count(DISTINCT tconst) FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)"),
        "ddd_any": count("SELECT count(DISTINCT tconst) FROM enrichment.ddd_triggers WHERE tconst = ANY(%s)"),
    }


def readiness(iso_cur, build_id: str, tconsts: list[str]) -> dict:
    """Title-level readiness in one build: scoreable at all (any scored component stored) and content-ready (usable plot
    plus another content signal), with specific signals (subgenres/keywords/themes) counted apart from broad IMDb genres."""
    from pilot.similarity import SIMILARITY_COMPONENTS

    iso_cur.execute("SELECT tconst, component FROM features.coverage_masks WHERE build_id=%s AND available AND tconst = ANY(%s)",
                    (build_id, tconsts))
    have: dict[str, set] = defaultdict(set)
    for t, c in iso_cur.fetchall():
        have[t].add(c)
    iso_cur.execute(f"SELECT tconst FROM enrichment.tmdb_detail WHERE tconst = ANY(%s) AND "
                    f"length(coalesce(overview,'')) >= {USABLE_PLOT_CHARS}", (tconsts,))
    usable_plot = {r[0] for r in iso_cur.fetchall()}
    specific = ("subgenres", "keywords", "themes")
    # a subgenre counts as specific only if its LABEL is more than a broad genre or a period/format tag ("silent film")
    iso_cur.execute("SELECT tconst, genre FROM enrichment.tmdb_genres WHERE tconst = ANY(%s) UNION ALL "
                    "SELECT tconst, coalesce(genre_label, genre_qid) FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)", (tconsts, tconsts))
    labels: dict[str, list] = defaultdict(list)
    for t, g in iso_cur.fetchall():
        labels[t].append(g)
    specific_sub = {t for t, gs in labels.items() if classify_shared({"shared_extended_genres": gs})["specific"]}
    out = Counter()
    per = {}
    for t in tconsts:
        h = have.get(t, set())
        sig = {k: (CONTENT_COMPONENTS[k] in h) for k in CONTENT_COMPONENTS}
        sig["subgenres"] = sig["subgenres"] and t in specific_sub
        plot_ok = sig["plot"] and t in usable_plot
        n_specific = sum(sig[k] for k in specific)
        scored = len(h & set(SIMILARITY_COMPONENTS))
        r = {"scored_components": scored, "scoreable": scored > 0, "usable_plot": plot_ok,
             "specific_signals": [k for k in specific if sig[k]], "broad_genres": sig["broad_genres"],
             "content_ready": plot_ok and (n_specific > 0 or sig["broad_genres"]),
             "content_ready_specific": plot_ok and n_specific > 0}
        per[t] = r
        for k in ("scoreable", "usable_plot", "broad_genres", "content_ready", "content_ready_specific"):
            out[k] += bool(r[k])
        for k in specific:
            out[f"has_{k}"] += sig[k]
    return {"titles": len(tconsts), **dict(out), "per_title": per}


# ---- ranking with a given build (scorer code untouched) ----------------------------------------------------------
def rank(cur, build_id: str, anchor: str, eligible: list[str]) -> list[dict]:
    from pilot.dedup import exclude_anchor_and_duplicate_titles
    from pilot.similarity import SimilarityEngine

    engine = SimilarityEngine(cur, build_id, list({anchor, *eligible}))
    elig = set(eligible)
    raw = [r for r in engine.recommend(anchor, top_n=len(eligible) + 1) if r["tconst"] in elig]
    cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)", ([anchor] + [r["tconst"] for r in raw],))
    meta = {t: (title, y) for t, title, y in cur.fetchall()}
    ordered = exclude_anchor_and_duplicate_titles(meta[anchor], raw, meta.get)
    for i, r in enumerate(ordered, 1):
        r["rank"] = i
    return ordered


_PERIOD_FORMAT = {"silent film", "black-and-white film", "black and white film", "short film", "feature film"}


def classify_shared(shared: dict) -> dict:
    """Splits what two films share into SPECIFIC subjects (keywords, themes, subgenres that are not just a broad genre),
    BROAD genres, PERIOD/format (decade, silent, black-and-white) and PRODUCTION facts (language label, country, director)."""
    broad_names = {g.lower() for g in shared.get("shared_imdb_genres", [])}
    specific, broad, period = [], list(shared.get("shared_imdb_genres", [])), []
    for g in shared.get("shared_extended_genres", []):
        key = g.lower().removesuffix(" film").strip()
        if g.lower() in _PERIOD_FORMAT:
            period.append(g)
        elif key in broad_names or g.lower() in broad_names or key in {"comedy", "drama", "romance", "documentary", "adventure", "family",
                                                                      "fantasy", "horror", "action", "crime", "thriller", "war", "western",
                                                                      "history", "music", "musical", "mystery", "sport", "biography",
                                                                      "animation", "science fiction", "sci-fi", "short", "news", "fiction",
                                                                      "historical"}:
            broad.append(g)
        else:
            specific.append(g)
    period += [k for k in shared.get("shared_keywords", []) if k.lower() in WATCHABILITY_TAGS]
    specific += [f"keyword: {k}" for k in shared.get("shared_keywords", []) if k.lower() not in WATCHABILITY_TAGS | PRODUCTION_TAGS] \
        + [f"theme: {t}" for t in shared.get("shared_themes", [])]
    if shared.get("same_decade"):
        period.append(f"same decade ({shared.get('decade')}s)")
    production = ([f"language label {shared.get('language')}"] if shared.get("same_language") else []) + \
                 [f"country {c}" for c in shared.get("shared_countries", [])] + [f"director {d}" for d in shared.get("shared_directors", [])]
    return {"specific": specific, "broad_genres": sorted(set(broad)), "period_format": period, "production": production}


def drivers(cur, anchor: str, cand: str, component_scores: dict) -> dict:
    from pilot.explain import build_explanation

    e = build_explanation(cur, anchor, cand, component_scores)
    total = sum(d["contribution"] for d in e["ranking_drivers"]) or 1.0
    top = [{"label": d["label"], "share": round(d["contribution"] / total, 2)} for d in e["ranking_drivers"] if d["contribution"] > 0][:3]
    shared = {k: v for k, v in (e.get("shared") or {}).items() if v}
    return {"top_drivers": top, "shared": shared, "evidence": classify_shared(shared), "supporting_context": e.get("supporting_context", [])[:3]}


# ---- enrichment into the SQLite clone ----------------------------------------------------------------------------
def wikidata_items_by_imdb(tconsts: list[str], provenance_dir: str) -> dict[str, list[str]]:
    """Wikidata's own IMDb-id statement (P345): which item says it IS this IMDb title. One SPARQL request; raw response
    kept as provenance. An IMDb id claimed by more than one item is returned with all of them (the caller refuses those)."""
    import requests

    from pipeline.postgres.build_candidate_manifest_a2 import WIKIDATA_ENDPOINT, WIKIDATA_UA

    if not tconsts:
        return {}
    values = " ".join(f'"{t}"' for t in sorted(tconsts))
    sparql = f"SELECT ?item ?imdb WHERE {{ VALUES ?imdb {{ {values} }} ?item wdt:P345 ?imdb . }} ORDER BY ?imdb ?item"
    r = requests.get(WIKIDATA_ENDPOINT, params={"query": sparql, "format": "json"}, headers={"User-Agent": WIKIDATA_UA}, timeout=60)
    r.raise_for_status()
    data = r.json()
    os.makedirs(provenance_dir, exist_ok=True)
    with open(os.path.join(provenance_dir, "p345_query.rq"), "w") as f:
        f.write(sparql)
    with open(os.path.join(provenance_dir, "p345_response.json"), "w") as f:
        json.dump({"fetched_at": datetime.now(timezone.utc).isoformat(), "endpoint": WIKIDATA_ENDPOINT, "response": data}, f, indent=1)
    out: dict[str, list[str]] = defaultdict(list)
    for b in data["results"]["bindings"]:
        out[b["imdb"]["value"]].append(b["item"]["value"].rsplit("/", 1)[-1])
    return dict(out)


def enrich_clone(sconn: sqlite3.Connection, titles: list[dict], provenance_dir: str) -> dict:
    """TMDB identity -> TMDB full detail -> Wikidata (TMDB-linked items through the normal chunk runner; for films TMDB
    cannot link, the item Wikidata itself ties to the IMDb id). Cached results are reused; only gaps go to the network.
    DoesTheDogDie: cache only (not part of this batch's provider order). Everything is written to the clone."""
    import pipeline.enrich as enrich
    from pipeline.full_catalog_acquisition import run_wikidata_chunk

    sconn.row_factory = sqlite3.Row
    tconsts = [t["tconst"] for t in titles]
    report: dict = {"tmdb_identity": Counter(), "tmdb_full_detail": Counter(), "wikidata_tmdb_linked": Counter(),
                    "wikidata_p345": {}, "provider_calls_note": "cached results reused; network only for gaps"}
    for t in tconsts:
        r = enrich.resolve_title_tmdb_identity(sconn, t)
        report["tmdb_identity"][r.outcome] += 1
    sconn.commit()
    for t in tconsts:
        row = sconn.execute("SELECT tmdb_id, enriched_at FROM title_enrichment WHERE tconst=?", (t,)).fetchone()
        if row and row["tmdb_id"] is not None:
            r = enrich.enrich_title_full_detail(sconn, t, sync_effective_genres=False)
            report["tmdb_full_detail"][r.outcome] += 1
        else:
            report["tmdb_full_detail"]["no_tmdb_id"] += 1
    sconn.commit()
    for o in run_wikidata_chunk(sconn, tconsts):
        report["wikidata_tmdb_linked"][o.outcome] += 1
    sconn.commit()

    # films with no Wikidata link through TMDB: ask Wikidata which item carries this IMDb id
    unlinked = [t for t in tconsts if not (sconn.execute("SELECT wikidata_id FROM title_enrichment WHERE tconst=?", (t,)).fetchone() or {"wikidata_id": None})["wikidata_id"]]
    by_imdb = wikidata_items_by_imdb(unlinked, provenance_dir)
    unique = {t: qs[0] for t, qs in by_imdb.items() if len(qs) == 1}
    ambiguous = {t: qs for t, qs in by_imdb.items() if len(qs) > 1}
    p345 = {"asked": len(unlinked), "found_unique": len(unique), "ambiguous_refused": len(ambiguous), "persisted": Counter(), "qids": unique}
    if unique:
        entities, failed = enrich.fetch_titles_wikidata_batch(list(unique.values()))
        label_qids = set()
        for e in entities.values():
            if e:
                label_qids |= enrich.collect_wikidata_label_qids(e)
        labels = enrich.wikidata_get_labels(sorted(label_qids)) if label_qids else {}
        for t, q in unique.items():
            e = entities.get(q)
            if q in failed or e is None:
                p345["persisted"]["source_failure"] += 1
                continue
            enrich.persist_title_wikidata_result(sconn, t, e, full_table_installed=True, sync_effective_genres=False, prefetched_labels=labels)
            p345["persisted"]["persisted"] += 1
        sconn.commit()
    report["wikidata_p345"] = p345
    for k in ("tmdb_identity", "tmdb_full_detail", "wikidata_tmdb_linked"):
        report[k] = dict(report[k])
    report["wikidata_p345"]["persisted"] = dict(p345["persisted"])
    return report


def sync_to_isolated(sconn, iso_conn, tconsts: list[str], p345_qids: dict[str, str]) -> dict:
    from pipeline.postgres.reconcile_enrichment import sync_watched_titles

    sconn.row_factory = None
    rep = sync_watched_titles(sconn, iso_conn, tconsts, sources=("tmdb", "wikidata", "ddd"))
    cur = iso_conn.cursor()
    for t, q in p345_qids.items():                               # record which item the Wikidata facts came from
        cur.execute("UPDATE enrichment.wikidata_facts SET wikidata_id=%s WHERE tconst=%s AND wikidata_id IS NULL", (q, t))
    iso_conn.commit()
    return {"sync": rep, "wikidata_id_from_p345": len(p345_qids)}


def cinemorgue_local(iso_conn, tconsts: list[str]) -> dict:
    """Local Cinemorgue dump only (no live site). Evidence is spoiler-gated and not a scored component."""
    from pipeline.postgres.cinemorgue_reconcile import populate_title_page_claims_for_titles, resolve_all_pages

    rep = {"resolve": resolve_all_pages(iso_conn, "2026-05-04")}
    iso_conn.commit()
    rep["claims"] = populate_title_page_claims_for_titles(iso_conn, tconsts)
    iso_conn.commit()
    return rep


def build(iso_conn, build_id: str) -> str:
    from pipeline.postgres.build_features import build_watched_features

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    build_watched_features(iso_conn, build_id, sentence_model_name=MODEL, sentence_model_revision=MODEL_REVISION, normalize_embeddings=True)
    cur = iso_conn.cursor()
    cur.execute("SELECT status FROM features.feature_builds WHERE build_id=%s", (build_id,))
    status = cur.fetchone()[0]
    if status != "complete":
        raise RuntimeError(f"build {build_id} ended {status}")
    return build_id


def _snapshot_rankings(cur, build_id: str, anchors: list[dict], eligible: list[str], batch: set[str], top: int = 5) -> dict:
    out = {}
    for a in anchors:
        ranked = rank(cur, build_id, a["tconst"], eligible)
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)", ([r["tconst"] for r in ranked[:top]],))
        meta = {t: (title, y) for t, title, y in cur.fetchall()}
        out[a["tconst"]] = {
            "top": [{"rank": r["rank"], "tconst": r["tconst"], "title": meta[r["tconst"]][0], "year": meta[r["tconst"]][1],
                     "new_in_batch": r["tconst"] in batch, "score": round(r["score"], 4), "components_used": r["n_components_used"],
                     **drivers(cur, a["tconst"], r["tconst"], r["component_scores"])} for r in ranked[:top]],
            "batch_ranks": {r["tconst"]: {"rank": r["rank"], "score": round(r["score"], 4), "components_used": r["n_components_used"]}
                            for r in ranked if r["tconst"] in batch},
            "ranked": len(ranked),
        }
    return out


def control_vs_frozen(cur, frozen: str, control: str, anchors: list[dict], pool: list[str]) -> dict:
    """The rebuilt control (B0) against the frozen live build, on the same pool and scorer, before any batch change."""
    cur.execute("SELECT count(*) FROM (SELECT tconst, component, available FROM features.coverage_masks WHERE build_id=%s "
                "EXCEPT SELECT tconst, component, available FROM features.coverage_masks WHERE build_id=%s) d", (control, frozen))
    mask_diff = cur.fetchone()[0]
    cur.execute("SELECT component, count(*) FROM (SELECT tconst, component, available FROM features.coverage_masks WHERE build_id=%s "
                "EXCEPT SELECT tconst, component, available FROM features.coverage_masks WHERE build_id=%s) d GROUP BY 1 ORDER BY 1", (control, frozen))
    by_comp = dict(cur.fetchall())
    out = {"frozen_build": frozen, "control_build": control, "coverage_mask_rows_that_differ": mask_diff, "differing_masks_by_component": by_comp,
           "anchors": {}}
    for a in anchors:
        f = {r["tconst"]: r for r in rank(cur, frozen, a["tconst"], pool)}
        c = {r["tconst"]: r for r in rank(cur, control, a["tconst"], pool)}
        common = set(f) & set(c)
        top = lambda m: [t for t, r in sorted(m.items(), key=lambda kv: kv[1]["rank"])][:5]
        shifts = [abs(f[t]["rank"] - c[t]["rank"]) for t in common]
        out["anchors"][a["tconst"]] = {
            "top5_identical": top(f) == top(c), "top5_same_set": set(top(f)) == set(top(c)),
            "titles_whose_rank_changed": sum(1 for s in shifts if s), "largest_rank_shift": max(shifts) if shifts else None,
            "largest_score_difference": round(max((abs(f[t]["score"] - c[t]["score"]) for t in common), default=0.0), 6),
            "ranked_frozen": len(f), "ranked_control": len(c)}
    return out


def protected_state(prod_cur, sqlite_path: str) -> dict:
    q = {
        "core_titles": "SELECT count(*) FROM core.titles", "watch_sessions": "SELECT count(*) FROM personal.watch_sessions",
        "review_items": "SELECT count(*) FROM personal.ranking_review_items", "review_labels": "SELECT count(*) FROM personal.ranking_review_labels",
        "revealed_items": "SELECT count(*) FROM personal.ranking_review_items WHERE revealed_at IS NOT NULL",
        "identity_corrections": "SELECT count(*) FROM personal.identity_corrections",
        "feature_builds": "SELECT count(*) || ':' || max(build_id) FILTER (WHERE status='complete') FROM features.feature_builds",
    }
    out = {}
    for k, sql in q.items():
        prod_cur.execute(sql)
        out[k] = prod_cur.fetchone()[0]
    st = os.stat(sqlite_path)
    out["acquisition_sqlite"] = {"size": st.st_size, "mtime": st.st_mtime}
    return out


def run(label: str, iso_name: str, work_dir: str, out_dir: str, decade: int | None = None) -> dict:
    import psycopg2

    from pilot.recommendation_service import candidate_pool
    from pipeline.postgres.build_candidate_manifest_a2 import PINNED_SNAPSHOT_DIR
    from pipeline.postgres.import_imdb_candidates import import_candidate_titles
    from config import DATA_DIR

    t0 = time.time()
    sqlite_src = os.path.join(DATA_DIR, "film_completion.db")
    prod = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    prod.set_session(readonly=True)
    pc = prod.cursor()
    rep: dict = {"label": label, "started_at": datetime.now(timezone.utc).isoformat(), "protected_before": protected_state(pc, sqlite_src)}

    inv = decade_inventory(pc)
    rep["inventory"] = {"snapshot": inv["snapshot"], "excluded": inv["excluded"], "counts": inv["counts"]}
    batch = select_batch(inv, "feature", decade=decade)
    anchors = pick_anchors(pc)
    rep["batch"] = {k: v for k, v in batch.items()}
    rep["anchors"] = anchors
    tconsts = [t["tconst"] for t in batch["titles"]]
    pc.execute("SELECT DISTINCT tconst FROM personal.watch_sessions WHERE tconst = ANY(%s)", (tconsts,))
    if pc.fetchall():
        raise RuntimeError("a batch title is now watched; rebuild the batch")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump({"salt": BATCH_SALT, **rep["batch"], "anchors": anchors}, f, indent=1)

    rep["isolated_copy"] = create_isolated_copy(iso_name, work_dir)
    rep["sqlite_clone"] = clone_sqlite(sqlite_src, os.path.join(work_dir, "acquisition_clone.db"))
    from urllib.parse import quote, urlparse
    prod_url = urlparse(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    iso_url = (f"postgresql://film_completion_admin:{quote(os.environ['FILM_COMPLETION_PG_ADMIN_PASSWORD'], safe='')}"
               f"@{prod_url.hostname}:{prod_url.port or 5432}/{iso_name}")     # the admin role owns the restored copy
    isolated_db_guard(iso_url)
    iso = psycopg2.connect(iso_url)
    ic = iso.cursor()
    rep["isolated_matches_production_at_start"] = {k: v for k, v in protected_state(ic, sqlite_src).items() if k != "acquisition_sqlite"} == \
        {k: v for k, v in rep["protected_before"].items() if k != "acquisition_sqlite"}

    batch_set = set(tconsts)
    builds = {}
    # B0: the copy as it is -- control
    builds["B0_control"] = build(iso, f"{label}_b0_control")
    pool0 = candidate_pool(ic, "films", "unwatched", False)["eligible"]
    pc.execute("SELECT build_id FROM features.feature_builds WHERE status='complete' ORDER BY completed_at DESC LIMIT 1")
    frozen = pc.fetchone()[0]
    rep["control_vs_frozen"] = control_vs_frozen(ic, frozen, builds["B0_control"], anchors, pool0)
    rep["B0"] = {"pool": len(pool0), "readiness_pool": {k: v for k, v in readiness(ic, builds["B0_control"], pool0).items() if k != "per_title"},
                 "rankings": _snapshot_rankings(ic, builds["B0_control"], anchors, pool0, batch_set)}

    # B1: the batch films added with IMDb canonical data only
    imp = import_candidate_titles(iso, PINNED_SNAPSHOT_DIR, PINNED_SNAPSHOT_ID, tconsts, datetime.now(timezone.utc).isoformat())
    iso.commit()
    rep["import"] = {"found_in_basics": imp.tconsts_found_in_basics, "missing": imp.missing_from_basics, "people": imp.people_imported}
    rep["coverage_before_enrichment"] = field_coverage(ic, tconsts)
    builds["B1_added"] = build(iso, f"{label}_b1_added")
    pool1 = candidate_pool(ic, "films", "unwatched", False)["eligible"]
    r1 = readiness(ic, builds["B1_added"], pool1)
    rep["B1"] = {"pool": len(pool1), "readiness_pool": {k: v for k, v in r1.items() if k != "per_title"},
                 "readiness_batch": {k: v for k, v in readiness(ic, builds["B1_added"], tconsts).items() if k != "per_title"},
                 "rankings": _snapshot_rankings(ic, builds["B1_added"], anchors, pool1, batch_set)}

    # B2: the same pool after enrichment of the batch films
    sconn = sqlite3.connect(os.path.join(work_dir, "acquisition_clone.db"))
    rep["enrichment"] = enrich_clone(sconn, batch["titles"], os.path.join(out_dir, "provenance"))
    rep["sync"] = sync_to_isolated(sconn, iso, tconsts, rep["enrichment"]["wikidata_p345"]["qids"])
    sconn.close()
    rep["cinemorgue_local"] = cinemorgue_local(iso, tconsts)
    rep["coverage_after_enrichment"] = field_coverage(ic, tconsts)
    builds["B2_described"] = build(iso, f"{label}_b2_described")
    pool2 = candidate_pool(ic, "films", "unwatched", False)["eligible"]
    r2 = readiness(ic, builds["B2_described"], tconsts)
    rep["B2"] = {"pool": len(pool2), "same_pool_as_B1": sorted(pool1) == sorted(pool2),
                 "readiness_pool": {k: v for k, v in readiness(ic, builds["B2_described"], pool2).items() if k != "per_title"},
                 "readiness_batch": {k: v for k, v in r2.items() if k != "per_title"}, "per_title_batch": r2["per_title"],
                 "rankings": _snapshot_rankings(ic, builds["B2_described"], anchors, pool2, batch_set)}
    ic.execute("SELECT t.tconst, d.original_language, d.spoken_languages FROM core.titles t LEFT JOIN enrichment.tmdb_detail d USING (tconst) WHERE t.tconst = ANY(%s)", (tconsts,))
    years = {t["tconst"]: t["year"] for t in batch["titles"]}
    rep["language_as_labelled_by_tmdb"] = {
        t: {"original_language": ol, "spoken_languages": sl,
            "flag": ("silent era: TMDB label is not evidence of spoken language (disputed/unverified)"
                     if ol and years.get(t, 9999) <= SILENT_ERA_LAST_YEAR else None)}
        for t, ol, sl in ic.fetchall()}
    rep["builds"] = builds
    iso.close()

    rep["protected_after"] = protected_state(pc, sqlite_src)
    rep["production_unchanged"] = rep["protected_after"] == rep["protected_before"]
    rep["elapsed_seconds"] = round(time.time() - t0, 1)
    with open(os.path.join(out_dir, "report.json"), "w") as f:
        json.dump(rep, f, indent=1, default=str)
    return rep



# ---- minimum-evidence rule test (on an existing batch copy) --------------------------------------------------------
def _top_entries(cur, anchor: str, rows: list[dict], imported: set, fam: dict) -> list[dict]:
    cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)", ([r["tconst"] for r in rows],))
    meta = {t: (title, y) for t, title, y in cur.fetchall()}
    out = []
    for r in rows:
        d = drivers(cur, anchor, r["tconst"], r["component_scores"])
        out.append({"rank": r["rank"], "tconst": r["tconst"], "title": meta[r["tconst"]][0], "year": meta[r["tconst"]][1],
                    "imported": r["tconst"] in imported, "components_used": r["n_components_used"], "score": round(r["score"], 4),
                    "top_drivers": d["top_drivers"], "shared_evidence": d["evidence"],
                    "specific_connection": bool(d["evidence"]["specific"]),
                    "rule": fam.get(r["tconst"])})
    return out


def apply_rule(ranked: list[dict], imported: set, fam: dict, top: int = 5) -> list[dict]:
    """Keeps every film already in the pool and only the imported films the rule admits; never pads a short list."""
    return [r for r in ranked if r["tconst"] not in imported or fam[r["tconst"]]["eligible"]][:top]


def _rule_lists(cur, build_id: str, anchors: list[dict], pool: list[str], imported: set, fam: dict) -> dict:
    res = {}
    for a in anchors:
        ranked = rank(cur, build_id, a["tconst"], pool)
        ruled = apply_rule(ranked, imported, fam)
        res[a["tconst"]] = {"current_top5": _top_entries(cur, a["tconst"], ranked[:5], imported, fam),
                            "with_rule_top5": _top_entries(cur, a["tconst"], ruled, imported, fam),
                            "imported_removed_by_rule_in_current_top5": sum(1 for r in ranked[:5] if r["tconst"] in imported and not fam[r["tconst"]]["eligible"]),
                            "ranks": {r["tconst"]: r["rank"] for r in ranked}}
    return res


def run_rule_test(work_dir: str, out_dir: str, iso_name: str = "film_completion_v2_decade2", label: str = "decade2") -> dict:
    import psycopg2
    from urllib.parse import quote, urlparse

    from config import DATA_DIR
    from pilot.recommendation_service import candidate_pool
    from pipeline.postgres.build_candidate_manifest_a2 import PINNED_SNAPSHOT_DIR
    from pipeline.postgres.import_imdb_candidates import import_candidate_titles

    sqlite_src = os.path.join(DATA_DIR, "film_completion.db")
    prod = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    prod.set_session(readonly=True)
    pc = prod.cursor()
    rep: dict = {"rule": MIN_EVIDENCE_RULE, "protected_before": protected_state(pc, sqlite_src)}
    base = json.load(open(os.path.join(out_dir, "report.json")))
    check = json.load(open(os.path.join(out_dir, "check_set.json")))
    anchors, batch = base["anchors"], [t["tconst"] for t in base["batch"]["titles"]]
    u = urlparse(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    iso_url = f"postgresql://film_completion_admin:{quote(os.environ['FILM_COMPLETION_PG_ADMIN_PASSWORD'], safe='')}@{u.hostname}:{u.port or 5432}/{iso_name}"
    isolated_db_guard(iso_url)
    iso = psycopg2.connect(iso_url)
    ic = iso.cursor()

    # Part 1: the 25-film batch, existing enriched build, scorer and pool fixed
    b2 = base["builds"]["B2_described"]
    pool = candidate_pool(ic, "films", "unwatched", False)["eligible"]
    rep["part1_pool"] = len(pool)
    rep["part1_pool_equals_batch_report"] = len(pool) == base["B2"]["pool"]
    fam = content_families(ic, b2, batch)
    rep["part1_batch_eligibility"] = {"eligible": sum(v["eligible"] for v in fam.values()), "of": len(batch),
                                      "with_specific_signal": sum(bool(v["specific"]) for v in fam.values()), "per_title": fam}
    rep["part1"] = _rule_lists(ic, b2, anchors, pool, set(batch), fam)

    # Part 2: the pre-registered check set, imported and enriched the same way, in a new build
    check_t = [f["tconst"] for f in check["films"]]
    pc.execute("SELECT DISTINCT tconst FROM personal.watch_sessions WHERE tconst = ANY(%s)", (check_t,))
    if pc.fetchall():
        raise RuntimeError("a check-set film is watched")
    imp = import_candidate_titles(iso, PINNED_SNAPSHOT_DIR, PINNED_SNAPSHOT_ID, check_t, datetime.now(timezone.utc).isoformat())
    iso.commit()
    sconn = sqlite3.connect(os.path.join(work_dir, "acquisition_clone.db"))
    enr = enrich_clone(sconn, [{"tconst": t} for t in check_t], os.path.join(out_dir, "provenance_check_set"))
    sync_to_isolated(sconn, iso, check_t, enr["wikidata_p345"]["qids"])
    sconn.close()
    rep["part2_import"] = {"found": imp.tconsts_found_in_basics, "enrichment": enr, "coverage": field_coverage(ic, check_t)}
    b3 = build(iso, f"{label}_b3_checkset")
    pool3 = candidate_pool(ic, "films", "unwatched", False)["eligible"]
    imported3 = set(batch) | set(check_t)
    fam3 = content_families(ic, b3, sorted(imported3))
    rep["part2_pool"] = len(pool3)
    rep["part2_check_eligibility"] = {t: fam3[t] for t in check_t}
    rep["part2"] = _rule_lists(ic, b3, anchors, pool3, imported3, fam3)
    rep["part2_check_films"] = {}
    for f in check["films"]:
        t = f["tconst"]
        per_anchor = {}
        for a in anchors:
            row = next(r for r in rank(ic, b3, a["tconst"], pool3) if r["tconst"] == t)
            d = drivers(ic, a["tconst"], t, row["component_scores"])
            ranked = rank(ic, b3, a["tconst"], pool3)
            ruled = [r for r in ranked if r["tconst"] not in imported3 or fam3[r["tconst"]]["eligible"]]
            per_anchor[a["tconst"]] = {"rank_current": row["rank"],
                                       "rank_with_rule": next((i for i, r in enumerate(ruled, 1) if r["tconst"] == t), None),
                                       "components_used": row["n_components_used"], "score": round(row["score"], 4),
                                       "top_drivers": d["top_drivers"], "shared_evidence": d["evidence"],
                                       "plot_similarity": None if row["component_scores"].get("combined_text_embedding") is None
                                       else round(row["component_scores"]["combined_text_embedding"], 3)}
        rep["part2_check_films"][t] = {"title": f["title"], "role": f["role"], "documented_anchor": f["anchor"], "per_anchor": per_anchor}
    rep["builds"] = {"B2": b2, "B3": b3}
    iso.close()
    rep["protected_after"] = protected_state(pc, sqlite_src)
    rep["production_unchanged"] = rep["protected_after"] == rep["protected_before"]
    with open(os.path.join(out_dir, "rule_test_report.json"), "w") as f:
        json.dump(rep, f, indent=1, default=str)
    return rep

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 2 and sys.argv[1] == "rule-test":
        out = run_rule_test(sys.argv[2], "pipeline/postgres/decade_batch2")
        print(json.dumps({"production_unchanged": out["production_unchanged"]}))
        raise SystemExit(0)
    if len(sys.argv) < 2 or sys.argv[1] not in ("inventory", "run"):
        print("usage: python -m pipeline.postgres.decade_batch inventory | run <work_dir> [--batch N] [--decade YYYY]")
        raise SystemExit(1)
    if sys.argv[1] == "inventory":
        import psycopg2
        c = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"]); c.set_session(readonly=True)
        inv = decade_inventory(c.cursor())
        print(json.dumps({"excluded": inv["excluded"], "counts": inv["counts"]}, indent=1, default=str))
    else:
        dec = int(sys.argv[sys.argv.index("--decade") + 1]) if "--decade" in sys.argv else None
        n = sys.argv[sys.argv.index("--batch") + 1] if "--batch" in sys.argv else "1"
        out = run(f"decade{n}", f"film_completion_v2_decade{n}", sys.argv[2], f"pipeline/postgres/decade_batch{n}", decade=dec)
        print(json.dumps({k: out[k] for k in ("production_unchanged", "elapsed_seconds")}))

"""Tracked, reproducible enrichment reconciliation for
film_completion_v2 -- carries already-resolved TMDB/Wikidata/DDD/
Cinemorgue results from SQLite into the enrichment.* schema, plus
review scores (enrichment.review_scores, added in migration 010).
Zero new provider calls; SQLite remains authoritative and untouched.

Known, documented gap: OMDb has no data anywhere in SQLite (no API key
was ever acquired) -- enrichment.omdb_facts stays empty, which is
correct, not a bug.

Cinemorgue's site-wide block: a watched title with NO
title_cinemorgue_attempts row is genuinely un-attempted, but Cinemorgue
is CURRENTLY under an active, persistent site-wide block (confirmed
ongoing, not a one-off outage) -- so "never attempted" and "blocked"
mean the same thing right now for those titles. They are written as
resolution_state='blocked', reason='not_attempted_provider_blocked'
(migration 011's reason column) rather than left absent, so a richness
check can tell "we know why this is missing" from "nobody has looked."
"""
from __future__ import annotations

import json

import psycopg2.extras


def reconcile_tmdb(sconn, pcur, watched: list[str]) -> dict:
    ph = ",".join("?" * len(watched))
    # tmdb_media_type may not exist on an older SQLite copy that
    # predates the media-type-aware resolver -- select it only if the
    # column is actually there, so this stays safe to run against
    # either.
    columns = {row[1] for row in sconn.execute("PRAGMA table_info(title_enrichment)").fetchall()}
    media_type_select = "tmdb_media_type" if "tmdb_media_type" in columns else "NULL"
    te_rows = sconn.execute(
        f"SELECT tconst, tmdb_id, overview, tagline, poster_path, backdrop_path, "
        f"spoken_languages, origin_country, original_language, budget, revenue, "
        f"tmdb_vote_average, tmdb_vote_count, tmdb_popularity, tmdb_genres, enriched_at, wikidata_id, "
        f"{media_type_select} AS tmdb_media_type "
        f"FROM title_enrichment WHERE tconst IN ({ph})", watched,
    ).fetchall()

    identity_rows, detail_rows, genre_rows = [], [], []
    wdid_by_tconst = {}
    for (t, tmdb_id, overview, tagline, poster, backdrop, spoken, origin, lang, budget, revenue,
         vavg, vcount, pop, genres_json, enriched_at, wdid, media_type) in te_rows:
        matched = tmdb_id is not None
        identity_rows.append((t, tmdb_id, "matched" if matched else "no_match", enriched_at, media_type))
        if wdid:
            wdid_by_tconst[t] = wdid
        if matched:
            detail_rows.append((
                t, overview, tagline, poster, backdrop, lang,
                json.dumps(json.loads(spoken)) if spoken else None,
                json.dumps(json.loads(origin)) if origin else None,
                budget, revenue, vavg, vcount, pop, enriched_at,
            ))
            if genres_json:
                for g in json.loads(genres_json):
                    genre_rows.append((t, g))

    # Guarded upsert, not blanket ON CONFLICT DO NOTHING: a title
    # manually marked needs_reevaluation (migration 036 -- a TV title
    # whose prior no_match came from the movie_results-only bug) must
    # be allowed to move forward to a genuine fresh 'matched' once
    # SQLite has one, but a later sync that still only carries the old,
    # stale 'no_match' (SQLite hasn't been re-run against the fixed
    # resolver yet) must not be allowed to downgrade it back to a
    # settled-looking absence. Every other existing row (already
    # 'matched' or a real 'no_match') is untouched either way -- the
    # WHERE clause only ever fires for needs_reevaluation rows, and
    # only ever toward 'matched'.
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state, resolved_at, media_type) "
        "VALUES %s ON CONFLICT (tconst) DO UPDATE SET "
        "tmdb_id = EXCLUDED.tmdb_id, resolution_state = EXCLUDED.resolution_state, "
        "resolved_at = EXCLUDED.resolved_at, media_type = EXCLUDED.media_type "
        "WHERE enrichment.tmdb_identity.resolution_state = 'needs_reevaluation' "
        "AND EXCLUDED.resolution_state = 'matched'",
        identity_rows,
    )
    # DO UPDATE, not DO NOTHING: a title matched before its full detail
    # was ever fetched (state B -- tmdb_id set, enriched_at NULL) gets a
    # real, mostly-NULL placeholder row here the first time reconcile_tmdb
    # runs for it. A DO NOTHING conflict target meant that once SQLite
    # later completed a genuine full-detail fetch, the fresh row was
    # silently dropped on every subsequent sync -- confirmed for real:
    # 4 of 5 titles freshly detailed in the pending-movie batch never
    # reached enrichment.tmdb_detail, since a stale all-NULL row already
    # existed from an earlier identity-only sync. SQLite is authoritative
    # here and its detail rows only ever improve (enrich_title_full_detail
    # never regresses good data on a later failure), so an unconditional
    # mirror is correct -- no guarded WHERE needed, unlike tmdb_identity's
    # needs_reevaluation case.
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.tmdb_detail (tconst, overview, tagline, poster_path, backdrop_path, "
        "original_language, spoken_languages, origin_country, budget, revenue, vote_average, vote_count, "
        "popularity, enriched_at) VALUES %s ON CONFLICT (tconst) DO UPDATE SET "
        "overview=EXCLUDED.overview, tagline=EXCLUDED.tagline, poster_path=EXCLUDED.poster_path, "
        "backdrop_path=EXCLUDED.backdrop_path, original_language=EXCLUDED.original_language, "
        "spoken_languages=EXCLUDED.spoken_languages, origin_country=EXCLUDED.origin_country, "
        "budget=EXCLUDED.budget, revenue=EXCLUDED.revenue, vote_average=EXCLUDED.vote_average, "
        "vote_count=EXCLUDED.vote_count, popularity=EXCLUDED.popularity, enriched_at=EXCLUDED.enriched_at",
        detail_rows,
    )
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.tmdb_genres (tconst, genre) VALUES %s ON CONFLICT DO NOTHING", genre_rows,
    )
    kw_rows = sconn.execute(
        f"SELECT DISTINCT tconst, keyword FROM title_keywords WHERE tconst IN ({ph})", watched,
    ).fetchall()
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.tmdb_keywords (tconst, keyword) VALUES %s ON CONFLICT DO NOTHING", kw_rows,
    )
    return {
        "identity": len(identity_rows), "detail": len(detail_rows), "genres": len(genre_rows),
        "keywords": len(kw_rows), "wikidata_ids_found": wdid_by_tconst,
    }


def reconcile_wikidata(sconn, pcur, watched: list[str], wdid_by_tconst: dict[str, str]) -> dict:
    ph = ",".join("?" * len(watched))
    wfa_rows = sconn.execute(
        f"SELECT tconst, status, completed_at FROM title_wikidata_full_attempts WHERE tconst IN ({ph})", watched,
    ).fetchall()
    facts_rows = [(t, wdid_by_tconst.get(t), status, completed_at) for t, status, completed_at in wfa_rows]
    # Same unconditional-mirror fix as tmdb_detail above: SQLite's
    # wikidata attempt state only ever advances, so a later real
    # transition (e.g. not_applicable -> full_success_with_data once a
    # wikidata_id is found) must actually land here.
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.wikidata_facts (tconst, wikidata_id, resolution_state, resolved_at) "
        "VALUES %s ON CONFLICT (tconst) DO UPDATE SET "
        "wikidata_id=EXCLUDED.wikidata_id, resolution_state=EXCLUDED.resolution_state, "
        "resolved_at=EXCLUDED.resolved_at",
        facts_rows,
    )
    missing = sorted(set(watched) - {r[0] for r in wfa_rows})

    wg_rows = sconn.execute(
        f"SELECT tconst, genre_qid, genre_label FROM title_wikidata_genres WHERE tconst IN ({ph})", watched,
    ).fetchall()
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.wikidata_genres (tconst, genre_qid, genre_label) VALUES %s "
        "ON CONFLICT DO NOTHING", wg_rows,
    )
    wt_rows = sconn.execute(
        f"SELECT tconst, theme_qid, theme_label, source FROM title_wikidata_themes WHERE tconst IN ({ph})", watched,
    ).fetchall()
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.wikidata_themes (tconst, theme_qid, theme_label, theme_source) "
        "VALUES %s ON CONFLICT DO NOTHING", wt_rows,
    )
    wa_rows = sconn.execute(
        f"SELECT tconst, award_qid, award_label, result, ceremony_qid, ceremony_label, year "
        f"FROM title_awards WHERE tconst IN ({ph})", watched,
    ).fetchall()
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.wikidata_awards (tconst, award_qid, award_label, result, ceremony_qid, "
        "ceremony_label, year) VALUES %s", wa_rows,
    )
    return {"facts": len(facts_rows), "genres": len(wg_rows), "themes": len(wt_rows),
            "awards": len(wa_rows), "not_yet_processed": missing}


def reconcile_ddd(sconn, pcur, watched: list[str]) -> dict:
    ph = ",".join("?" * len(watched))
    ddd_rows = sconn.execute(
        f"SELECT tconst, status, completed_at FROM title_ddd_attempts WHERE tconst IN ({ph})", watched,
    ).fetchall()
    # Same unconditional-mirror fix as tmdb_detail/wikidata_facts.
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.ddd_content (tconst, resolution_state, resolved_at) VALUES %s "
        "ON CONFLICT (tconst) DO UPDATE SET "
        "resolution_state=EXCLUDED.resolution_state, resolved_at=EXCLUDED.resolved_at",
        ddd_rows,
    )
    missing = sorted(set(watched) - {r[0] for r in ddd_rows})

    trig_rows = sconn.execute(
        f"SELECT tconst, topic_name, category, result FROM title_triggers WHERE tconst IN ({ph})", watched,
    ).fetchall()
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.ddd_triggers (tconst, topic_name, category, result) VALUES %s", trig_rows,
    )
    return {"content": len(ddd_rows), "triggers": len(trig_rows), "not_yet_processed": missing}


def reconcile_cinemorgue(sconn, pcur, watched: list[str], core_nconsts: set[str]) -> dict:
    ph = ",".join("?" * len(watched))
    cm_rows = sconn.execute(
        f"SELECT tconst, status, completed_at FROM title_cinemorgue_attempts WHERE tconst IN ({ph})", watched,
    ).fetchall()
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.cinemorgue_status (tconst, resolution_state, resolved_at) VALUES %s "
        "ON CONFLICT (tconst) DO NOTHING", cm_rows,
    )
    attempted = {r[0] for r in cm_rows}
    not_attempted = sorted(set(watched) - attempted)
    # Cinemorgue's site-wide block is currently active for every
    # not-yet-attempted title -- write this explicitly rather than
    # leaving the row absent (see module docstring).
    blocked_rows = [(t, "blocked", "not_attempted_provider_blocked") for t in not_attempted]
    if blocked_rows:
        psycopg2.extras.execute_values(
            pcur, "INSERT INTO enrichment.cinemorgue_status (tconst, resolution_state, reason) VALUES %s "
            "ON CONFLICT (tconst) DO NOTHING", blocked_rows,
        )

    deaths_raw = sconn.execute(
        f"SELECT tconst, nconst, actor_name, character_name, death_description, death_sex, source_type, "
        f"scraped_at FROM cinemorgue_deaths WHERE tconst IN ({ph})", watched,
    ).fetchall()
    deaths_rows = [
        (t, n if n in core_nconsts else None, actor, char, desc, sex, stype, scraped)
        for t, n, actor, char, desc, sex, stype, scraped in deaths_raw
    ]
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.cinemorgue_deaths (tconst, nconst, actor_name, character_name, "
        "death_description, death_sex, source_type, scraped_at) VALUES %s", deaths_rows,
    )
    return {"attempted": len(cm_rows), "blocked_recorded": len(blocked_rows), "deaths": len(deaths_rows)}


def reconcile_all(sconn, pconn, watched: list[str]) -> dict:
    """Runs every reconciliation step in one place, in the dependency
    order that matters (TMDB's wikidata_id feeds the Wikidata facts
    step; core.persons must exist before Cinemorgue's nconst FK check)."""
    pcur = pconn.cursor()
    pcur.execute("SELECT nconst FROM core.persons")
    core_nconsts = {r[0] for r in pcur.fetchall()}

    tmdb_report = reconcile_tmdb(sconn, pcur, watched)
    pconn.commit()
    wikidata_report = reconcile_wikidata(sconn, pcur, watched, tmdb_report.pop("wikidata_ids_found"))
    pconn.commit()
    ddd_report = reconcile_ddd(sconn, pcur, watched)
    pconn.commit()
    cinemorgue_report = reconcile_cinemorgue(sconn, pcur, watched, core_nconsts)
    pconn.commit()

    from pipeline.postgres.review_scores import reconcile_review_scores
    review_rows = reconcile_review_scores(sconn, pcur, watched)
    psycopg2.extras.execute_values(
        pcur, "INSERT INTO enrichment.review_scores (tconst, source_id, source_name, raw_score, "
        "normalized_score, review_count, score_type, retrieved_at, provenance_source, normalization_method) "
        "VALUES %s ON CONFLICT DO NOTHING", review_rows,
    )
    pconn.commit()
    pcur.close()

    return {
        "tmdb": tmdb_report, "wikidata": wikidata_report, "ddd": ddd_report,
        "cinemorgue": cinemorgue_report, "review_scores": len(review_rows),
    }


VALID_SOURCES = ("tmdb", "wikidata", "ddd", "cinemorgue", "review_scores")


def sync_watched_titles(sconn, pconn, tconsts: list[str], sources: tuple[str, ...] = ("tmdb", "wikidata", "ddd")) -> dict:
    """Reconciles only the named sources for an explicit, bounded list
    of tconsts -- the reusable path for a source-specific batch (e.g.
    "these 9 movies just got a real Wikidata/DDD pass") that must not
    also touch Cinemorgue/review_scores -- or even TMDB's own tables --
    when they weren't requested. 'wikidata' needs a wikidata_id, which
    has always come from TMDB's external_ids rather than an independent
    Wikidata fetch, but reading it must not silently also write
    tmdb_identity/tmdb_detail/tmdb_genres/tmdb_keywords as a side
    effect when 'tmdb' itself wasn't requested -- so this reads
    wikidata_id directly off SQLite's title_enrichment instead of
    calling the full reconcile_tmdb when only 'wikidata' is wanted.

    Every reconcile_* call here is scoped to exactly `tconsts` -- never
    a wider set -- so this can be called repeatedly for small, named
    batches without ever touching titles outside that batch."""
    unknown = set(sources) - set(VALID_SOURCES)
    if unknown:
        raise ValueError(f"unknown source(s): {sorted(unknown)} -- must be one of {VALID_SOURCES}")

    pcur = pconn.cursor()
    report = {}

    wikidata_ids_found = {}
    if "tmdb" in sources:
        tmdb_report = reconcile_tmdb(sconn, pcur, tconsts)
        wikidata_ids_found = tmdb_report.pop("wikidata_ids_found")
        pconn.commit()
        report["tmdb"] = tmdb_report
    elif "wikidata" in sources:
        ph = ",".join("?" * len(tconsts))
        wdid_rows = sconn.execute(
            f"SELECT tconst, wikidata_id FROM title_enrichment WHERE tconst IN ({ph}) "
            "AND wikidata_id IS NOT NULL", tconsts,
        ).fetchall()
        wikidata_ids_found = dict(wdid_rows)

    if "wikidata" in sources:
        report["wikidata"] = reconcile_wikidata(sconn, pcur, tconsts, wikidata_ids_found)
        pconn.commit()

    if "ddd" in sources:
        report["ddd"] = reconcile_ddd(sconn, pcur, tconsts)
        pconn.commit()

    if "cinemorgue" in sources:
        pcur.execute("SELECT nconst FROM core.persons")
        core_nconsts = {r[0] for r in pcur.fetchall()}
        report["cinemorgue"] = reconcile_cinemorgue(sconn, pcur, tconsts, core_nconsts)
        pconn.commit()

    if "review_scores" in sources:
        from pipeline.postgres.review_scores import reconcile_review_scores
        review_rows = reconcile_review_scores(sconn, pcur, tconsts)
        psycopg2.extras.execute_values(
            pcur, "INSERT INTO enrichment.review_scores (tconst, source_id, source_name, raw_score, "
            "normalized_score, review_count, score_type, retrieved_at, provenance_source, normalization_method) "
            "VALUES %s ON CONFLICT DO NOTHING", review_rows,
        )
        pconn.commit()
        report["review_scores"] = len(review_rows)

    pcur.close()
    return report

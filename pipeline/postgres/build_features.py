"""Tracked feature-vector builder for film_completion_v2's 17-component
contract (features.title_vectors + features.coverage_masks). Moved
from the scratchpad prototype -- the vector-construction logic itself
was not part of the quality-correction phase's criticism (only the
CLUSTERING step that consumes these vectors was; see
build_taste_profiles.py), so this is a structural move plus two real
additions: automatic 'failed' status on exception (previously a crash
left a stale 'building' row that needed manual deletion before a
retry), and a handful of pure one-hot builders extracted for direct
unit testing.

Honest per-title availability, never invented zeros -- see each
component's mark_unavailable() reason string for why. Never touches
title_features, never activates a feature store, never changes
recommender.py.
"""
from __future__ import annotations

from collections import Counter, defaultdict


def one_hot_vector(items: set, index: dict[object, int]) -> list[float]:
    """Pure multi-hot encoder: given a title's set of category values
    and a fixed {value: dimension_index} vocabulary, returns the
    multi-hot vector. Used for imdb_genre_vector, extended_genre_vector,
    theme_vector, language_vector (singleton set), country_vector."""
    vec = [0.0] * len(index)
    for item in items:
        vec[index[item]] = 1.0
    return vec


def build_vocab_index(values: list) -> dict[object, int]:
    return {v: i for i, v in enumerate(sorted(values, key=str))}


MOOD_UNANSWERED_SENTINEL = -1.0
MOOD_USABLE_SCORES = {"yes": 1.0, "no": 0.0}


def build_mood_content_vector(topic_idx: dict[str, int], results_by_topic: dict[str, str]) -> list[float]:
    """DDD mood/content vector for a matched title.

    Corrected from the original "0.5 default for any uncovered topic"
    scheme: confirmed live (v10/v11 fixed-pair comparison) that padding
    every title's uncovered topics with the SAME neutral value
    manufactures agreement between two films that simply weren't asked
    about the same things -- adding 91 brand-new DDD topics shifted
    every pair's mood similarity even though neither film's own real
    answers changed at all.

    Only "yes" (1.0) and "no" (0.0) are usable evidence -- an explicit
    negative answer is real, meaningful signal, kept distinct from "we
    don't know." Three other states collapse to the SAME
    MOOD_UNANSWERED_SENTINEL (-1.0), because none of them is binary
    yes/no evidence this correction is scoped to compare:
      - the topic has no row at all for this title (DDD's page never
        covered it)
      - the topic's row says "unknown" (DDD itself could not determine
        an answer)
      - the topic's row says "unclear" (DDD found conflicting/ambiguous
        signal)
    A future change could score "unknown"/"unclear" differently from
    "never covered" -- not done here, to keep this correction scoped
    to the one confirmed bug (manufactured agreement from padding).

    The sentinel is deliberately not a valid cosine-similarity input
    value (-1.0 can't arise from any real topic score) so a comparison
    function can reliably detect and exclude it -- see
    pilot.similarity.joint_observed_similarity, which computes
    similarity only over topics where BOTH titles in a pair have a
    real (non-sentinel) value, returning unavailable (None) rather than
    a fabricated score when no such topic exists for a given pair."""
    vec = [MOOD_UNANSWERED_SENTINEL] * len(topic_idx)
    for topic, result in results_by_topic.items():
        if result in MOOD_USABLE_SCORES:
            vec[topic_idx[topic]] = MOOD_USABLE_SCORES[result]
    return vec


def build_death_content_vector(death_rows: list[tuple[str | None, str]]) -> list[float]:
    """death_rows: list of (death_sex, source_type) for one matched
    Cinemorgue title. Dimensions: [total, male, female, unknown_sex,
    film_sourced, artist_sourced]."""
    return [
        float(len(death_rows)),
        float(sum(1 for s, _ in death_rows if s == "male")),
        float(sum(1 for s, _ in death_rows if s == "female")),
        float(sum(1 for s, _ in death_rows if s is None)),
        float(sum(1 for _, s in death_rows if s == "film")),
        float(sum(1 for _, s in death_rows if s == "artist")),
    ]


def build_metadata_vector(
    runtime_minutes: int | None, is_adult: bool, title_type: str, title_type_idx: dict[str, int],
) -> list[float]:
    vec = [runtime_minutes if runtime_minutes is not None else 0.0, 1.0 if is_adult else 0.0]
    vec += [0.0] * len(title_type_idx)
    vec[2 + title_type_idx[title_type]] = 1.0
    return vec


def build_watched_features(conn, build_id: str, *, sentence_model_name: str,
                            sentence_model_revision: str, normalize_embeddings: bool) -> dict:
    """Builds all 17 feature components for every title in core.titles
    and persists them to features.title_vectors/coverage_masks/
    title_person_sets, tied to `build_id`. Marks the build 'failed'
    (with the exception message) rather than leaving a stale 'building'
    row if anything raises -- a retry can then proceed without a manual
    DELETE first."""
    import json

    import psycopg2.extras
    from sentence_transformers import SentenceTransformer

    cur = conn.cursor()
    cur.execute("SELECT tconst FROM core.titles ORDER BY tconst")
    tconsts = [r[0] for r in cur.fetchall()]
    n = len(tconsts)

    manifest = {
        "model_name": sentence_model_name, "model_revision": sentence_model_revision,
        "normalize_embeddings": normalize_embeddings,
    }
    cur.execute(
        "INSERT INTO features.feature_builds (build_id, status, builder_contract_id, manifest) "
        "VALUES (%s, 'building', 'pg-watched-feature-build@1', %s) "
        "ON CONFLICT (build_id) DO UPDATE SET status='building', manifest=EXCLUDED.manifest, failure_reason=NULL",
        (build_id, json.dumps(manifest)),
    )
    conn.commit()

    try:
        vectors, masks = [], []

        def add_vector(t, component, vec):
            vectors.append((build_id, t, component, vec))
            masks.append((build_id, t, component, True, None))

        def mark_unavailable(t, component, reason):
            masks.append((build_id, t, component, False, reason))

        cur.execute("SELECT tconst, genre FROM core.title_genres_imdb")
        genres_by_t = defaultdict(set)
        for t, g in cur.fetchall():
            genres_by_t[t].add(g)
        imdb_genre_idx = build_vocab_index(sorted({g for gs in genres_by_t.values() for g in gs}))
        for t in tconsts:
            gs = genres_by_t.get(t)
            if gs:
                add_vector(t, "imdb_genre_vector", one_hot_vector(gs, imdb_genre_idx))
            else:
                mark_unavailable(t, "imdb_genre_vector", "no_imdb_genres_listed")

        cur.execute("SELECT tconst, genre FROM enrichment.tmdb_genres")
        tmdb_g_by_t = defaultdict(set)
        for t, g in cur.fetchall():
            tmdb_g_by_t[t].add(("tmdb", g))
        cur.execute("SELECT tconst, genre_qid FROM enrichment.wikidata_genres")
        wd_g_by_t = defaultdict(set)
        for t, q in cur.fetchall():
            wd_g_by_t[t].add(("wikidata", q))
        ext_vocab = {k for s in list(tmdb_g_by_t.values()) + list(wd_g_by_t.values()) for k in s}
        ext_idx = build_vocab_index(sorted(ext_vocab, key=str))
        for t in tconsts:
            combined = tmdb_g_by_t.get(t, set()) | wd_g_by_t.get(t, set())
            if combined:
                add_vector(t, "extended_genre_vector", one_hot_vector(combined, ext_idx))
            else:
                mark_unavailable(t, "extended_genre_vector", "no_tmdb_or_wikidata_genres")

        cur.execute("SELECT tconst, theme_qid FROM enrichment.wikidata_themes")
        themes_by_t = defaultdict(set)
        for t, q in cur.fetchall():
            themes_by_t[t].add(q)
        theme_idx = build_vocab_index({q for qs in themes_by_t.values() for q in qs})
        for t in tconsts:
            ts = themes_by_t.get(t)
            if ts:
                add_vector(t, "theme_vector", one_hot_vector(ts, theme_idx))
            else:
                mark_unavailable(t, "theme_vector", "no_wikidata_themes")

        for t in tconsts:
            mark_unavailable(t, "imdb_plot_embedding", "imdb_bulk_files_have_no_plot_field")
            mark_unavailable(t, "imdb_keyword_vector", "imdb_bulk_files_have_no_keyword_field")
            mark_unavailable(t, "omdb_text_embedding", "no_omdb_data_acquired")

        cur.execute("SELECT tconst, overview, tagline FROM enrichment.tmdb_detail")
        text_by_t = {
            t: " ".join(x for x in (ov, tg) if x) for t, ov, tg in cur.fetchall()
            if (ov and ov.strip()) or (tg and tg.strip())
        }
        model = SentenceTransformer(sentence_model_name, revision=sentence_model_revision)
        ordered_t = list(text_by_t.keys())
        embeddings = model.encode(
            [text_by_t[t] for t in ordered_t], normalize_embeddings=normalize_embeddings, show_progress_bar=False,
        )
        emb_by_t = {t: embeddings[i].tolist() for i, t in enumerate(ordered_t)}
        for t in tconsts:
            if t in emb_by_t:
                add_vector(t, "tmdb_text_embedding", emb_by_t[t])
                add_vector(t, "combined_text_embedding", emb_by_t[t])
            else:
                mark_unavailable(t, "tmdb_text_embedding", "no_tmdb_overview_or_tagline")
                mark_unavailable(t, "combined_text_embedding", "no_text_source_available")

        cur.execute("SELECT tconst, keyword FROM enrichment.tmdb_keywords")
        kw_pairs = cur.fetchall()
        top_keywords = [k for k, _ in Counter(k for _, k in kw_pairs).most_common(500)]
        kw_idx = build_vocab_index(top_keywords)
        kw_by_t = defaultdict(set)
        for t, k in kw_pairs:
            if k in kw_idx:
                kw_by_t[t].add(k)
        for t in tconsts:
            ks = kw_by_t.get(t)
            if ks:
                add_vector(t, "enrichment_keyword_vector", one_hot_vector(ks, kw_idx))
            else:
                mark_unavailable(t, "enrichment_keyword_vector", "no_tmdb_keywords_in_top_500_vocab")

        cur.execute("SELECT tconst, original_language FROM enrichment.tmdb_detail WHERE original_language IS NOT NULL")
        lang_by_t = dict(cur.fetchall())
        lang_idx = build_vocab_index(set(lang_by_t.values()))
        for t in tconsts:
            lg = lang_by_t.get(t)
            if lg:
                add_vector(t, "language_vector", one_hot_vector({lg}, lang_idx))
            else:
                mark_unavailable(t, "language_vector", "no_tmdb_original_language")

        cur.execute("SELECT tconst, origin_country FROM enrichment.tmdb_detail WHERE origin_country IS NOT NULL")
        country_by_t = {t: oc for t, oc in cur.fetchall() if oc}
        country_idx = build_vocab_index({c for codes in country_by_t.values() for c in codes})
        for t in tconsts:
            codes = country_by_t.get(t)
            if codes:
                add_vector(t, "country_vector", one_hot_vector(set(codes), country_idx))
            else:
                mark_unavailable(t, "country_vector", "no_tmdb_origin_country")

        cur.execute("SELECT tconst, start_year FROM core.titles")
        year_by_t = {t: y for t, y in cur.fetchall() if y is not None}
        decade_idx = build_vocab_index({(y // 10) * 10 for y in year_by_t.values()})
        for t in tconsts:
            y = year_by_t.get(t)
            if y is not None:
                add_vector(t, "era_vector", one_hot_vector({(y // 10) * 10}, decade_idx))
            else:
                mark_unavailable(t, "era_vector", "no_start_year")

        cur.execute("SELECT tconst FROM enrichment.ddd_content WHERE resolution_state = 'matched'")
        ddd_matched = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT tconst, topic_name, result FROM enrichment.ddd_triggers")
        trig_by_t = defaultdict(dict)
        topics = set()
        for t, tp, res in cur.fetchall():
            trig_by_t[t][tp] = res
            topics.add(tp)
        topic_idx = build_vocab_index(topics)
        for t in tconsts:
            if t in ddd_matched:
                add_vector(t, "mood_content_vector", build_mood_content_vector(topic_idx, trig_by_t.get(t, {})))
            else:
                mark_unavailable(t, "mood_content_vector", "ddd_not_matched")

        # Authoritative source as of W2 remediation: the reconciled
        # cinemorgue.* schema via reporting.cinemorgue_feature_evidence,
        # NOT enrichment.cinemorgue_deaths (legacy SQLite-sourced, no
        # certainty/disputed concept at all, no longer read here).
        #
        # Filters on evidence_class = 'settled_death' specifically, NOT
        # the broader `settled` flag (which also includes
        # settled_survives) and NOT merely "not disputed" (evidence-
        # policy correction, migration 037): a disputed event is
        # excluded as before, but so is a genuinely UNRESOLVED one --
        # canonical_outcome='unresolved'/'not_applicable' means "a real
        # claim exists but never resolves to a fate," which is not a
        # death no matter how undisputed it is. Real case this fixes:
        # Back to the Future's "Libyan Terrorist" and "Terrorist Van
        # Driver" (certainty=possible, canonical_outcome=unresolved --
        # "possibly killed... we learn they crash later" with no
        # resolution ever given) were both being counted as deaths
        # purely because nothing disputed them; there's no dispute
        # because there's no settled claim to dispute in the first
        # place. A survives record can never inflate this count either,
        # since survives is its own evidence_class, checked nowhere
        # here.
        #
        # death_sex has no equivalent in the new schema yet (see
        # migration 035's note) -- every row's sex comes back unknown
        # rather than fabricated, same as any other genuinely-absent
        # source in this function.
        cur.execute(
            "SELECT tconst FROM reporting.title_cinemorgue_status WHERE status NOT IN ('source_absent', 'not_checked')"
        )
        cm_matched = {r[0] for r in cur.fetchall()}
        # Narrower than cm_matched: a title's own Cinemorgue page was
        # FULLY processed (coverage_state='matched_checked' -- migration
        # 031's 'complete'/'page_matched_no_death_information'), not
        # merely 'incomplete_unresolved_people' (processing_incomplete
        # or person_claims_only -- the title's own page was never fully
        # checked, or never matched at all). Only this narrower set may
        # ever produce a genuine confirmed-zero vector; a title whose
        # own-page check isn't finished hasn't earned the right to claim
        # "checked everyone, found nothing."
        cur.execute(
            "SELECT tconst FROM reporting.title_cinemorgue_status WHERE status IN "
            "('complete', 'page_matched_no_death_information')"
        )
        cm_fully_checked = {r[0] for r in cur.fetchall()}
        cur.execute(
            "SELECT tconst, evidence_source_type FROM reporting.cinemorgue_feature_evidence "
            "WHERE evidence_class = 'settled_death'"
        )
        deaths_by_t = defaultdict(list)
        for t, stype in cur.fetchall():
            deaths_by_t[t].append((None, stype))
        # Titles with ZERO settled_death rows split into two genuinely
        # different cases, and conflating them was the remaining real
        # bug: a title fully checked with truly nothing claimed for
        # anyone (page_matched_no_death_information) IS a confirmed
        # zero -- but a title whose Cinemorgue evidence is entirely
        # disputed/possible/uncertain (Back to the Future: 3 disputed +
        # 2 uncertain, zero settled) is NOT a confirmed zero, it's an
        # unknown. An available [0,...] vector is indistinguishable
        # from "checked, no deaths" to any downstream consumer -- it
        # must read as unavailable instead, so a recommender can't
        # treat "we don't know" as "observed absence of deaths".
        cur.execute("SELECT DISTINCT tconst FROM reporting.cinemorgue_feature_evidence")
        titles_with_any_evidence = {r[0] for r in cur.fetchall()}
        for t in tconsts:
            if t in cm_matched:
                if deaths_by_t.get(t):
                    add_vector(t, "death_content_vector", build_death_content_vector(deaths_by_t[t]))
                elif t not in titles_with_any_evidence and t in cm_fully_checked:
                    # Genuinely zero claims for anyone, AND the title's
                    # own page was fully processed -- a real, checked
                    # absence.
                    add_vector(t, "death_content_vector", build_death_content_vector([]))
                elif t not in titles_with_any_evidence:
                    # Zero claims so far, but the title's own page was
                    # never fully checked (incomplete_unresolved_people:
                    # processing_incomplete or person_claims_only) --
                    # "nothing found yet" is not "checked, found
                    # nothing." Unknown, not a confirmed zero.
                    mark_unavailable(t, "death_content_vector", "cinemorgue_page_not_fully_checked_no_evidence_yet")
                else:
                    # Real evidence exists (disputed/possible/
                    # uncertain/survives-only) but nothing settles to a
                    # death -- unknown, not a confirmed zero.
                    mark_unavailable(t, "death_content_vector", "only_disputed_or_uncertain_evidence_no_settled_death")
            else:
                mark_unavailable(t, "death_content_vector", "cinemorgue_not_matched_or_not_yet_processed")

        cur.execute("SELECT tconst, average_rating, num_votes FROM core.ratings")
        imdb_rating_by_t = {t: (r, v) for t, r, v in cur.fetchall()}
        cur.execute("SELECT tconst, vote_average, vote_count, popularity FROM enrichment.tmdb_detail")
        tmdb_rating_by_t = {t: (va, vc, pop) for t, va, vc, pop in cur.fetchall()}
        for t in tconsts:
            ir, tr = imdb_rating_by_t.get(t), tmdb_rating_by_t.get(t)
            if ir or tr:
                add_vector(t, "quality_vector", [
                    ir[0] if ir else 0.0, float(ir[1]) if ir else 0.0,
                    tr[0] if tr and tr[0] is not None else 0.0,
                    float(tr[1]) if tr and tr[1] is not None else 0.0,
                    tr[2] if tr and tr[2] is not None else 0.0,
                ])
            else:
                mark_unavailable(t, "quality_vector", "no_imdb_or_tmdb_rating")

        cur.execute("SELECT tconst, result FROM enrichment.wikidata_awards")
        awards_by_t = defaultdict(Counter)
        for t, res in cur.fetchall():
            awards_by_t[t][res] += 1
        for t in tconsts:
            c = awards_by_t.get(t)
            if c:
                add_vector(t, "awards_vector", [float(c.get("won", 0)), float(c.get("nominated", 0))])
            else:
                mark_unavailable(t, "awards_vector", "no_wikidata_awards_recorded")

        cur.execute("SELECT tconst, runtime_minutes, is_adult, title_type FROM core.titles")
        meta_by_t = {t: (rt, adult, tt) for t, rt, adult, tt in cur.fetchall()}
        title_type_idx = build_vocab_index({tt for _, _, tt in meta_by_t.values()})
        for t in tconsts:
            rt, adult, tt = meta_by_t[t]
            add_vector(t, "metadata_vector", build_metadata_vector(rt, adult, tt, title_type_idx))

        for i in range(0, len(vectors), 500):
            psycopg2.extras.execute_values(
                cur, "INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES %s "
                "ON CONFLICT (build_id, tconst, component) DO UPDATE SET vector=EXCLUDED.vector",
                vectors[i:i + 500],
            )
        for i in range(0, len(masks), 2000):
            psycopg2.extras.execute_values(
                cur, "INSERT INTO features.coverage_masks (build_id, tconst, component, available, reason) "
                "VALUES %s ON CONFLICT (build_id, tconst, component) DO UPDATE SET available=EXCLUDED.available, "
                "reason=EXCLUDED.reason", masks[i:i + 2000],
            )

        person_rows = []
        cur.execute("SELECT tconst, nconst, role FROM core.title_crew_members")
        for t, nc, role in cur.fetchall():
            person_rows.append((build_id, t, role, nc))
        cur.execute("SELECT tconst, nconst FROM core.title_principals WHERE category IN ('actor','actress')")
        for t, nc in cur.fetchall():
            person_rows.append((build_id, t, "principal_cast", nc))
        for i in range(0, len(person_rows), 2000):
            psycopg2.extras.execute_values(
                cur, "INSERT INTO features.title_person_sets (build_id, tconst, role, nconst) VALUES %s "
                "ON CONFLICT DO NOTHING", person_rows[i:i + 2000],
            )

        cur.execute(
            "UPDATE features.feature_builds SET status='complete', completed_at=now(), row_count=%s WHERE build_id=%s",
            (n, build_id),
        )
        conn.commit()
        return {"build_id": build_id, "titles": n, "vectors": len(vectors), "masks": len(masks),
                "person_rows": len(person_rows), "text_embeddings": len(emb_by_t)}
    except Exception as exc:
        conn.rollback()
        cur.execute(
            "UPDATE features.feature_builds SET status='failed', failure_reason=%s WHERE build_id=%s",
            (str(exc), build_id),
        )
        conn.commit()
        raise

-- Film Completion v2 -- migration 041: scope watched-completeness
-- reporting to the personal ledger, not "every core.titles row"
--
-- reporting.watched_title_completeness_matrix has always selected FROM
-- core.titles with no ledger filter at all -- correct only because
-- core.titles has held exactly the watched cohort (2,358 titles) since
-- the shadow migration began. Checkpoint A2 is about to import ~250
-- unwatched candidates into core.titles for the discovery-interface
-- expansion; without this filter, "watched-completeness" reporting
-- would silently start describing unwatched titles too -- a different,
-- unrelated question this view was never designed to answer, and whose
-- generally-sparser enrichment profile would corrupt the real watched-
-- cohort completeness picture.
--
-- Scoped via personal.watch_sessions (the authoritative personal
-- ledger -- see pilot/watched_membership.py), not a stored flag: a
-- title's watched status is derived fresh from the ledger every time,
-- consistent with "changing a watched entry must immediately affect
-- eligibility" everywhere else in the system.

DROP VIEW reporting.watched_title_completeness_matrix;

CREATE VIEW reporting.watched_title_completeness_matrix AS
WITH crew AS (
    SELECT tconst,
           bool_or(role = 'director') AS has_director,
           bool_or(role = 'writer')   AS has_writer
    FROM core.title_crew_members
    GROUP BY tconst
),
people_linked AS (
    SELECT n.tconst,
           count(*)                                            AS linked_nconsts,
           count(*) FILTER (WHERE p.nconst IS NOT NULL)         AS resolved_nconsts
    FROM (
        SELECT tconst, nconst FROM core.title_principals
        UNION
        SELECT tconst, nconst FROM core.title_crew_members
    ) n
    LEFT JOIN core.persons p ON p.nconst = n.nconst
    GROUP BY n.tconst
),
feature_latest AS (
    SELECT build_id FROM features.feature_builds
    WHERE status = 'complete' ORDER BY completed_at DESC LIMIT 1
),
feature_gaps AS (
    SELECT cm.tconst,
           count(*) FILTER (
               WHERE NOT cm.available
               AND cm.reason NOT IN (
                   'imdb_bulk_files_have_no_keyword_field',
                   'imdb_bulk_files_have_no_plot_field',
                   'no_omdb_data_acquired'
               )
           )                                                                                  AS unavailable_meaningful,
           jsonb_agg(cm.component ORDER BY cm.component) FILTER (
               WHERE NOT cm.available
               AND cm.reason NOT IN (
                   'imdb_bulk_files_have_no_keyword_field',
                   'imdb_bulk_files_have_no_plot_field',
                   'no_omdb_data_acquired'
               )
           )                                                                                  AS blocked_components
    FROM features.coverage_masks cm, feature_latest fl
    WHERE cm.build_id = fl.build_id
    GROUP BY cm.tconst
),
watched_titles AS (
    SELECT DISTINCT tconst FROM personal.watch_sessions
)
SELECT
    t.tconst,
    t.primary_title,
    t.start_year,

    CASE WHEN t.primary_title IS NOT NULL AND t.start_year IS NOT NULL
         THEN 'complete' ELSE 'incomplete' END                         AS imdb_title_identity,

    CASE WHEN EXISTS(SELECT 1 FROM core.title_akas a WHERE a.tconst = t.tconst)
         THEN 'complete' ELSE 'source_absent' END                      AS imdb_aliases_languages,

    CASE WHEN EXISTS(SELECT 1 FROM core.title_principals p WHERE p.tconst = t.tconst)
         THEN 'complete' ELSE 'source_absent' END                      AS imdb_principals,

    CASE WHEN c.has_director AND c.has_writer THEN 'complete'
         WHEN c.has_director OR c.has_writer  THEN 'partial'
         ELSE 'source_absent' END                                      AS imdb_directors_writers,

    CASE WHEN pl.linked_nconsts IS NULL THEN 'source_absent'
         WHEN pl.resolved_nconsts = pl.linked_nconsts THEN 'complete'
         WHEN pl.resolved_nconsts > 0 THEN 'partial'
         ELSE 'incomplete' END                                         AS imdb_people,

    CASE WHEN ti.resolution_state = 'matched' THEN 'complete'
         WHEN ti.resolution_state = 'no_match' THEN 'source_absent'
         ELSE 'unresolved' END                                         AS tmdb_identity,

    CASE WHEN ti.resolution_state = 'no_match' THEN 'source_absent'
         WHEN td.tconst IS NOT NULL AND EXISTS(SELECT 1 FROM enrichment.tmdb_genres g WHERE g.tconst = t.tconst)
         THEN 'complete'
         WHEN ti.resolution_state = 'matched' THEN 'incomplete'
         ELSE 'unresolved' END                                         AS tmdb_details_credits,

    CASE WHEN wf.resolution_state = 'full_success_with_data' THEN 'complete'
         WHEN wf.resolution_state = 'full_success_empty' THEN 'complete'
         WHEN wf.resolution_state = 'not_applicable' THEN 'source_absent'
         WHEN wf.resolution_state IS NULL THEN 'unresolved'
         ELSE 'incomplete' END                                         AS wikidata,

    CASE WHEN dc.resolution_state = 'matched' THEN 'complete'
         WHEN dc.resolution_state = 'no_match' THEN 'source_absent'
         WHEN dc.resolution_state IS NULL THEN 'unresolved'
         ELSE 'incomplete' END                                         AS doesthedogdie,

    cs.status                                                          AS cinemorgue,

    CASE WHEN fg.unavailable_meaningful IS NULL OR fg.unavailable_meaningful = 0 THEN 'ready'
         WHEN fg.unavailable_meaningful >= 9 THEN 'blocked'
         ELSE 'partial' END                                            AS feature_generation,
    fg.blocked_components,

    CASE
        WHEN cs.status = 'manual_review' THEN 'manual_review'
        WHEN ti.resolution_state IS DISTINCT FROM 'no_match' AND ti.resolution_state IS DISTINCT FROM 'matched' THEN 'incomplete'
        WHEN wf.resolution_state IS NULL THEN 'incomplete'
        WHEN dc.resolution_state IS NULL THEN 'incomplete'
        WHEN cs.status IN ('not_checked', 'incomplete_unresolved_people') THEN 'incomplete'
        WHEN fg.unavailable_meaningful >= 9 THEN 'incomplete'
        WHEN pl.resolved_nconsts IS DISTINCT FROM pl.linked_nconsts THEN 'incomplete'
        ELSE 'ready'
    END                                                                  AS overall_enrichment

FROM core.titles t
JOIN watched_titles wt          ON wt.tconst = t.tconst
LEFT JOIN crew c               ON c.tconst = t.tconst
LEFT JOIN people_linked pl      ON pl.tconst = t.tconst
LEFT JOIN enrichment.tmdb_identity ti ON ti.tconst = t.tconst
LEFT JOIN enrichment.tmdb_detail td   ON td.tconst = t.tconst
LEFT JOIN enrichment.wikidata_facts wf ON wf.tconst = t.tconst
LEFT JOIN enrichment.ddd_content dc   ON dc.tconst = t.tconst
LEFT JOIN reporting.title_cinemorgue_status cs ON cs.tconst = t.tconst
LEFT JOIN feature_gaps fg      ON fg.tconst = t.tconst;

-- Film Completion v2 -- migration 030: watched-cohort completeness matrix (W2B)
-- One row per watched title (core.titles is watched-cohort-scoped), with a
-- per-dimension status across every source touched by this cohort so far.
-- "Complete" means complete relative to that source's own snapshot -- not
-- that the source necessarily documents every real-world fact about the
-- title (e.g. a title.akas.tsv.gz snapshot with zero alternate titles for
-- an obscure film is a legitimate, complete absence, not a gap).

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
           count(*) FILTER (WHERE NOT cm.available)                                          AS unavailable_total,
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
manual_review_flags AS (
    SELECT t.tconst,
           EXISTS(SELECT 1 FROM cinemorgue.death_events de WHERE de.tconst = t.tconst AND de.certainty = 'disputed') AS has_disputed_event
    FROM core.titles t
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

    CASE WHEN tc.coverage_state = 'checked' THEN 'complete'
         WHEN tc.coverage_state = 'no_information' THEN 'source_absent'
         WHEN tc.coverage_state = 'not_checked' THEN 'not_checked'
         ELSE 'unresolved' END                                         AS cinemorgue,

    CASE WHEN fg.unavailable_meaningful IS NULL OR fg.unavailable_meaningful = 0 THEN 'ready'
         WHEN fg.unavailable_meaningful >= 9 THEN 'blocked'
         ELSE 'partial' END                                            AS feature_generation,
    fg.blocked_components,

    CASE
        WHEN mr.has_disputed_event THEN 'manual_review'
        WHEN ti.resolution_state IS DISTINCT FROM 'no_match' AND ti.resolution_state IS DISTINCT FROM 'matched' THEN 'incomplete'
        WHEN wf.resolution_state IS NULL THEN 'incomplete'
        WHEN dc.resolution_state IS NULL THEN 'incomplete'
        WHEN tc.coverage_state = 'not_checked' THEN 'incomplete'
        WHEN fg.unavailable_meaningful >= 9 THEN 'incomplete'
        WHEN pl.resolved_nconsts IS DISTINCT FROM pl.linked_nconsts THEN 'incomplete'
        ELSE 'ready'
    END                                                                  AS overall_enrichment

FROM core.titles t
LEFT JOIN crew c               ON c.tconst = t.tconst
LEFT JOIN people_linked pl      ON pl.tconst = t.tconst
LEFT JOIN enrichment.tmdb_identity ti ON ti.tconst = t.tconst
LEFT JOIN enrichment.tmdb_detail td   ON td.tconst = t.tconst
LEFT JOIN enrichment.wikidata_facts wf ON wf.tconst = t.tconst
LEFT JOIN enrichment.ddd_content dc   ON dc.tconst = t.tconst
LEFT JOIN cinemorgue.title_coverage tc ON tc.tconst = t.tconst
LEFT JOIN feature_gaps fg      ON fg.tconst = t.tconst
LEFT JOIN manual_review_flags mr ON mr.tconst = t.tconst;

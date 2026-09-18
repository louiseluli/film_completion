-- Film Completion v2 -- migration 008: reporting
-- Current-state and completion-status views over the append-only
-- acquisition history. Views only -- no tables, no stored state.

CREATE VIEW reporting.title_canonical_completeness AS
SELECT
    t.tconst,
    (t.tconst IS NOT NULL)                              AS imdb_identity_complete,
    (t.primary_title IS NOT NULL AND t.start_year IS NOT NULL) AS imdb_titles_complete,
    EXISTS(SELECT 1 FROM core.title_akas a WHERE a.tconst = t.tconst)         AS imdb_akas_present,
    EXISTS(SELECT 1 FROM core.title_genres_imdb g WHERE g.tconst = t.tconst) AS imdb_genres_present,
    EXISTS(SELECT 1 FROM core.ratings r WHERE r.tconst = t.tconst)           AS imdb_ratings_present,
    EXISTS(SELECT 1 FROM core.title_principals p WHERE p.tconst = t.tconst) AS imdb_people_present,
    EXISTS(SELECT 1 FROM core.title_crew_members c WHERE c.tconst = t.tconst) AS imdb_credits_present,
    EXISTS(
        SELECT 1 FROM provenance.entity_snapshot_processing e
        WHERE e.entity_type='title' AND e.entity_id=t.tconst AND e.file_name='title.akas.tsv.gz'
    ) AS imdb_akas_processed
FROM core.titles t;

CREATE VIEW reporting.title_provider_resolution AS
SELECT
    t.tconst,
    (SELECT resolution_state FROM provenance.source_resolution
     WHERE entity_type='title' AND entity_id=t.tconst AND source='tmdb'
     ORDER BY id DESC LIMIT 1) AS tmdb_resolved,
    (SELECT resolution_state FROM provenance.source_resolution
     WHERE entity_type='title' AND entity_id=t.tconst AND source='omdb'
     ORDER BY id DESC LIMIT 1) AS omdb_resolved,
    (SELECT resolution_state FROM provenance.source_resolution
     WHERE entity_type='title' AND entity_id=t.tconst AND source='wikidata'
     ORDER BY id DESC LIMIT 1) AS wikidata_resolved,
    (SELECT resolution_state FROM provenance.source_resolution
     WHERE entity_type='title' AND entity_id=t.tconst AND source='ddd'
     ORDER BY id DESC LIMIT 1) AS ddd_resolved,
    (SELECT resolution_state FROM provenance.source_resolution
     WHERE entity_type='title' AND entity_id=t.tconst AND source='cinemorgue'
     ORDER BY id DESC LIMIT 1) AS cinemorgue_resolved
FROM core.titles t;

CREATE VIEW reporting.watched_titles AS
SELECT DISTINCT tconst FROM personal.user_watch_events;

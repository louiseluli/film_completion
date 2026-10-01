-- Film Completion v2 -- migration 036: TMDB media-type awareness (Postgres side)
--
-- pipeline/enrich.py::resolve_title_tmdb_identity (SQLite) was fixed
-- this batch to check tv_results/tv_episode_results, not just movie_
-- results -- the confirmed root cause of every TV-type watched title
-- showing a false tmdb_identity no_match. This migration brings the
-- same awareness to the Postgres side these results sync into
-- (reconcile_enrichment.py:reconcile_tmdb), and marks the titles whose
-- existing no_match decision was made by the OLD, movie-only code path
-- as needing re-evaluation -- not re-fetched (no provider calls were
-- made in this batch), just correctly labeled as unverified rather
-- than a confirmed absence.

ALTER TABLE enrichment.tmdb_identity ADD COLUMN media_type TEXT
    CHECK (media_type IN ('movie', 'tv', 'tv_episode'));

ALTER TABLE enrichment.tmdb_identity DROP CONSTRAINT tmdb_identity_resolution_state_check;
ALTER TABLE enrichment.tmdb_identity ADD CONSTRAINT tmdb_identity_resolution_state_check
    CHECK (resolution_state = ANY (ARRAY['matched', 'no_match', 'needs_reevaluation']));

-- Every watched title whose own IMDb title_type is TV-shaped and whose
-- tmdb_identity is currently a plain 'no_match' was resolved only
-- against movie_results -- that's not a verified absence, so relabel
-- it explicitly rather than let it keep reading as "checked and
-- confirmed absent."
UPDATE enrichment.tmdb_identity ti
SET resolution_state = 'needs_reevaluation'
FROM core.titles t
WHERE ti.tconst = t.tconst
  AND ti.resolution_state = 'no_match'
  AND t.title_type IN ('tvSeries', 'tvMiniSeries', 'tvMovie', 'tvEpisode', 'tvSpecial', 'tvShort');

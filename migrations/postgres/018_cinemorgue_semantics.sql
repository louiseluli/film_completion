-- Film Completion v2 -- migration 018: Cinemorgue semantic model correction
-- The pilot review found that resolved_state was conflating two
-- different questions: "did we look, and find anything" (coverage)
-- and "what actually happens to the character" (outcome). A vision/
-- dream death with an explicit "survives in reality" resolution was
-- being flagged as a source_conflict against a terse title-page
-- listing, when both sources actually agree a death was depicted and
-- neither contradicts the canonical survival.
--
-- Three concepts, kept separate as requested:
--   coverage_state (this migration simplifies person_title_outcomes to
--     ONLY this): checked / no_information / not_checked
--     (identity_unresolved remains page-level, in unresolved_pages)
--   death_depiction (per event): permanent_death / apparent_death /
--     feigned_death / dream_or_vision_death / deleted_scene_death /
--     temporary_or_reversed_death / ambiguous_event
--   canonical_outcome (per event): dies / survives / unresolved / not_applicable
-- A title can contain a death_depiction while canonical_outcome is
-- 'survives' -- these are no longer the same field.

ALTER TABLE cinemorgue.death_events ADD COLUMN death_depiction TEXT
    CHECK (death_depiction IN ('permanent_death', 'apparent_death', 'feigned_death',
        'dream_or_vision_death', 'deleted_scene_death', 'temporary_or_reversed_death', 'ambiguous_event'));
ALTER TABLE cinemorgue.death_events ADD COLUMN canonical_outcome TEXT
    CHECK (canonical_outcome IN ('dies', 'survives', 'unresolved', 'not_applicable'));

-- Actor names mentioned in a title-page death-list bullet that could
-- NOT be resolved to an nconst (out of the current watched-cohort
-- scope of core.persons) -- kept visible rather than silently
-- disappearing, per the Cabin in the Woods audit (20/30 cast resolved;
-- the other 10 are real, listed, just not yet in core.persons' scope).
CREATE TABLE cinemorgue.unresolved_mentions (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_page_id BIGINT NOT NULL REFERENCES cinemorgue.source_pages(id),
    mentioned_name TEXT NOT NULL,
    character_name TEXT
);
CREATE INDEX ix_unresolved_mentions_page ON cinemorgue.unresolved_mentions(source_page_id);

DROP VIEW cinemorgue.person_title_outcomes;
CREATE VIEW cinemorgue.person_title_outcomes AS
WITH relevant_pairs AS (
    SELECT DISTINCT nconst, tconst FROM core.title_principals WHERE category IN ('actor', 'actress')
),
has_claim AS (
    SELECT DISTINCT nconst, tconst FROM cinemorgue.outcome_claims WHERE nconst IS NOT NULL AND tconst IS NOT NULL
),
person_status AS (
    SELECT nconst, true AS has_matched_page FROM cinemorgue.person_matches
    WHERE match_status = 'matched' GROUP BY nconst
),
title_status AS (
    SELECT tconst, true AS has_matched_page FROM cinemorgue.title_matches
    WHERE match_status = 'matched' GROUP BY tconst
)
SELECT
    rp.nconst, rp.tconst,
    CASE
        WHEN hc.nconst IS NOT NULL THEN 'checked'
        WHEN COALESCE(ps.has_matched_page, false) AND COALESCE(ts.has_matched_page, false) THEN 'no_information'
        ELSE 'not_checked'
    END AS coverage_state
FROM relevant_pairs rp
LEFT JOIN has_claim hc ON hc.nconst = rp.nconst AND hc.tconst = rp.tconst
LEFT JOIN person_status ps ON ps.nconst = rp.nconst
LEFT JOIN title_status ts ON ts.tconst = rp.tconst;

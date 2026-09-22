-- Film Completion v2 -- migration 025: align cinemorgue.outcomes with
-- cinemorgue.title_snapshot_attempts
--
-- The original no_event_rows CTE pulled from the OLD, pair-level
-- person_title_outcomes view (checked/no_information/not_checked),
-- which predates person_claims_only, the person-page-claims-only
-- title state, and the "0 titles are not_attempted" guarantee from
-- title_snapshot_attempts. That left a real inconsistency: the report
-- could say "0 titles not attempted" while the outcomes view still
-- produced thousands of actor-level 'not_checked' rows, because the
-- two views disagreed about what "checked" means.
--
-- Also splits what used to be a single "nothing found" outcome into
-- two real, different facts:
--   no_death_information     the TITLE was checked and genuinely has
--                            ZERO claims for anyone at all
--   no_actor_specific_evidence  the title DOES have Cinemorgue
--                            coverage (claims about other actors, or
--                            person-page-only data) -- just nothing
--                            about this specific actor
-- 'not_checked' now only fires when a title genuinely has no
-- title_snapshot_attempts row at all (should not happen once that
-- table is kept in sync, but is a real, checkable fallback rather
-- than assumed away).

DROP VIEW cinemorgue.outcomes;

CREATE VIEW cinemorgue.outcomes AS
WITH event_sources AS (
    SELECT des.event_id,
           string_agg(DISTINCT sp.page_type, ',' ORDER BY sp.page_type) AS source_page_types
    FROM cinemorgue.death_event_sources des
    JOIN cinemorgue.outcome_claims oc ON oc.claim_id = des.claim_id
    JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id
    GROUP BY des.event_id
),
event_rows AS (
    SELECT
        de.nconst, de.tconst, de.character_name,
        CASE
            WHEN de.canonical_outcome = 'dies' THEN 'dies'
            WHEN de.canonical_outcome = 'survives' THEN 'survives'
            ELSE 'ambiguous'
        END AS outcome,
        de.event_scope, de.certainty,
        es.source_page_types,
        'checked'::text AS coverage_state
    FROM cinemorgue.death_events de
    JOIN event_sources es ON es.event_id = de.event_id
),
orphan_claims AS (
    SELECT
        oc.nconst, oc.tconst, oc.character_name,
        CASE
            WHEN oc.manual_verification_status = 'disputed' THEN 'ambiguous'
            WHEN oc.outcome_claimed = 'survives' THEN 'survives'
            WHEN oc.outcome_claimed = 'dies' THEN 'dies'
            ELSE 'ambiguous'
        END AS outcome,
        NULL::text AS event_scope, NULL::text AS certainty,
        sp.page_type AS source_page_types,
        'checked'::text AS coverage_state
    FROM cinemorgue.outcome_claims oc
    JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id
    WHERE NOT EXISTS (SELECT 1 FROM cinemorgue.death_event_sources des WHERE des.claim_id = oc.claim_id)
      AND oc.nconst IS NOT NULL AND oc.tconst IS NOT NULL
),
covered_pairs AS (
    SELECT nconst, tconst FROM event_rows
    UNION
    SELECT nconst, tconst FROM orphan_claims
),
title_has_any_claim AS (
    SELECT DISTINCT tconst FROM cinemorgue.outcome_claims WHERE tconst IS NOT NULL
),
relevant_pairs AS (
    SELECT DISTINCT nconst, tconst FROM core.title_principals WHERE category IN ('actor', 'actress')
),
no_event_rows AS (
    SELECT
        rp.nconst, rp.tconst, NULL::text AS character_name,
        CASE
            WHEN tsa.coverage_state IS NULL OR tsa.coverage_state = 'not_attempted' THEN 'not_checked'
            WHEN tsa.coverage_state = 'source_absent' THEN 'source_absent'
            WHEN tsa.coverage_state = 'candidate_unresolved' THEN 'candidate_unresolved'
            WHEN tsa.coverage_state = 'ambiguous_match' THEN 'ambiguous_match'
            WHEN thac.tconst IS NOT NULL THEN 'no_actor_specific_evidence'
            ELSE 'no_death_information'
        END AS outcome,
        NULL::text AS event_scope, NULL::text AS certainty, NULL::text AS source_page_types,
        COALESCE(tsa.coverage_state, 'not_attempted') AS coverage_state
    FROM relevant_pairs rp
    LEFT JOIN cinemorgue.title_snapshot_attempts tsa ON tsa.tconst = rp.tconst
    LEFT JOIN title_has_any_claim thac ON thac.tconst = rp.tconst
    WHERE NOT EXISTS (SELECT 1 FROM covered_pairs cp WHERE cp.nconst = rp.nconst AND cp.tconst = rp.tconst)
),
unresolved_identity_rows AS (
    SELECT
        NULL::text AS nconst, tm.tconst, um.character_name,
        'unresolved_identity'::text AS outcome,
        NULL::text AS event_scope, NULL::text AS certainty,
        'title'::text AS source_page_types,
        'checked'::text AS coverage_state
    FROM cinemorgue.unresolved_mentions um
    JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
    JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
    WHERE tm.tconst IS NOT NULL
)
SELECT * FROM event_rows
UNION ALL
SELECT * FROM orphan_claims
UNION ALL
SELECT * FROM no_event_rows
UNION ALL
SELECT * FROM unresolved_identity_rows;

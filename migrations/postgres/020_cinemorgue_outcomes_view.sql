-- Film Completion v2 -- migration 020: first-class person/title outcome view
-- person_title_outcomes only ever exposed coverage_state (did we look,
-- and find anything). Real queries -- "Vincent Price films where his
-- character dies", "films Cinemorgue hasn't checked yet" -- need the
-- actual outcome bucketed alongside coverage, with a death/survival
-- claim visible in the SAME place a reviewer already looks, not only
-- in raw outcome_claims or unresolved_mentions.
--
-- Five outcome buckets, kept intentionally coarser than
-- death_depiction/canonical_outcome (those stay on death_events for
-- anyone who needs the full nuance):
--   dies                 canonical_outcome = 'dies'
--   survives              canonical_outcome = 'survives' (covers
--                          feigned/temporary-reversed deaths and any
--                          vision/dream death with an explicit
--                          real-world survival resolution)
--   ambiguous              canonical_outcome IN ('unresolved',
--                          'not_applicable') -- an event exists (a
--                          vision death with no stated real-world fate,
--                          a bare "(ambiguous)" claim, or deleted-scene
--                          material that never aired) but the released
--                          film's stance isn't confidently one of the
--                          two clean states above
--   no_death_information   pair checked (both sides have a matched
--                          Cinemorgue page), no claim exists at all
--   not_checked             pair not checked at all
--
-- unresolved_identity is a separate row TYPE, not a per-pair state:
-- a title-page bullet names an actor Cinemorgue never let us pin to
-- an nconst (cinemorgue.unresolved_mentions). nconst is NULL on these
-- rows on purpose -- that IS the fact being reported. The symmetric
-- case (a person-page claim naming a movie that never resolved to a
-- tconst) is currently only counted, not persisted per-claim, and so
-- isn't represented here yet -- unresolved_mentions is title-page-only
-- by construction (see cinemorgue_reconcile.populate_claims).
--
-- A claim can exist with NO death_event at all, for two different
-- reasons that must not be conflated: (1) a genuine 'survives' claim
-- with no death scene depicted at all (death_depiction IS NULL by
-- design -- see cinemorgue_parse._classify_death_depiction) -- e.g.
-- The Running Man's real Ben Richards -- which is a clean, confident
-- 'survives' fact and must not stay hidden just because it produced
-- no event; (2) an unsplit composite quarantined by
-- cinemorgue_reconcile.populate_claims (manual_verification_status=
-- 'disputed') because splitting failed and no sub-name matched an
-- existing event -- that one is NOT a confident death and must not
-- surface as 'dies' just because outcome_claimed says so; it belongs
-- in 'ambiguous' pending manual review. Both cases have no event, so
-- event_scope/certainty are NULL for these rows -- that granularity
-- only exists once a claim becomes an event.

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
no_event_rows AS (
    SELECT
        pto.nconst, pto.tconst, NULL::text AS character_name,
        CASE WHEN pto.coverage_state = 'no_information' THEN 'no_death_information'
             ELSE 'not_checked' END AS outcome,
        NULL::text AS event_scope, NULL::text AS certainty,
        NULL::text AS source_page_types,
        pto.coverage_state
    FROM cinemorgue.person_title_outcomes pto
    WHERE pto.coverage_state IN ('no_information', 'not_checked')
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
)
SELECT * FROM event_rows
UNION ALL
SELECT * FROM no_event_rows
UNION ALL
SELECT * FROM unresolved_identity_rows
UNION ALL
SELECT * FROM orphan_claims;

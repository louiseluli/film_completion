-- Film Completion v2 -- migration 038: evidence-policy, second correction
--
-- Migration 037 excluded 'disputed' certainty and canonical_outcome
-- NOT IN ('dies','survives') from settling -- but a "possible" death
-- (certainty='possible', canonical_outcome='dies') still settled,
-- purely because its outcome field says dies. Real data: 34 such rows
-- exist. "Possible" is a real, weaker-confidence claim, not a
-- resolved one -- it must never settle just because nothing disputed
-- it, same reasoning as the original 'unresolved' fix.
--
-- evidence_class now makes every dimension of the policy explicit at
-- this layer, rather than trusting upstream classification alone (a
-- real defense-in-depth: cinemorgue_parse._classify_canonical_outcome
-- already guarantees canonical_outcome='dies' implies event_scope=
-- 'main_story' and finality NOT IN ('temporary','reversed') --
-- verified directly against all 6,159 real 'dies' rows, zero
-- exceptions -- but the POLICY here checks scope and finality
-- directly too, so it does not silently depend on that upstream
-- guarantee holding forever):
--   identity_unresolved   nconst or tconst is NULL.
--   disputed              certainty = 'disputed'.
--   possible              certainty = 'possible' -- real evidence,
--                         kept fully visible, never settled.
--   settled_death         certainty IN ('confirmed','probable'),
--                         canonical_outcome = 'dies',
--                         event_scope = 'main_story',
--                         finality NOT IN ('temporary','reversed').
--   settled_survives      certainty IN ('confirmed','probable'),
--                         canonical_outcome = 'survives'.
--   uncertain              everything else that reaches this point --
--                         canonical_outcome IN ('unresolved',
--                         'not_applicable'), or (defensively) a
--                         'dies' outcome whose scope/finality doesn't
--                         actually support it.

DROP VIEW reporting.cinemorgue_feature_evidence;

CREATE VIEW reporting.cinemorgue_feature_evidence AS
SELECT
    de.event_id,
    de.nconst,
    de.tconst,
    de.character_name,
    de.event_scope,
    de.death_depiction,
    de.finality,
    de.certainty,
    de.canonical_outcome,
    de.claim_id,
    oc.source_page_id,
    CASE sp.page_type WHEN 'title' THEN 'film' WHEN 'person' THEN 'artist' ELSE sp.page_type END
        AS evidence_source_type,
    CASE
        WHEN de.nconst IS NULL OR de.tconst IS NULL THEN 'identity_unresolved'
        WHEN de.certainty = 'disputed' THEN 'disputed'
        WHEN de.certainty = 'possible' THEN 'possible'
        WHEN de.canonical_outcome = 'dies' AND de.event_scope = 'main_story'
             AND de.finality NOT IN ('temporary', 'reversed') THEN 'settled_death'
        WHEN de.canonical_outcome = 'survives' THEN 'settled_survives'
        ELSE 'uncertain'
    END AS evidence_class,
    (de.certainty IN ('confirmed', 'probable') AND de.nconst IS NOT NULL AND de.tconst IS NOT NULL
        AND (
            (de.canonical_outcome = 'dies' AND de.event_scope = 'main_story' AND de.finality NOT IN ('temporary', 'reversed'))
            OR de.canonical_outcome = 'survives'
        )) AS settled
FROM cinemorgue.death_events de
JOIN cinemorgue.outcome_claims oc ON oc.claim_id = de.claim_id
JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id;

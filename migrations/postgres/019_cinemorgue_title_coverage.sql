-- Film Completion v2 -- migration 019: title-level Cinemorgue coverage
-- The pilot review flagged that a title with no single focus actor
-- (a multi-cast stress test, a remake/identical-title identity check)
-- had no coverage status of its own -- the report fell back to NULL.
-- Mirrors cinemorgue.person_title_outcomes' coverage_state semantics
-- one level up: "did we resolve a Cinemorgue page for this title at
-- all, and did it have anything on it" -- independent of any one
-- actor pairing.
--
-- identity_unresolved is NOT populated here: title_matches rows with
-- match_status IN ('needs_review','ambiguous','no_match') never carry
-- a real tconst (see cinemorgue_resolve.resolve_title_page), so there
-- is no reliable way to attribute an unresolved PAGE back to a
-- specific KNOWN tconst without guessing. A title simply falls to
-- 'not_checked' until that reverse-candidate tracking exists.
--
-- event_scope widened to add 'deleted_scene' -- The Big Boss's
-- Bruce Lee claim is sourced from footage that was cut from the
-- released film, which is neither the main story nor a vision/
-- flashback/alternate-timeline/time-loop -- it needs its own scope,
-- distinct from (but paired with) death_depiction='deleted_scene_death'.

ALTER TABLE cinemorgue.death_events DROP CONSTRAINT death_events_event_scope_check;
ALTER TABLE cinemorgue.death_events ADD CONSTRAINT death_events_event_scope_check
    CHECK (event_scope IN ('main_story', 'flashback', 'vision', 'alternate_timeline', 'time_loop', 'deleted_scene'));

CREATE VIEW cinemorgue.title_coverage AS
WITH matched_title AS (
    SELECT DISTINCT tconst FROM cinemorgue.title_matches WHERE match_status = 'matched' AND tconst IS NOT NULL
),
has_claim AS (
    SELECT DISTINCT tconst FROM cinemorgue.outcome_claims WHERE tconst IS NOT NULL
)
SELECT t.tconst,
    CASE
        WHEN mt.tconst IS NOT NULL AND hc.tconst IS NOT NULL THEN 'checked'
        WHEN mt.tconst IS NOT NULL THEN 'no_information'
        ELSE 'not_checked'
    END AS coverage_state
FROM core.titles t
LEFT JOIN matched_title mt ON mt.tconst = t.tconst
LEFT JOIN has_claim hc ON hc.tconst = t.tconst;

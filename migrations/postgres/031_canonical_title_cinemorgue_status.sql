-- Film Completion v2 -- migration 031: one canonical Cinemorgue status
--
-- Two different vocabularies had grown up side by side:
--   cinemorgue.title_coverage         checked / not_checked / no_information
--   cinemorgue.title_snapshot_attempts not_attempted / source_absent /
--                                      person_claims_only / candidate_unresolved /
--                                      ambiguous_match / matched_checked /
--                                      processing_incomplete
-- and neither alone answers the actual question a report needs: is
-- this title DONE, does it need a human, or is it still in progress --
-- so reporting.watched_title_completeness_matrix's own "cinemorgue"
-- column ended up mixing states from the first vocabulary while the
-- Cinemorgue coverage detail elsewhere quoted the second. This view
-- replaces both, for REPORTING purposes only -- the underlying
-- pipeline tables are untouched and remain the actual working state
-- Cinemorgue's own resolve/reconcile steps read and write.
--
-- One title can be in exactly one of six states:
--   not_checked                       no attempt has been made yet
--   source_absent                     checked; genuinely no Cinemorgue
--                                     page exists for this title
--   page_matched_no_death_information a title page WAS matched and
--                                     fully processed, and it
--                                     genuinely documents zero deaths
--                                     for anyone -- a real, checked
--                                     absence, not a gap
--   incomplete_unresolved_people      matched but not yet fully
--                                     processed (processing_incomplete),
--                                     OR the title's own page was never
--                                     matched but person-page mentions
--                                     of its cast still exist
--                                     (person_claims_only) -- see the
--                                     note below on what this means for
--                                     actor-level coverage
--   manual_review                     at least one death/survival claim
--                                     for this title is genuinely
--                                     disputed between sources --
--                                     ALWAYS wins over any of the above,
--                                     regardless of how complete
--                                     everything else about the title is
--   complete                          matched, fully processed, has
--                                     recorded claims, and nothing about
--                                     it is disputed
--
-- person_claims_only and title coverage vs. actor coverage: when a
-- title's own Cinemorgue page was never found or never matched, but a
-- cast member's PERSON page mentions that title by name, the person-
-- page mention still produces a real outcome_claims / death_events row
-- for that specific (actor, title) pair -- so actor-level outcome
-- coverage for the actors who happen to be mentioned CAN be populated
-- and can even be fully certain. Title-level coverage cannot reach
-- "complete" from person-page evidence alone, because completeness at
-- the title level means "we checked the title's own page for everyone
-- in it," which person-page-only evidence never establishes -- it only
-- ever tells you about the specific people mentioned.

CREATE VIEW reporting.title_cinemorgue_status AS
SELECT
    tsa.tconst,
    CASE
        WHEN EXISTS (SELECT 1 FROM cinemorgue.death_events de WHERE de.tconst = tsa.tconst AND de.certainty = 'disputed')
            THEN 'manual_review'
        WHEN tsa.coverage_state = 'not_attempted' THEN 'not_checked'
        WHEN tsa.coverage_state = 'source_absent' THEN 'source_absent'
        WHEN tsa.coverage_state = 'matched_checked' AND NOT EXISTS (
            SELECT 1 FROM cinemorgue.outcome_claims oc WHERE oc.tconst = tsa.tconst
        ) THEN 'page_matched_no_death_information'
        WHEN tsa.coverage_state = 'matched_checked' THEN 'complete'
        WHEN tsa.coverage_state IN ('processing_incomplete', 'person_claims_only', 'candidate_unresolved', 'ambiguous_match')
            THEN 'incomplete_unresolved_people'
        ELSE 'incomplete_unresolved_people'
    END AS status
FROM cinemorgue.title_snapshot_attempts tsa;

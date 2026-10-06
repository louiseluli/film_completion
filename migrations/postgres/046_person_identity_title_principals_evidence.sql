-- Film Completion v2 -- migration 046: precise evidence_type for the
-- title_principals-based resolver (pipeline/postgres/
-- cinemorgue_title_principals_resolve.py)
--
-- The existing vocabulary's 'name_candidates_without_knownfor_match'
-- and 'multiple_knownfor_matches' both say "knownfor" in their name,
-- which is specifically about the OTHER (knownForTitles-based)
-- resolver -- reusing them for a title_principals-based "zero matches"
-- outcome would mislabel the evidence. 'resolved_by_other_evidence'
-- (added speculatively in migration 024, unused until now) already
-- fits the title_principals resolver's SUCCESS case exactly;
-- 'manual_review' already fits its ambiguous case (multiple
-- normalized matches among a title's own cast genuinely needs a human
-- to pick). Only the "zero matches among this title's own principals"
-- case has no accurate existing value.
ALTER TABLE cinemorgue.person_identity_candidates DROP CONSTRAINT person_identity_candidates_evidence_type_check;
ALTER TABLE cinemorgue.person_identity_candidates ADD CONSTRAINT person_identity_candidates_evidence_type_check
    CHECK (evidence_type IN (
        'no_name_candidate_in_name_basics', 'name_candidates_without_knownfor_match',
        'unique_knownfor_match', 'multiple_knownfor_matches',
        'resolved_by_other_evidence', 'manual_review',
        'no_match_among_title_principals'
    ));

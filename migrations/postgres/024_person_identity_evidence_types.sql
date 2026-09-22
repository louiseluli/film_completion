-- Film Completion v2 -- migration 024: precise person-identity evidence types
-- 'not_found_in_imdb' conflated two different facts: a name with ZERO
-- candidates anywhere in name.basics (genuinely not in IMDb's person
-- catalog) vs. a name WITH candidates, none of whose knownForTitles
-- happens to include this specific tconst. knownForTitles is only a
-- person's own few most-notable credits, not their full filmography --
-- absence from it is not absence from IMDb.

-- Fully derived/recomputable audit data (rebuilt from a scan of local
-- name.basics on every import run) -- truncating and rebuilding under
-- the new vocabulary is safe, unlike a table with human-authored rows.
TRUNCATE cinemorgue.person_identity_candidates;

ALTER TABLE cinemorgue.person_identity_candidates DROP CONSTRAINT person_identity_candidates_evidence_type_check;
ALTER TABLE cinemorgue.person_identity_candidates ADD CONSTRAINT person_identity_candidates_evidence_type_check
    CHECK (evidence_type IN (
        'no_name_candidate_in_name_basics', 'name_candidates_without_knownfor_match',
        'unique_knownfor_match', 'multiple_knownfor_matches',
        'resolved_by_other_evidence', 'manual_review'
    ));

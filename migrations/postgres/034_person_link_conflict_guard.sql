-- Film Completion v2 -- migration 034: person-page direct-link conflict guard
--
-- The title side already cross-checks a directly-linked tconst's own
-- real title/year against the Cinemorgue page's stated title/year
-- (migration 026, born from the real Hellraiser: Bloodline mislink).
-- The person side had no equivalent check at all: resolve_person_page
-- trusted any embedded IMDb link at confidence 1.0 purely because the
-- nconst existed in core.persons.
--
-- Found the real gap this migration exists for while investigating a
-- reconciliation discrepancy: Cinemorgue's "Brian Sites" page (states
-- "1983 - ") embeds a link to nm1052414 -- which is actually Helen
-- Eigenberg (born 1961), a completely different, unrelated actress.
-- The wrong link had already produced a real misattributed death_event
-- (Brian Sites' "William 'Bill' Anderson" character's death in
-- Terminator 3 recorded under Helen Eigenberg's identity). A birth-year
-- cross-check (_person_birth_year_compatible in cinemorgue_resolve.py)
-- now catches this the same way the title side catches a wrong tconst.

ALTER TABLE cinemorgue.person_matches DROP CONSTRAINT person_matches_match_status_check;
ALTER TABLE cinemorgue.person_matches ADD CONSTRAINT person_matches_match_status_check
    CHECK (match_status IN ('matched', 'no_match', 'ambiguous', 'needs_review', 'source_identity_conflict'));

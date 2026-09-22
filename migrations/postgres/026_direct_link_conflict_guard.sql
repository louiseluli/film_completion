-- Film Completion v2 -- migration 026: direct-IMDb-link conflict guard
-- The Hellraiser defect exposed a general vulnerability: an embedded
-- Cinemorgue IMDb link was trusted at maximum confidence even when the
-- LINKED tconst's own real title/year (per core.titles) plainly
-- contradicted the Cinemorgue page's own title/year. A source-supplied
-- identifier is strong evidence, but not infallible on a community-
-- edited wiki -- it must still be cross-checked against IMDb's own
-- canonical title/year for that id before being trusted outright.

ALTER TABLE cinemorgue.title_matches DROP CONSTRAINT title_matches_match_status_check;
ALTER TABLE cinemorgue.title_matches ADD CONSTRAINT title_matches_match_status_check
    CHECK (match_status IN ('matched', 'no_match', 'ambiguous', 'needs_review', 'source_identity_conflict'));

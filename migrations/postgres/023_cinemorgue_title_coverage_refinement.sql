-- Film Completion v2 -- migration 023: title_page_absent vs person_claims_only
-- vs genuine source_absent
--
-- title_snapshot_attempts' classify_title_attempt only ever checked
-- cinemorgue.title_matches for a direct hit -- but a person-page claim
-- that resolves via resolve_claim_title writes straight to
-- outcome_claims.tconst without ever touching title_matches at all.
-- 141 real titles (Beyond the Forest among them) had genuine, resolved
-- Cinemorgue death claims -- via an actor's OWN person page, with no
-- dedicated title page at all -- and were still being misclassified
-- as if nothing existed, because the classifier's "matched" check was
-- title-page-only.
--
-- Symmetric to cinemorgue.unresolved_mentions (title-page bullets
-- naming an actor that never resolved to an nconst): a person-page
-- claim naming a movie that never resolved to a tconst was previously
-- only counted (person_claims_unresolved_title), not persisted, so it
-- couldn't be searched when classifying a title as source_absent.

CREATE TABLE cinemorgue.unresolved_title_mentions (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_page_id  BIGINT NOT NULL REFERENCES cinemorgue.source_pages(id),
    mentioned_title TEXT NOT NULL,
    mentioned_year  INTEGER,
    character_name  TEXT
);
CREATE INDEX ix_unresolved_title_mentions_page ON cinemorgue.unresolved_title_mentions(source_page_id);

ALTER TABLE cinemorgue.title_snapshot_attempts DROP CONSTRAINT title_snapshot_attempts_coverage_state_check;
ALTER TABLE cinemorgue.title_snapshot_attempts ADD CONSTRAINT title_snapshot_attempts_coverage_state_check
    CHECK (coverage_state IN (
        'not_attempted', 'source_absent', 'person_claims_only', 'candidate_unresolved',
        'ambiguous_match', 'matched_checked', 'processing_incomplete'
    ));

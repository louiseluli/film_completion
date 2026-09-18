-- Film Completion v2 -- migration 021: explicit per-title snapshot-attempt records
-- The old title_coverage view collapsed "we searched the whole
-- snapshot and genuinely found nothing", "a plausible page exists but
-- couldn't be safely linked", and "we never looked" into a single
-- 'not_checked' bucket. With the official dump already fully
-- ingested, these are different facts and must not be conflated.
--
-- One row per watched/current title, six states:
--   not_attempted        no reconciliation attempt was executed for
--                        this title (should be empty once the
--                        population script has run for the whole
--                        cohort -- kept as a real, checkable state
--                        rather than assumed away)
--   source_absent         the whole ingested snapshot was searched (by
--                        primary/original title and every AKA, within
--                        the title's release year) and no candidate
--                        page exists at all
--   candidate_unresolved  exactly one textually-plausible candidate
--                        page exists, but ITS OWN resolution failed
--                        (no_match/needs_review) -- a page than may be
--                        about this film, not safely linked
--   ambiguous_match        multiple distinct candidate pages/tconst
--                        outcomes are textually plausible
--   matched_checked        a page matched this exact tconst and every
--                        actor it names resolved to a known person
--   processing_incomplete  matched, but unresolved actor mentions
--                        remain on that page
--
-- candidate_page_ids keeps the source_pages.id of whatever was found
-- so a human reviewer can go straight to the raw text, per the
-- project's standing rule that every claim/attempt keeps its evidence.

CREATE TABLE cinemorgue.title_snapshot_attempts (
    tconst              TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    coverage_state      TEXT NOT NULL CHECK (coverage_state IN (
        'not_attempted', 'source_absent', 'candidate_unresolved',
        'ambiguous_match', 'matched_checked', 'processing_incomplete'
    )),
    candidate_page_ids  BIGINT[] NOT NULL DEFAULT '{}',
    checked_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

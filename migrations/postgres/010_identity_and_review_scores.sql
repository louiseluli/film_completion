-- Film Completion v2 -- migration 010: personal identity + review scores
-- Two independent corrections from the quality-correction phase:
--   1. personal.users should be identified by a stable internal UUID
--      with an optional display name, not by an email address treated
--      as the primary human-identifying field.
--   2. enrichment needs its own review-score table -- title_review_scores
--      (Wikidata-sourced critic/audience scores) had no destination in
--      the original 8 migrations and was silently skipped in step 13.

ALTER TABLE personal.users
    ADD COLUMN external_id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    ADD COLUMN display_name TEXT,
    ALTER COLUMN email DROP NOT NULL;
-- email was already nullable (no NOT NULL existed) -- ALTER ... DROP NOT NULL
-- is a no-op guard in case that ever changes; email stays optional.

CREATE TABLE enrichment.review_scores (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),
    source_id         TEXT NOT NULL,    -- e.g. Wikidata QID of the review source (Q105584 = Rotten Tomatoes)
    source_name       TEXT,
    raw_score         TEXT NOT NULL,    -- verbatim as provided, e.g. "80%" or "7.1/10"
    normalized_score  REAL,             -- normalized to 0-100 scale
    review_count      INTEGER,
    score_type        TEXT,             -- e.g. Wikidata determination_qid (Tomatometer vs audience score)
    retrieved_at      TIMESTAMPTZ,
    provenance_source  TEXT NOT NULL DEFAULT 'wikidata',
    normalization_method TEXT,          -- e.g. 'percent_direct' | 'x_of_10_scaled' | 'unscaled_unknown_range'
    UNIQUE (tconst, source_id, score_type)
);
CREATE INDEX ix_review_scores_tconst ON enrichment.review_scores(tconst);
-- Deliberately separate from core.ratings (IMDb) and enrichment.tmdb_detail
-- (TMDB vote_average) -- IMDb remains canonical; these are independent
-- enrichment signals, never merged into one blended rating.

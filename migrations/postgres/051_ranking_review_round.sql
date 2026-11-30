-- Film Completion v2 -- migration 051: a pinned, variant-aware blind round (live vs live-minus-decade).
--
--   * ranking_review_items.surfaced_by may now also name 'no_decade' (the live scorer with only the decade component
--     omitted). Existing items ('live', 'content') are unaffected; Reviews 1 and 2 are not touched.
--   * ranking_review_rounds pins, at the moment a round is frozen, everything a later reader needs to trust the
--     comparison: the variant and its fingerprint, the exact feature build, the count and fingerprint of the eligible
--     films, the anchors and the rule that chose them, and the reading rule fixed before any mark existed.
-- Nothing here feeds scoring or any feature build.
ALTER TABLE personal.ranking_review_items DROP CONSTRAINT IF EXISTS ranking_review_items_surfaced_by_check;
ALTER TABLE personal.ranking_review_items
    ADD CONSTRAINT ranking_review_items_surfaced_by_check
    CHECK (surfaced_by <@ ARRAY['live', 'content', 'no_decade']::text[] AND cardinality(surfaced_by) > 0);

CREATE TABLE personal.ranking_review_rounds (
    review_set          TEXT PRIMARY KEY,
    variant_id          TEXT NOT NULL,
    variant_fingerprint TEXT NOT NULL,
    rules_fingerprint   TEXT NOT NULL,
    build_id            TEXT NOT NULL,
    eligible_count      INTEGER NOT NULL,
    eligible_fingerprint TEXT NOT NULL,
    anchors             TEXT[] NOT NULL,
    selection_rule      JSONB NOT NULL,
    reading_rule        JSONB NOT NULL,
    verification        JSONB NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

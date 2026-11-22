-- Film Completion v2 -- migration 050: a frozen blind ranking-review set and the labels a person
-- gives it.
--
-- The point of a blind review is to learn how a person judges titles that two rankings surfaced,
-- WITHOUT knowing which ranking surfaced which. Two tables keep that honest:
--   ranking_review_items   the frozen set: which candidate was shown for which anchor, in what
--                          (shuffled) order, which ranking(s) surfaced it, and the ranks/scores/
--                          reasons as they were when the set was built -- so later data changes
--                          can never rewrite what the reviewer was actually shown. revealed_at
--                          locks an anchor's items against re-labelling once the reasons were seen.
--   ranking_review_labels  append-only labels (the latest per item wins; history is kept).
-- Nothing here feeds scoring or any feature build.
CREATE TABLE personal.ranking_review_items (
    item_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_set       TEXT NOT NULL,
    anchor_tconst    TEXT NOT NULL REFERENCES core.titles(tconst),
    candidate_tconst TEXT NOT NULL REFERENCES core.titles(tconst),
    display_order    INTEGER NOT NULL,
    surfaced_by      TEXT[] NOT NULL CHECK (surfaced_by <@ ARRAY['live', 'content']::text[] AND cardinality(surfaced_by) > 0),
    build_id         TEXT NOT NULL,
    snapshot         JSONB NOT NULL,
    revealed_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (review_set, anchor_tconst, candidate_tconst)
);
CREATE INDEX ix_ranking_review_items_set ON personal.ranking_review_items(review_set, anchor_tconst);

CREATE TABLE personal.ranking_review_labels (
    label_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id    BIGINT NOT NULL REFERENCES personal.ranking_review_items(item_id),
    label      TEXT NOT NULL CHECK (label IN ('good_match', 'maybe', 'poor_match', 'not_sure')),
    note       TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_ranking_review_labels_item ON personal.ranking_review_labels(item_id, label_id);

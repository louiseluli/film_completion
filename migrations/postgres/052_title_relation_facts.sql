-- Film Completion v2 -- migration 052: documented relationships between films (based on / series / fictional world / franchise /
-- production company), each with its source. Feeds only the "Related films" preview -- never scoring or a feature build.
-- A missing row means UNKNOWN, never "unrelated". Applied to isolated experiment copies and the test database only so far.
CREATE TABLE enrichment.title_relation_facts (
    fact_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst         TEXT NOT NULL REFERENCES core.titles(tconst),
    film_qid       TEXT,
    kind           TEXT NOT NULL CHECK (kind IN ('based_on', 'part_of_series', 'follows', 'followed_by', 'fictional_universe',
                       'media_franchise', 'production_company', 'source_part_of_series', 'source_fictional_universe', 'source_author')),
    target_qid     TEXT,
    target_label   TEXT,
    target_classes TEXT[],
    via_qid        TEXT,
    via_label      TEXT,
    source         TEXT NOT NULL,                 -- 'Wikidata' or a named film catalog
    source_url     TEXT,
    note           TEXT,
    retrieved_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_title_relation_facts_tconst ON enrichment.title_relation_facts(tconst);

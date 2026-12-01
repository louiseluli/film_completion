-- Film Completion v2 -- migration 053: how a documented relationship is SHOWN, kept apart from the raw claim.
--   display_type / display_label  a qualified reading of a fact (e.g. Wikidata says "based on Dracula", a cited source says the
--                                 film only uses Stoker's characters -> shown as "uses the same characters"); the raw columns
--                                 (kind, target_*) are never rewritten
--   qualifier_source / _url       who supports the qualified reading
--   kind 'distinct_from'          a documented NON-relationship (same title, different film), so a title collision can be tested
-- Staging/isolated copies and the test database only; production has neither 052 nor 053.
ALTER TABLE enrichment.title_relation_facts
    ADD COLUMN display_type TEXT CHECK (display_type IN ('same_source_work', 'same_series', 'shared_fictional_world',
                                                         'same_franchise', 'uses_same_characters')),
    ADD COLUMN display_label TEXT,
    ADD COLUMN qualifier_source TEXT,
    ADD COLUMN qualifier_url TEXT;
ALTER TABLE enrichment.title_relation_facts DROP CONSTRAINT IF EXISTS title_relation_facts_kind_check;
ALTER TABLE enrichment.title_relation_facts ADD CONSTRAINT title_relation_facts_kind_check
    CHECK (kind IN ('based_on', 'part_of_series', 'follows', 'followed_by', 'fictional_universe', 'media_franchise',
                    'production_company', 'source_part_of_series', 'source_fictional_universe', 'source_author', 'distinct_from'));

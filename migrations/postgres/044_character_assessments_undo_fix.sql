-- Film Completion v2 -- migration 044: fix character_assessments to
-- allow a real undo row
--
-- migration 043 made narrative_role/ending_state NOT NULL, which has
-- no valid value for an 'undo' row (mirroring the exact tension
-- personal.manual_death_observations already solved for outcome/
-- narrative_detail via its own "or action = 'undo'" CHECK). Caught
-- before any real data existed in this brand-new table -- no backfill
-- needed, just the constraint correction.
ALTER TABLE personal.character_assessments ALTER COLUMN narrative_role DROP NOT NULL;
ALTER TABLE personal.character_assessments ALTER COLUMN ending_state DROP NOT NULL;
ALTER TABLE personal.character_assessments ADD CONSTRAINT character_assessments_fields_or_undo
    CHECK ((narrative_role IS NOT NULL AND ending_state IS NOT NULL) OR action = 'undo');

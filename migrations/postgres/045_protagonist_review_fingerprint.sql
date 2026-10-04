-- Film Completion v2 -- migration 045: stale protagonist-set reviews
--
-- Confirmed real bug: a protagonist-set review marked is_complete=True
-- stayed valid forever, even after a NEW character was added or an
-- EXISTING character's assessment was edited afterward -- the review's
-- actual claim ("I looked at the full cast as it stood") silently
-- stopped being true the moment the cast of reviewed assessments
-- changed underneath it. reviewed_fingerprint snapshots exactly which
-- (character_id, current assessment_id) pairs existed at review time;
-- pilot.survival_evidence recomputes the same fingerprint at
-- evaluation time and treats a mismatch as "review is stale," never
-- silently trusting a now-outdated is_complete=True.
ALTER TABLE personal.title_protagonist_set_review
    ADD COLUMN IF NOT EXISTS reviewed_fingerprint JSONB;

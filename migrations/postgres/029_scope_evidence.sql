-- Film Completion v2 -- migration 029: auditable scope classification
-- The sentence-local event_scope fix (cinemorgue_parse._classify_
-- event_scope) can now point to the EXACT sentence that justified a
-- non-main_story scope, instead of leaving "vision"/"flashback"/etc.
-- as an unexplained label. Persisting it lets a reviewer (or a future
-- UI) see precisely which text produced the classification.

ALTER TABLE cinemorgue.death_events ADD COLUMN scope_evidence TEXT;

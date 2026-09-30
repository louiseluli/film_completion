-- Film Completion v2 -- migration 032: fabricated/illusory death depiction
--
-- Found while auditing the 55 disputed events for W2 remediation: The
-- Craft (1996)'s "Mr. Bailey" claim reads "...this turns out to be an
-- illusion that the other girls have created in order to draw out
-- [a target] ... since it's a hoax" -- OTHER characters staged a fake
-- death report; Bailey was never depicted dying and almost certainly
-- didn't die. This is a real, distinct case from feigned_death (where
-- the character themselves fakes their OWN death, with their own
-- agency) -- and it was previously misclassified as permanent_death,
-- the plain default for "outcome=dies, no other signal fired."
--
-- Extending the check constraint rather than overloading feigned_death
-- keeps the two genuinely different mechanisms distinguishable in the
-- data, matching this schema's existing practice (see 018's original
-- split of apparent/feigned/dream-or-vision/deleted-scene).
--
-- Only this one category is added here, evidence-first: a scan of all
-- 55 currently-disputed events for "simulation"/"imaginary identity"/
-- other manifestation language found zero real occurrences in this
-- watched cohort (one other hit, The Matrix's Agent Smith, describes a
-- real, permanent death WITHIN this specific film -- his return is in
-- a separate title, The Matrix Reloaded, tracked under its own tconst
-- -- so it was not a misclassification). Categories with no supporting
-- evidence are not added speculatively.

ALTER TABLE cinemorgue.death_events DROP CONSTRAINT death_events_death_depiction_check;
ALTER TABLE cinemorgue.death_events ADD CONSTRAINT death_events_death_depiction_check
    CHECK (death_depiction = ANY (ARRAY[
        'permanent_death', 'apparent_death', 'feigned_death', 'dream_or_vision_death',
        'deleted_scene_death', 'temporary_or_reversed_death', 'fabricated_or_illusory_death',
        'ambiguous_event'
    ]));

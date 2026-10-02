-- Film Completion v2 -- migration 040: fix manual observation FK for
-- reconciliation re-runs
--
-- Real bug, caught by reasoning through "preservation across provider
-- refreshes": personal.manual_death_observations.resolves_unresolved_
-- mention_id referenced cinemorgue.unresolved_mentions(id) with the
-- default ON DELETE NO ACTION. cinemorgue_reconcile.
-- populate_title_page_claims_for_titles (and the unscoped
-- populate_claims) both DELETE and recompute unresolved_mentions rows
-- for a title every time they re-run -- once any manual observation
-- referenced one of those rows, that DELETE would be REJECTED with a
-- foreign key violation, breaking reconciliation for that title
-- entirely. A human-entered identity correction must never be able to
-- block the automated pipeline from re-processing the title it's
-- attached to.
--
-- Fixed to ON DELETE SET NULL: if the underlying mention is cleared by
-- a reconciliation re-run (e.g. because the actor was resolved
-- automatically in the meantime), the observation's link to that
-- specific mention is cleared, but the observation itself -- the
-- actual human-asserted outcome/character/note -- is never touched,
-- confirmed by "always nconst or unresolved_actor_name" guaranteeing
-- there is other identifying content.
ALTER TABLE personal.manual_death_observations
    DROP CONSTRAINT manual_death_observations_resolves_unresolved_mention_id_fkey;
ALTER TABLE personal.manual_death_observations
    ADD CONSTRAINT manual_death_observations_resolves_unresolved_mention_id_fkey
    FOREIGN KEY (resolves_unresolved_mention_id) REFERENCES cinemorgue.unresolved_mentions(id)
    ON DELETE SET NULL;

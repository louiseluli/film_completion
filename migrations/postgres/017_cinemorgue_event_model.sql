-- Film Completion v2 -- migration 017: Cinemorgue event model corrections
-- Three real gaps found while validating against the Speak No Evil /
-- James McAvoy example:
--   1. resolve_title_page had a copy-paste bug -- the embedded-IMDb-
--      link branch stored match_method='title_year_exact' (the WEAKER
--      method's name) instead of a distinct value. Adds
--      'imdb_link_direct' as the correct, higher-priority method.
--   2. death_events described only evidence coverage, not the event
--      itself -- "turned to stone and restored" and a permanent death
--      were indistinguishable. Adds finality/appearance_status/medium/
--      event_scope/method_normalized/method_raw, renames visibility
--      to presentation (adds 'archival'), and widens certainty to a
--      real confidence scale (confirmed/probable/possible/disputed)
--      instead of the narrower stated/implied/disputed.
--   3. Actor-page and title-page claims about the SAME death produced
--      TWO separate events instead of one reconciled event with two
--      sources. death_event_sources is the join table that fixes this;
--      death_events.claim_id becomes nullable/deprecated in favor of it
--      (kept for now so nothing existing breaks, removed once nothing
--      reads it directly).
-- resolved_state (personal.person_title_outcomes) is UNCHANGED by this
-- migration -- it stays the coverage/reconciliation state; event
-- semantics live entirely in death_events, deliberately not overloaded
-- into resolved_state.

ALTER TABLE cinemorgue.title_matches DROP CONSTRAINT title_matches_match_method_check;
ALTER TABLE cinemorgue.title_matches ADD CONSTRAINT title_matches_match_method_check
    CHECK (match_method IN ('imdb_link_direct', 'title_year_exact', 'aka_title_year', 'cast_overlap', 'manual'));

ALTER TABLE cinemorgue.death_events RENAME COLUMN visibility TO presentation;
ALTER TABLE cinemorgue.death_events DROP CONSTRAINT death_events_visibility_check;
ALTER TABLE cinemorgue.death_events ADD CONSTRAINT death_events_presentation_check
    CHECK (presentation IN ('on_screen', 'off_screen', 'mentioned', 'archival'));

-- widen certainty vocabulary -- migrate old values before the new
-- constraint would reject them (this snapshot's data is being fully
-- reprocessed right after this migration anyway, but the ALTER itself
-- must not fail against whatever's currently stored).
ALTER TABLE cinemorgue.death_events DROP CONSTRAINT death_events_certainty_check;
UPDATE cinemorgue.death_events SET certainty = 'confirmed' WHERE certainty = 'stated';
UPDATE cinemorgue.death_events SET certainty = 'probable' WHERE certainty = 'implied';
ALTER TABLE cinemorgue.death_events ALTER COLUMN certainty SET DEFAULT 'confirmed';
ALTER TABLE cinemorgue.death_events ADD CONSTRAINT death_events_certainty_check
    CHECK (certainty IN ('confirmed', 'probable', 'possible', 'disputed'));

ALTER TABLE cinemorgue.death_events ADD COLUMN finality TEXT
    CHECK (finality IN ('permanent', 'temporary', 'reversed', 'retconned', 'unknown')) DEFAULT 'unknown';
ALTER TABLE cinemorgue.death_events ADD COLUMN appearance_status TEXT
    CHECK (appearance_status IN ('credited', 'uncredited', 'voice', 'archive', 'character_referenced_only'));
ALTER TABLE cinemorgue.death_events ADD COLUMN medium TEXT
    CHECK (medium IN ('film', 'television_episode', 'television_series', 'video_game')) DEFAULT 'film';
ALTER TABLE cinemorgue.death_events ADD COLUMN event_scope TEXT
    CHECK (event_scope IN ('main_story', 'flashback', 'vision', 'alternate_timeline', 'time_loop')) DEFAULT 'main_story';
ALTER TABLE cinemorgue.death_events ADD COLUMN method_raw TEXT;
ALTER TABLE cinemorgue.death_events ADD COLUMN method_normalized TEXT;

-- One reconciled event can now be backed by more than one claim (an
-- actor-page claim AND a title-page claim about the same death).
-- death_events.claim_id stays for now (nothing currently requires
-- dropping it) but new code should read/write sources through this
-- table, not that single FK.
CREATE TABLE cinemorgue.death_event_sources (
    event_id BIGINT NOT NULL REFERENCES cinemorgue.death_events(event_id),
    claim_id BIGINT NOT NULL REFERENCES cinemorgue.outcome_claims(claim_id),
    PRIMARY KEY (event_id, claim_id)
);
-- backfill: every existing event's original single claim becomes its
-- first source, so nothing already computed is silently orphaned.
INSERT INTO cinemorgue.death_event_sources (event_id, claim_id)
    SELECT event_id, claim_id FROM cinemorgue.death_events WHERE claim_id IS NOT NULL;

-- Cinemorgue's own wiki categories, kept structurally separate from
-- IMDb genres/professions (core.title_genres_imdb, core.
-- person_professions) -- descriptive/thematic metadata about a
-- Cinemorgue PAGE, never a substitute for canonical IMDb fields.
CREATE TABLE cinemorgue.page_categories (
    source_page_id BIGINT NOT NULL REFERENCES cinemorgue.source_pages(id),
    category       TEXT NOT NULL,
    PRIMARY KEY (source_page_id, category)
);
CREATE INDEX ix_page_categories_category ON cinemorgue.page_categories(category);

-- Film Completion v2 -- migration 039: manual death/survival observations
--
-- Human-entered evidence about a character's fate, kept entirely
-- separate from imported Cinemorgue data (cinemorgue.*) and from
-- personal.watch_reactions (a qualitative reaction to the FILM, never
-- a fact about what happens in it). Append-only: an edit is a NEW row
-- superseding the previous one, an undo is a new row with
-- action='undo' -- the original row is never modified or deleted, so
-- every past state stays recoverable.
--
-- Either nconst (a real, already-known IMDb identity, picked via
-- search -- never manufactured from free text) or unresolved_actor_name
-- (saved for review, exactly as the person was referred to) must be
-- set, except for an 'undo' row, which only needs to point at what
-- it's undoing via supersedes_observation_id.
--
-- resolves_unresolved_mention_id optionally links this observation to
-- a specific cinemorgue.unresolved_mentions row it identifies -- a
-- human-asserted identity note displayed alongside that mention, never
-- written back into cinemorgue.* and never promoted into an actual
-- outcome_claims/death_events row automatically. One manually
-- identified actor does not make the film's own source-processing
-- coverage complete; that stays a wholly separate concept.
CREATE TABLE personal.manual_death_observations (
    observation_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id                 BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst                  TEXT NOT NULL REFERENCES core.titles(tconst),
    nconst                  TEXT REFERENCES core.persons(nconst),
    unresolved_actor_name   TEXT,
    character_name          TEXT,
    outcome                 TEXT CHECK (outcome IN ('dies', 'survives', 'unclear')),
    narrative_detail        TEXT CHECK (narrative_detail IN ('dream', 'apparent_death', 'reversal', 'alternate_timeline')),
    note                    TEXT,
    scene_timestamp         TEXT,
    source_link             TEXT,
    action                  TEXT NOT NULL DEFAULT 'create' CHECK (action IN ('create', 'edit', 'undo')),
    resolves_unresolved_mention_id BIGINT REFERENCES cinemorgue.unresolved_mentions(id),
    supersedes_observation_id BIGINT REFERENCES personal.manual_death_observations(observation_id),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (nconst IS NOT NULL OR unresolved_actor_name IS NOT NULL OR action = 'undo')
);
CREATE INDEX ix_manual_death_obs_title ON personal.manual_death_observations(tconst);
CREATE INDEX ix_manual_death_obs_person ON personal.manual_death_observations(nconst);
CREATE INDEX ix_manual_death_obs_supersedes ON personal.manual_death_observations(supersedes_observation_id);

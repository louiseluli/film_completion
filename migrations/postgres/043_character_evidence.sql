-- Film Completion v2 -- migration 043: character-level narrative/
-- ending evidence (checkpoint C1)
--
-- A new, separate evidence layer -- entirely distinct from
-- personal.watch_reactions (a qualitative reaction to the FILM, never
-- a fact about what happens in it), personal.manual_death_observations
-- (an existing, untouched, append-only per-(title,actor) outcome note
-- with no stable character identity), and cinemorgue.* (imported
-- third-party death data). None of those three give a character a
-- stable identifier that portrayals and assessments can be attached
-- to, or distinguish "we have not reviewed every protagonist yet"
-- from "we reviewed one protagonist and they survive."
--
-- Four tables:
--   personal.characters              one stable row per character IN
--                                     ONE FILM (character identity is
--                                     never shared across films, even
--                                     for a recast/franchise role --
--                                     each film's version is its own
--                                     row; a future cross-film link is
--                                     a separate, not-yet-built concept)
--   personal.character_portrayals    many-to-many: a character can be
--                                     portrayed by more than one actor
--                                     (recast, young/old, flashback),
--                                     and one actor can portray more
--                                     than one character (dual roles)
--   personal.character_assessments   append-only (same create/edit/
--                                     undo pattern as
--                                     manual_death_observations):
--                                     narrative_role, ending_state,
--                                     evidence, source, review_status
--   personal.title_protagonist_set_review   one row per title: has the
--                                     FULL SET of protagonists been
--                                     reviewed, not just whether any
--                                     one protagonist has been
--                                     assessed. Identifying a single
--                                     protagonist proves nothing about
--                                     whether others were missed.

CREATE TABLE personal.characters (
    character_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst       TEXT NOT NULL REFERENCES core.titles(tconst),
    name         TEXT NOT NULL,
    note         TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_characters_tconst ON personal.characters(tconst);

-- Actor identity and character identity are deliberately two different
-- primary keys joined here, never conflated: character_id identifies
-- the role, nconst (or unresolved_actor_name, mirroring
-- manual_death_observations' own pattern for an actor not yet
-- resolved to a real IMDb identity) identifies who played it.
CREATE TABLE personal.character_portrayals (
    portrayal_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    character_id          BIGINT NOT NULL REFERENCES personal.characters(character_id),
    nconst                TEXT REFERENCES core.persons(nconst),
    unresolved_actor_name TEXT,
    note                  TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (nconst IS NOT NULL OR unresolved_actor_name IS NOT NULL)
);
CREATE INDEX ix_portrayals_character ON personal.character_portrayals(character_id);
CREATE INDEX ix_portrayals_person ON personal.character_portrayals(nconst);

CREATE TABLE personal.character_assessments (
    assessment_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    character_id             BIGINT NOT NULL REFERENCES personal.characters(character_id),
    narrative_role           TEXT NOT NULL CHECK (narrative_role IN ('protagonist', 'supporting', 'unresolved')),
    ending_state             TEXT NOT NULL CHECK (ending_state IN ('alive', 'dead', 'unclear', 'not_reviewed')),
    evidence                 TEXT,
    source                   TEXT,
    review_status            TEXT NOT NULL DEFAULT 'unreviewed' CHECK (review_status IN ('unreviewed', 'reviewed', 'disputed')),
    action                   TEXT NOT NULL DEFAULT 'create' CHECK (action IN ('create', 'edit', 'undo')),
    supersedes_assessment_id BIGINT REFERENCES personal.character_assessments(assessment_id),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_assessments_character ON personal.character_assessments(character_id);
CREATE INDEX ix_assessments_supersedes ON personal.character_assessments(supersedes_assessment_id);

CREATE TABLE personal.title_protagonist_set_review (
    tconst      TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    is_complete BOOLEAN NOT NULL DEFAULT FALSE,
    note        TEXT,
    reviewed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

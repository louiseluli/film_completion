-- Film Completion v2 -- migration 047: durable, human-reviewed identity
-- corrections for Cinemorgue unresolved actor mentions
--
-- cinemorgue.person_identity_candidates is an explicitly recomputable
-- CACHE (migration 024's own comment: "rebuilt from a scan of local
-- name.basics on every import run... truncating and rebuilding... is
-- safe") -- a future automated resolver rerun can legitimately
-- overwrite any row in it. A HUMAN's confirmed judgment must never be
-- at risk of being silently overwritten that way, so it lives here
-- instead, append-only with the same create/edit/undo revision
-- pattern as personal.manual_death_observations and
-- personal.character_assessments -- entirely separate from both of
-- those (this is about WHO an actor IS, never a death/survival fact
-- or a personal reaction).
CREATE TABLE personal.identity_corrections (
    correction_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mentioned_name    TEXT NOT NULL,
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),
    resolution        TEXT NOT NULL CHECK (resolution IN ('confirmed', 'left_unresolved')),
    nconst            TEXT REFERENCES core.persons(nconst),
    note              TEXT,
    action            TEXT NOT NULL DEFAULT 'create' CHECK (action IN ('create', 'edit', 'undo')),
    supersedes_correction_id BIGINT REFERENCES personal.identity_corrections(correction_id),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((resolution = 'confirmed' AND nconst IS NOT NULL) OR resolution = 'left_unresolved' OR action = 'undo')
);
CREATE INDEX ix_identity_corrections_pair ON personal.identity_corrections(mentioned_name, tconst);
CREATE INDEX ix_identity_corrections_supersedes ON personal.identity_corrections(supersedes_correction_id);

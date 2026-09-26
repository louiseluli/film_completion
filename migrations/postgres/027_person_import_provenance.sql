-- Film Completion v2 -- migration 027: immutable person-import provenance
-- core.persons.snapshot_id gets silently overwritten on any rerun of
-- the cohort import (upsert semantics: snapshot_id=EXCLUDED.snapshot_id)
-- -- it answers "what snapshot last TOUCHED this row", not "how/when
-- was this person first added and on what evidence". That made
-- "1,850 persons with no principal credit" a real, honest POPULATION
-- description but not an exact, durable "imported by this operation"
-- count -- the signal that distinguishes them (no title_principals/
-- title_crew_members row) is real but indirect.
--
-- One immutable row per nconst that entered core.persons via
-- non-principal evidence (never via the ordinary cohort
-- title.principals/title.crew import, which doesn't need this record
-- at all -- those people are already traceable via title_principals
-- itself). Insert-once: first_imported_at is set on first insert and
-- never updated; last_confirmed_at DOES update on every reconciliation
-- pass that re-confirms the same evidence still holds, so a later
-- pass can distinguish "still true" from "asserted once, long ago,
-- never re-checked".

CREATE TABLE cinemorgue.person_import_provenance (
    nconst              TEXT PRIMARY KEY REFERENCES core.persons(nconst),
    import_source       TEXT NOT NULL,      -- e.g. 'name_basics_known_for_titles'
    source_snapshot     TEXT NOT NULL,      -- the IMDb dump date/id the evidence came from
    evidence_type       TEXT NOT NULL,      -- mirrors cinemorgue.person_identity_candidates.evidence_type
    evidence_tconst     TEXT REFERENCES core.titles(tconst),  -- the title whose knownForTitles justified this import
    evidence_mentioned_name TEXT NOT NULL,  -- the Cinemorgue-side name that triggered the import
    importer_version    TEXT NOT NULL,      -- names the code path, e.g. 'cinemorgue_person_import.v1'
    first_imported_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_confirmed_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_person_import_provenance_tconst ON cinemorgue.person_import_provenance(evidence_tconst);

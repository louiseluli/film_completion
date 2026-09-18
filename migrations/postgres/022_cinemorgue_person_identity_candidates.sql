-- Film Completion v2 -- migration 022: expand the IMDb-canonical person
-- dimension to cover Cinemorgue-referenced secondary cast
--
-- core.persons was already unconditionally populated from EVERY
-- title.principals/title.crew row for the 2,358 watched titles (no
-- category or billing filter) -- but IMDb's own title.principals
-- dataset itself averages only ~10 actor/actress rows per title. A
-- Cinemorgue death list often names 15-40 characters per film, so most
-- "unresolved" mentions were never a cohort-scoping choice; they were
-- never in title.principals at all, for any title. This is a real
-- IMDb-dataset ceiling, not a decision this project made.
--
-- The fix widens the source, not the scope: name.basics.tsv (the full
-- ~13M-person official IMDb catalog) carries a knownForTitles field
-- (that person's own top ~4 most notable credits). When a Cinemorgue-
-- mentioned name has EXACTLY ONE name.basics candidate whose own
-- knownForTitles includes the specific tconst in question, that's
-- real, title-specific IMDb evidence -- not a guess from the name
-- alone, and not an expansion of the TITLE cohort (core.titles is
-- untouched; only core.persons grows, and only for names Cinemorgue
-- already named in connection with a watched title).
--
-- One row per (mentioned_name, tconst) pair searched, whether resolved
-- or not -- a full audit trail: resolved / still-ambiguous (multiple
-- knownForTitles hits) / genuinely absent from IMDb's own name.basics
-- (zero hits) are three different facts.

CREATE TABLE cinemorgue.person_identity_candidates (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mentioned_name   TEXT NOT NULL,
    tconst           TEXT NOT NULL REFERENCES core.titles(tconst),
    candidate_nconst TEXT REFERENCES core.persons(nconst),
    candidate_count  INTEGER NOT NULL,
    evidence_type    TEXT NOT NULL CHECK (evidence_type IN ('known_for_titles', 'ambiguous', 'not_found_in_imdb')),
    resolved         BOOLEAN NOT NULL,
    checked_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (mentioned_name, tconst)
);
CREATE INDEX ix_person_identity_candidates_tconst ON cinemorgue.person_identity_candidates(tconst);

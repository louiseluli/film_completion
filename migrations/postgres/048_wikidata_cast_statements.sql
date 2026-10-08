-- Film Completion v2 -- migration 048: persisted Wikidata cast-member
-- (P161) evidence
--
-- The identity-review workflow's Wikidata cast-resolution method
-- (confirmed real: resolved 30 Cinemorgue mentions across the
-- watched-first manifest that full-catalog name search alone could
-- not) previously ran as a one-off script whose SPARQL responses were
-- saved to scratchpad JSON and deleted afterward -- the only
-- surviving evidence was free-text inside personal.identity_corrections
-- notes, which is not queryable, not re-checkable, and (a real,
-- confirmed gap) some of those notes overstated what IMDb name.basics
-- catalog membership proves: it validates a PERSON's identity, never
-- their membership in a specific film -- only the Wikidata P161
-- statement itself is evidence of that.
--
-- This table is the durable, structured record of what Wikidata
-- actually said, persisted BEFORE any resolution decision is made on
-- top of it -- an identity_corrections row may reference evidence
-- here, but this table's own rows are never deleted or overwritten
-- when a mention gets resolved; the same film can be re-queried later
-- (a new retrieved_at, never backdated to look like the original
-- fetch) without losing what was already on record.
CREATE TABLE enrichment.wikidata_cast_statements (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),
    film_qid          TEXT NOT NULL,
    cast_statement_id TEXT,              -- the wikibase statement node URI for this P161 claim, when the query captured it
    person_qid        TEXT NOT NULL,
    person_label      TEXT,
    nconst            TEXT,              -- P345 (IMDb ID) value on the person's own Wikidata item, if present -- nullable, not every cast member has one
    character_qid     TEXT,
    character_label   TEXT,              -- P453 (character role) qualifier, if present
    statement_rank    TEXT,              -- 'preferred' | 'normal' | 'deprecated', parsed from wikibase:rank
    retrieved_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    query_label       TEXT NOT NULL,     -- names the batch/manifest this fetch was run for, e.g. 'watched_first_batch5'
    raw_binding       JSONB NOT NULL     -- the literal SPARQL result binding for this row -- the actual source response, not a paraphrase
);
CREATE INDEX ix_wikidata_cast_statements_tconst ON enrichment.wikidata_cast_statements(tconst);
CREATE INDEX ix_wikidata_cast_statements_nconst ON enrichment.wikidata_cast_statements(nconst);
CREATE INDEX ix_wikidata_cast_statements_person_qid ON enrichment.wikidata_cast_statements(person_qid);
-- Deliberately no uniqueness constraint on (tconst, person_qid): a
-- rerun legitimately inserts a new row with a new retrieved_at rather
-- than overwriting the prior fetch -- this table is an append-only
-- evidence log, not a cache keyed by current truth.

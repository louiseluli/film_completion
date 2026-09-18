-- Film Completion v2 -- PostgreSQL migration 001
-- Schemas and least-privilege role grants. Run as film_completion_admin.

CREATE SCHEMA IF NOT EXISTS core;        -- canonical IMDb titles, people, relationships
CREATE SCHEMA IF NOT EXISTS personal;    -- watched, ownership, lists, tags, watch events
CREATE SCHEMA IF NOT EXISTS enrichment;  -- provider-specific facts (TMDB/Wikidata/OMDb/DDD/Cinemorgue)
CREATE SCHEMA IF NOT EXISTS provenance;  -- snapshots, ingestion runs, payloads, crosswalks, conflicts
CREATE SCHEMA IF NOT EXISTS features;    -- normalized feature components and embeddings
CREATE SCHEMA IF NOT EXISTS evaluation;  -- recommendation experiments, candidate pools, human judgments
CREATE SCHEMA IF NOT EXISTS reporting;   -- completion/coverage views

-- Nothing lives in public. Revoke its default create/usage from PUBLIC
-- so this stays a deliberate, not accidental, design choice.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

GRANT USAGE ON SCHEMA core, personal, enrichment, provenance, features, evaluation, reporting
    TO film_completion_app;

-- Least privilege: the app role gets DML on tables, never DDL, never
-- ownership. Ownership/migrations stay with film_completion_admin.
ALTER DEFAULT PRIVILEGES IN SCHEMA core, personal, enrichment, provenance, features, evaluation, reporting
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO film_completion_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA core, personal, enrichment, provenance, features, evaluation, reporting
    GRANT USAGE, SELECT ON SEQUENCES TO film_completion_app;

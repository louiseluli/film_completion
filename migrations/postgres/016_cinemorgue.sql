-- Film Completion v2 -- migration 016: Cinemorgue pipeline
-- A relationship between a person, a role, and a title -- never one
-- field attached to a movie. Modeled as four layers: immutable raw
-- pages, IMDb identity resolution (both directions, kept separate),
-- individual claims with their original evidence, and a derived
-- resolved-outcome view with an explicit seven-state model where
-- absence is never interpreted as survival.

CREATE SCHEMA cinemorgue;
GRANT USAGE ON SCHEMA cinemorgue TO film_completion_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA cinemorgue GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO film_completion_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA cinemorgue GRANT USAGE, SELECT ON SEQUENCES TO film_completion_app;

-- ── Raw source layer ──────────────────────────────────────
-- Immutable once written: a parser rewrite reprocesses these rows
-- without re-downloading anything.

CREATE TABLE cinemorgue.source_snapshots (
    snapshot_id     TEXT PRIMARY KEY,      -- e.g. '2026-05-04'
    dump_filename   TEXT NOT NULL,
    dump_sha256     TEXT NOT NULL,
    retrieval_url   TEXT NOT NULL,         -- the exact URL fetched -- an official Fandom
                                            -- dump endpoint, never a scraped page
    retrieval_method TEXT NOT NULL DEFAULT 'fandom_xml_dump',
    parser_version  TEXT,                  -- set once parsing for this snapshot completes
    import_status   TEXT NOT NULL DEFAULT 'running'
                      CHECK (import_status IN ('running', 'complete', 'partial', 'failed')),
    downloaded_at   TIMESTAMPTZ NOT NULL,
    page_count      INTEGER
);

CREATE TABLE cinemorgue.source_pages (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id     TEXT NOT NULL REFERENCES cinemorgue.source_snapshots(snapshot_id),
    cinemorgue_page_id TEXT NOT NULL,      -- MediaWiki <id> -- stable across revisions
    page_title      TEXT NOT NULL,
    page_type       TEXT NOT NULL CHECK (page_type IN ('person', 'title', 'category', 'unknown')),
    namespace       INTEGER NOT NULL,
    revision_id     TEXT,
    revision_timestamp TIMESTAMPTZ,
    raw_wikitext    TEXT,
    content_sha256  TEXT,
    UNIQUE (snapshot_id, cinemorgue_page_id)
);
CREATE INDEX ix_source_pages_snapshot ON cinemorgue.source_pages(snapshot_id);
CREATE INDEX ix_source_pages_type ON cinemorgue.source_pages(page_type);
CREATE INDEX ix_source_pages_title ON cinemorgue.source_pages(page_title);

-- ── IMDb identity layer ───────────────────────────────────
-- IMDb stays canonical -- these tables record how confident a link
-- is, never let a Cinemorgue name/title replace an IMDb one.

CREATE TABLE cinemorgue.person_matches (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_page_id  BIGINT NOT NULL REFERENCES cinemorgue.source_pages(id),
    nconst          TEXT REFERENCES core.persons(nconst),
    match_status    TEXT NOT NULL CHECK (match_status IN ('matched', 'no_match', 'ambiguous', 'needs_review')),
    match_method    TEXT NOT NULL CHECK (match_method IN ('embedded_imdb_link', 'name_exact', 'name_fuzzy', 'manual')),
    confidence      REAL,
    evidence        TEXT,                  -- e.g. the raw imdb.com/name/nmXXXXXXX/ URL found on the page
    review_status   TEXT NOT NULL DEFAULT 'unreviewed' CHECK (review_status IN ('unreviewed', 'confirmed', 'rejected')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_person_matches_page ON cinemorgue.person_matches(source_page_id);
CREATE INDEX ix_person_matches_nconst ON cinemorgue.person_matches(nconst);

CREATE TABLE cinemorgue.title_matches (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_page_id  BIGINT NOT NULL REFERENCES cinemorgue.source_pages(id),
    tconst          TEXT REFERENCES core.titles(tconst),
    match_status    TEXT NOT NULL CHECK (match_status IN ('matched', 'no_match', 'ambiguous', 'needs_review')),
    normalized_title TEXT,
    normalized_year  INTEGER,
    match_method    TEXT NOT NULL CHECK (match_method IN ('title_year_exact', 'aka_title_year', 'cast_overlap', 'manual')),
    confidence      REAL,
    alternative_title_evidence TEXT,
    cast_overlap_evidence      TEXT,
    review_status   TEXT NOT NULL DEFAULT 'unreviewed' CHECK (review_status IN ('unreviewed', 'confirmed', 'rejected')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_title_matches_page ON cinemorgue.title_matches(source_page_id);
CREATE INDEX ix_title_matches_tconst ON cinemorgue.title_matches(tconst);

-- ── Claim and event layer ─────────────────────────────────
-- One claim per bullet-point-like statement found on a page, kept
-- with its original text. Multiple claims about the same
-- (nconst, tconst) pair from different pages (actor page vs title
-- page) are expected and reconciled at the view layer, not merged here.

CREATE TABLE cinemorgue.outcome_claims (
    claim_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_page_id  BIGINT NOT NULL REFERENCES cinemorgue.source_pages(id),
    nconst          TEXT REFERENCES core.persons(nconst),
    tconst          TEXT REFERENCES core.titles(tconst),
    character_name  TEXT,
    outcome_claimed TEXT NOT NULL CHECK (outcome_claimed IN ('dies', 'survives', 'unclear')),
    original_text_excerpt TEXT NOT NULL,
    parser_confidence REAL,
    manual_verification_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (manual_verification_status IN ('unverified', 'verified', 'disputed')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_outcome_claims_person_title ON cinemorgue.outcome_claims(nconst, tconst);
CREATE INDEX ix_outcome_claims_page ON cinemorgue.outcome_claims(source_page_id);

CREATE TABLE cinemorgue.death_events (
    event_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    claim_id        BIGINT NOT NULL REFERENCES cinemorgue.outcome_claims(claim_id),
    nconst          TEXT REFERENCES core.persons(nconst),
    tconst          TEXT REFERENCES core.titles(tconst),
    character_name  TEXT,
    event_sequence  INTEGER NOT NULL DEFAULT 1,   -- supports >1 death for the same character
                                                   -- (clones/time loops/anthology segments)
    death_description TEXT,
    normalized_method  TEXT,                       -- e.g. 'shot', 'drowned', 'burned' -- best-effort
    visibility      TEXT CHECK (visibility IN ('on_screen', 'off_screen', 'mentioned', 'unclear')),
    certainty       TEXT NOT NULL DEFAULT 'stated' CHECK (certainty IN ('stated', 'implied', 'disputed')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_death_events_person_title ON cinemorgue.death_events(nconst, tconst);
CREATE INDEX ix_death_events_claim ON cinemorgue.death_events(claim_id);

-- ── Resolved outcome view ─────────────────────────────────
-- One searchable state per (nconst, tconst). Every state is a
-- distinct, explicit classification -- 'not_checked' and
-- 'no_death_information' are never collapsed into each other, and
-- neither is ever read as "no death" the way an empty PIVOT would be.
CREATE VIEW cinemorgue.person_title_outcomes AS
WITH claim_summary AS (
    SELECT
        oc.nconst, oc.tconst,
        bool_or(oc.outcome_claimed = 'dies' AND sp_actor.page_type = 'person') AS actor_page_claims_death,
        bool_or(oc.outcome_claimed = 'dies' AND sp_title.page_type = 'title') AS title_page_claims_death,
        bool_or(oc.outcome_claimed = 'survives') AS any_claims_survival,
        bool_or(oc.outcome_claimed = 'unclear') AS any_claims_unclear,
        count(*) FILTER (WHERE pm.match_status != 'matched' OR tm.match_status != 'matched') AS unresolved_identity_claims,
        count(*) AS total_claims
    FROM cinemorgue.outcome_claims oc
    JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id
    LEFT JOIN cinemorgue.source_pages sp_actor ON sp_actor.id = oc.source_page_id AND sp_actor.page_type = 'person'
    LEFT JOIN cinemorgue.source_pages sp_title ON sp_title.id = oc.source_page_id AND sp_title.page_type = 'title'
    LEFT JOIN cinemorgue.person_matches pm ON pm.source_page_id = oc.source_page_id
    LEFT JOIN cinemorgue.title_matches tm ON tm.source_page_id = oc.source_page_id
    WHERE oc.nconst IS NOT NULL AND oc.tconst IS NOT NULL
    GROUP BY oc.nconst, oc.tconst
)
SELECT
    nconst, tconst,
    CASE
        WHEN unresolved_identity_claims > 0 AND total_claims = unresolved_identity_claims THEN 'identity_unresolved'
        WHEN actor_page_claims_death AND title_page_claims_death THEN 'confirmed_death'
        WHEN actor_page_claims_death AND NOT title_page_claims_death AND any_claims_survival THEN 'source_conflict'
        WHEN title_page_claims_death AND NOT actor_page_claims_death AND any_claims_survival THEN 'source_conflict'
        WHEN actor_page_claims_death OR title_page_claims_death THEN 'confirmed_death'
        WHEN any_claims_survival THEN 'confirmed_no_death'
        WHEN any_claims_unclear THEN 'ambiguous'
        ELSE 'no_death_information'
    END AS resolved_state
FROM claim_summary;

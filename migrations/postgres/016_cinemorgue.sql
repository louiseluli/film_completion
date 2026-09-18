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
-- Built from the actual acting relationships in core.title_principals
-- (not just pairs that happen to already have a claim) so a pair that
-- was genuinely checked and found silent -- e.g. Vincent Price is not
-- listed in House on Haunted Hill (1959)'s Male Deaths section, and
-- he really doesn't die there -- resolves to 'no_death_information',
-- not nothing. 'not_checked' is reserved for pairs where neither the
-- person's nor the title's Cinemorgue page has been resolved at all.
CREATE VIEW cinemorgue.person_title_outcomes AS
WITH relevant_pairs AS (
    SELECT DISTINCT nconst, tconst FROM core.title_principals WHERE category IN ('actor', 'actress')
),
claim_summary AS (
    SELECT
        oc.nconst, oc.tconst,
        bool_or(oc.outcome_claimed = 'dies' AND sp.page_type = 'person') AS actor_page_claims_death,
        bool_or(oc.outcome_claimed = 'dies' AND sp.page_type = 'title') AS title_page_claims_death,
        bool_or(oc.outcome_claimed = 'survives') AS any_claims_survival,
        bool_or(oc.outcome_claimed = 'unclear') AS any_claims_unclear
    FROM cinemorgue.outcome_claims oc
    JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id
    GROUP BY oc.nconst, oc.tconst
),
person_status AS (
    SELECT nconst, true AS has_matched_page FROM cinemorgue.person_matches
    WHERE match_status = 'matched' GROUP BY nconst
),
title_status AS (
    SELECT tconst, true AS has_matched_page FROM cinemorgue.title_matches
    WHERE match_status = 'matched' GROUP BY tconst
)
-- Note: 'identity_unresolved' is deliberately NOT produced by this
-- view. A Cinemorgue page with match_status IN ('needs_review',
-- 'ambiguous') has no nconst/tconst at all (that's exactly what
-- "unresolved" means -- see cinemorgue_resolve.py), so it structurally
-- cannot be attributed to one specific relevant_pairs row here. It's a
-- PAGE-level concern (a Cinemorgue page nobody has confidently linked
-- to any IMDb identity yet), surfaced separately by querying
-- person_matches/title_matches directly for those statuses -- not a
-- state this per-pair view can honestly assign.
SELECT
    rp.nconst, rp.tconst,
    CASE
        WHEN cs.actor_page_claims_death AND cs.title_page_claims_death THEN 'confirmed_death'
        WHEN cs.any_claims_survival AND (cs.actor_page_claims_death OR cs.title_page_claims_death) THEN 'source_conflict'
        WHEN cs.actor_page_claims_death OR cs.title_page_claims_death THEN 'confirmed_death'
        WHEN cs.any_claims_survival THEN 'confirmed_no_death'
        WHEN cs.any_claims_unclear THEN 'ambiguous'
        WHEN COALESCE(ps.has_matched_page, false) AND COALESCE(ts.has_matched_page, false) THEN 'no_death_information'
        ELSE 'not_checked'
    END AS resolved_state
FROM relevant_pairs rp
LEFT JOIN claim_summary cs ON cs.nconst = rp.nconst AND cs.tconst = rp.tconst
LEFT JOIN person_status ps ON ps.nconst = rp.nconst
LEFT JOIN title_status ts ON ts.tconst = rp.tconst;

-- Page-level companion to the pair-level view above: Cinemorgue pages
-- carrying real evidence that could not be confidently linked to any
-- IMDb identity ('identity_unresolved' in the seven-state model --
-- see the note above on why this can't live in person_title_outcomes).
CREATE VIEW cinemorgue.unresolved_pages AS
SELECT sp.page_title, sp.page_type, 'person' AS side, pm.evidence, pm.match_status
FROM cinemorgue.source_pages sp JOIN cinemorgue.person_matches pm ON pm.source_page_id = sp.id
WHERE pm.match_status IN ('needs_review', 'ambiguous')
UNION ALL
SELECT sp.page_title, sp.page_type, 'title' AS side,
       tm.normalized_title || COALESCE(' (' || tm.normalized_year || ')', ''), tm.match_status
FROM cinemorgue.source_pages sp JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
WHERE tm.match_status IN ('needs_review', 'ambiguous');

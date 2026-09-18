-- Film Completion v2 -- migration 005: enrichment
-- Source-specific fact tables. IMDb fields are never duplicated here
-- except where a provider offers genuinely independent evidence (e.g.
-- OMDb's own rating) -- see provenance.field_conflicts for arbitration.

CREATE TABLE enrichment.tmdb_identity (
    tconst          TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    tmdb_id         INTEGER,
    resolution_state TEXT NOT NULL CHECK (resolution_state IN ('matched','no_match')),
    resolved_at     TIMESTAMPTZ
);

CREATE TABLE enrichment.tmdb_detail (
    tconst             TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    overview           TEXT,
    tagline            TEXT,
    poster_path        TEXT,
    backdrop_path      TEXT,
    original_language  TEXT,
    spoken_languages    JSONB,          -- array of {iso_639_1, name}
    origin_country     JSONB,          -- array of ISO country codes
    budget             BIGINT,
    revenue            BIGINT,
    vote_average       REAL,
    vote_count         INTEGER,
    popularity         REAL,
    enriched_at        TIMESTAMPTZ
);

CREATE TABLE enrichment.tmdb_keywords (
    tconst  TEXT NOT NULL REFERENCES core.titles(tconst),
    keyword TEXT NOT NULL,
    PRIMARY KEY (tconst, keyword)
);

CREATE TABLE enrichment.tmdb_genres (
    tconst TEXT NOT NULL REFERENCES core.titles(tconst),
    genre  TEXT NOT NULL,
    PRIMARY KEY (tconst, genre)
);

CREATE TABLE enrichment.wikidata_facts (
    tconst        TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    wikidata_id   TEXT,
    original_language TEXT,
    resolution_state TEXT NOT NULL CHECK (resolution_state IN (
                        'full_success_with_data','full_success_empty','not_applicable'
                     )),
    resolved_at   TIMESTAMPTZ
);

CREATE TABLE enrichment.wikidata_genres (
    tconst      TEXT NOT NULL REFERENCES core.titles(tconst),
    genre_qid   TEXT NOT NULL,
    genre_label TEXT,
    PRIMARY KEY (tconst, genre_qid)
);

CREATE TABLE enrichment.wikidata_themes (
    tconst      TEXT NOT NULL REFERENCES core.titles(tconst),
    theme_qid   TEXT NOT NULL,
    theme_label TEXT,
    theme_source TEXT NOT NULL,   -- 'main_subject' (P921) | 'depicts' (P180)
    PRIMARY KEY (tconst, theme_qid, theme_source)
);

CREATE TABLE enrichment.wikidata_awards (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst         TEXT NOT NULL REFERENCES core.titles(tconst),
    award_qid      TEXT NOT NULL,
    award_label    TEXT,
    result         TEXT NOT NULL CHECK (result IN ('won','nominated')),
    ceremony_qid   TEXT,
    ceremony_label TEXT,
    year           TEXT
);
CREATE INDEX ix_wd_awards_tconst ON enrichment.wikidata_awards(tconst);

CREATE TABLE enrichment.ddd_content (
    tconst        TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    resolution_state TEXT NOT NULL CHECK (resolution_state IN ('matched','no_match')),
    resolved_at   TIMESTAMPTZ
);

CREATE TABLE enrichment.ddd_triggers (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst      TEXT NOT NULL REFERENCES core.titles(tconst),
    topic_name  TEXT NOT NULL,
    category    TEXT,
    result      TEXT NOT NULL   -- 'yes' | 'no' | 'unclear'
);
CREATE INDEX ix_ddd_triggers_tconst ON enrichment.ddd_triggers(tconst);

CREATE TABLE enrichment.cinemorgue_status (
    tconst           TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    resolution_state TEXT NOT NULL CHECK (resolution_state IN ('matched','no_match','blocked')),
    resolved_at      TIMESTAMPTZ
    -- 'blocked' (site-wide 403) is a real, distinct state from
    -- 'no_match' -- never collapsed. A blocked title's death signal is
    -- UNKNOWN, not "no deaths".
);

CREATE TABLE enrichment.cinemorgue_deaths (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tconst          TEXT NOT NULL REFERENCES core.titles(tconst),
    nconst          TEXT REFERENCES core.persons(nconst),
    actor_name      TEXT NOT NULL,
    character_name  TEXT,
    death_description TEXT,
    death_sex       TEXT,
    source_type     TEXT NOT NULL CHECK (source_type IN ('film','artist')),
    scraped_at      TIMESTAMPTZ
);
CREATE INDEX ix_cm_deaths_tconst ON enrichment.cinemorgue_deaths(tconst);

CREATE TABLE enrichment.omdb_facts (
    tconst        TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    imdb_id_check TEXT,        -- OMDb's own echoed IMDb ID, for crosswalk verification
    plot          TEXT,
    metascore     INTEGER,
    rotten_tomatoes_rating TEXT,
    resolution_state TEXT NOT NULL DEFAULT 'pending' CHECK (resolution_state IN (
                        'pending','matched','no_match'
                     )),
    resolved_at   TIMESTAMPTZ
    -- schema included now per the adopted decision; acquisition
    -- deferred until an API key is available (never stored here).
);

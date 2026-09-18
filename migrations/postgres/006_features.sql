-- Film Completion v2 -- migration 006: features
-- Separate, versioned component vectors -- never one mixed-contract
-- blob. Every optional component has an explicit coverage mask row;
-- missing means unknown, not zero.

CREATE TABLE features.feature_builds (
    build_id           TEXT PRIMARY KEY,
    status             TEXT NOT NULL CHECK (status IN ('building','complete','failed')),
    builder_contract_id TEXT NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at       TIMESTAMPTZ,
    row_count          INTEGER,
    manifest           JSONB NOT NULL,
    failure_reason     TEXT
);

-- one row per (tconst, build, component) -- vectors stored as
-- PostgreSQL native float4 arrays, not opaque BLOBs, so dimension can
-- be checked with array_length() directly.
CREATE TABLE features.title_vectors (
    build_id  TEXT NOT NULL REFERENCES features.feature_builds(build_id),
    tconst    TEXT NOT NULL REFERENCES core.titles(tconst),
    component TEXT NOT NULL CHECK (component IN (
                 'imdb_genre_vector', 'extended_genre_vector', 'theme_vector',
                 'imdb_plot_embedding', 'tmdb_text_embedding', 'omdb_text_embedding',
                 'combined_text_embedding', 'imdb_keyword_vector', 'enrichment_keyword_vector',
                 'language_vector', 'country_vector', 'era_vector',
                 'mood_content_vector', 'death_content_vector',
                 'quality_vector', 'awards_vector', 'metadata_vector'
               )),
    vector    REAL[],
    PRIMARY KEY (build_id, tconst, component)
);

CREATE TABLE features.title_person_sets (
    build_id  TEXT NOT NULL REFERENCES features.feature_builds(build_id),
    tconst    TEXT NOT NULL REFERENCES core.titles(tconst),
    role      TEXT NOT NULL CHECK (role IN ('director','writer','principal_cast','key_crew')),
    nconst    TEXT NOT NULL REFERENCES core.persons(nconst),
    PRIMARY KEY (build_id, tconst, role, nconst)
);

-- Explicit coverage mask: "this component is genuinely unavailable
-- for this title" vs. "it exists and happens to be sparse" -- these
-- are never the same thing, and scoring must renormalize weights over
-- available=true components only.
CREATE TABLE features.coverage_masks (
    build_id  TEXT NOT NULL REFERENCES features.feature_builds(build_id),
    tconst    TEXT NOT NULL REFERENCES core.titles(tconst),
    component TEXT NOT NULL,
    available BOOLEAN NOT NULL,
    reason    TEXT,   -- e.g. 'cinemorgue_blocked', 'no_ddd_match', 'no_wikidata_awards'
    PRIMARY KEY (build_id, tconst, component)
);

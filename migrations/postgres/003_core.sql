-- Film Completion v2 -- migration 003: core (canonical IMDb data)
-- Directors/writers/cast become rows keyed by nconst, never arrays.

CREATE TABLE core.titles (
    tconst          TEXT PRIMARY KEY,
    title_type      TEXT NOT NULL,
    primary_title   TEXT NOT NULL,
    original_title  TEXT,
    is_adult        BOOLEAN NOT NULL DEFAULT false,
    start_year      INTEGER,
    end_year        INTEGER,
    runtime_minutes INTEGER,
    snapshot_id     TEXT NOT NULL REFERENCES provenance.imdb_snapshots(snapshot_id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX ix_titles_type ON core.titles(title_type);
CREATE INDEX ix_titles_year ON core.titles(start_year);

CREATE TABLE core.title_genres_imdb (
    tconst TEXT NOT NULL REFERENCES core.titles(tconst),
    genre  TEXT NOT NULL,
    rank   SMALLINT NOT NULL,   -- IMDb lists up to 3, in order -- preserved
    PRIMARY KEY (tconst, genre)
);

CREATE TABLE core.ratings (
    tconst         TEXT PRIMARY KEY REFERENCES core.titles(tconst),
    average_rating REAL NOT NULL,
    num_votes      INTEGER NOT NULL
);

CREATE TABLE core.title_akas (
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),
    ordering          INTEGER NOT NULL,
    title             TEXT NOT NULL,
    region            TEXT,
    language          TEXT,
    types             TEXT,   -- raw pipe-delimited IMDb value, preserved verbatim
    attributes        TEXT,   -- raw pipe-delimited IMDb value, preserved verbatim
    is_original_title BOOLEAN,
    PRIMARY KEY (tconst, ordering)
);
CREATE INDEX ix_akas_region_lang ON core.title_akas(region, language);

CREATE TABLE core.persons (
    nconst       TEXT PRIMARY KEY,
    primary_name TEXT NOT NULL,
    birth_year   INTEGER,
    death_year   INTEGER,
    snapshot_id  TEXT NOT NULL REFERENCES provenance.imdb_snapshots(snapshot_id)
);

CREATE TABLE core.person_professions (
    nconst     TEXT NOT NULL REFERENCES core.persons(nconst),
    profession TEXT NOT NULL,
    rank       SMALLINT NOT NULL,   -- IMDb lists top-3, in order
    PRIMARY KEY (nconst, profession)
);

CREATE TABLE core.person_known_for_titles (
    nconst TEXT NOT NULL REFERENCES core.persons(nconst),
    tconst TEXT NOT NULL REFERENCES core.titles(tconst),
    PRIMARY KEY (nconst, tconst)
);

CREATE TABLE core.title_crew_members (
    tconst TEXT NOT NULL REFERENCES core.titles(tconst),
    nconst TEXT NOT NULL REFERENCES core.persons(nconst),
    role   TEXT NOT NULL CHECK (role IN ('director','writer')),
    PRIMARY KEY (tconst, nconst, role)
);

CREATE TABLE core.title_principals (
    tconst   TEXT NOT NULL REFERENCES core.titles(tconst),
    ordering INTEGER NOT NULL,
    nconst   TEXT NOT NULL REFERENCES core.persons(nconst),
    category TEXT NOT NULL,   -- 'actor' | 'actress' | 'director' | 'producer' | ...
    job      TEXT,
    PRIMARY KEY (tconst, ordering)
);
CREATE INDEX ix_principals_nconst ON core.title_principals(nconst);

CREATE TABLE core.title_principal_characters (
    tconst    TEXT NOT NULL,
    ordering  INTEGER NOT NULL,
    character TEXT NOT NULL,
    PRIMARY KEY (tconst, ordering, character),
    FOREIGN KEY (tconst, ordering) REFERENCES core.title_principals(tconst, ordering)
);

CREATE TABLE core.title_episodes (
    tconst         TEXT PRIMARY KEY REFERENCES core.titles(tconst),  -- the episode's own tconst
    parent_tconst  TEXT NOT NULL REFERENCES core.titles(tconst),     -- the series' tconst
    season_number  INTEGER,
    episode_number INTEGER
);
CREATE INDEX ix_episodes_parent ON core.title_episodes(parent_tconst);

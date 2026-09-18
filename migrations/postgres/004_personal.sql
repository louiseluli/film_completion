-- Film Completion v2 -- migration 004: personal state
-- Watched and owned are independent facts, never a mutually exclusive
-- status column. Every personal-state table carries user_id, even
-- though this is currently a single-user app -- multi-user was never
-- ruled out and retrofitting user_id onto live tables later is far
-- more disruptive than including it now.

CREATE TABLE personal.users (
    user_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email      TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE personal.user_watch_events (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst     TEXT NOT NULL REFERENCES core.titles(tconst),
    watched_at TIMESTAMPTZ,        -- nullable: IMDb export often lacks a real watch date
    rating     SMALLINT,           -- the user's IMDb rating, if given
    rated_at   TIMESTAMPTZ,
    source     TEXT NOT NULL       -- 'imdb_export' | 'manual'
);
CREATE INDEX ix_watch_events_user_title ON personal.user_watch_events(user_id, tconst);

CREATE TABLE personal.user_title_ownership (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id           BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst            TEXT REFERENCES core.titles(tconst),  -- nullable until crosswalked
    raw_filename      TEXT,        -- for torrent-catalog-sourced rows before matching
    match_method      TEXT,        -- 'tconst_direct' | 'filename_match' | 'manual'
    match_confidence  REAL,
    acquired_at       TIMESTAMPTZ,
    source            TEXT NOT NULL  -- 'owned_csv' | 'qbittorrent' | 'deluge' | 'rtorrent' | 'manual'
);
CREATE INDEX ix_ownership_user_title ON personal.user_title_ownership(user_id, tconst);

CREATE TABLE personal.user_lists (
    list_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES personal.users(user_id),
    list_name  TEXT NOT NULL,     -- 'watchlist' | 'favorites' | a themed marathon list | ...
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, list_name)
);

CREATE TABLE personal.user_list_items (
    list_id  BIGINT NOT NULL REFERENCES personal.user_lists(list_id),
    tconst   TEXT NOT NULL REFERENCES core.titles(tconst),
    added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (list_id, tconst)
);

CREATE TABLE personal.user_title_tags (
    user_id BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst  TEXT NOT NULL REFERENCES core.titles(tconst),
    tag     TEXT NOT NULL,
    PRIMARY KEY (user_id, tconst, tag)
);

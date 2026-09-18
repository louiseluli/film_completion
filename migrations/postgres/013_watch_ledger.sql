-- Film Completion v2 -- migration 013: watch ledger
-- PostgreSQL becomes the authoritative record of watch history.
-- personal.user_watch_events (migration 004) is NOT dropped here --
-- kept untouched until compatibility/parity with this ledger is proven.
--
-- Three layers, per the executor order:
--   watch_sessions   -- one row per watch/rewatch attempt
--   watch_events     -- append-only history, never updated/deleted
--   current_watch_state -- a view (not a maintained table) projecting
--                          "what's true right now" from the sessions,
--                          so it can never drift out of sync with them

CREATE TABLE personal.watch_sessions (
    session_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id          BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst           TEXT NOT NULL REFERENCES core.titles(tconst),
    started_at       TIMESTAMPTZ NOT NULL,
    started_at_precision TEXT NOT NULL DEFAULT 'exact'
                        CHECK (started_at_precision IN ('exact', 'date_only', 'unknown_estimated')),
    completed_at     TIMESTAMPTZ,
    completed_at_precision TEXT
                        CHECK (completed_at_precision IN ('exact', 'date_only', 'unknown_estimated')),
    current_status   TEXT NOT NULL CHECK (current_status IN ('watching', 'paused', 'watched', 'abandoned')),
    progress_seconds INTEGER,
    progress_percent REAL,
    source_platform  TEXT,
    rating           SMALLINT,       -- the user's rating for THIS viewing, if given
    rated_at         TIMESTAMPTZ,    -- when the rating was given -- NEVER assumed to equal completed_at
    notes            TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ
);
CREATE INDEX ix_watch_sessions_user_title ON personal.watch_sessions(user_id, tconst);
CREATE INDEX ix_watch_sessions_status ON personal.watch_sessions(current_status);
CREATE INDEX ix_watch_sessions_started ON personal.watch_sessions(started_at);

CREATE TABLE personal.watch_events (
    event_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id        BIGINT NOT NULL REFERENCES personal.watch_sessions(session_id),
    user_id           BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),
    event_type        TEXT NOT NULL CHECK (event_type IN
                         ('started', 'progressed', 'paused', 'resumed', 'completed', 'abandoned', 'corrected')),
    occurred_at       TIMESTAMPTZ NOT NULL,
    occurred_at_precision TEXT NOT NULL DEFAULT 'exact'
                        CHECK (occurred_at_precision IN ('exact', 'date_only', 'unknown_estimated')),
    progress_seconds  INTEGER,
    progress_percent  REAL,
    source            TEXT NOT NULL,   -- 'manual_conversation' | 'cli' | 'csv_import' | 'legacy_migration'
    source_reference  TEXT,            -- e.g. a CSV snapshot_id, or free-form correction note
    idempotency_key   TEXT UNIQUE,     -- lets a rerun (e.g. legacy migration) be a safe no-op
    metadata          JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_ledger_events_session ON personal.watch_events(session_id);
CREATE INDEX ix_ledger_events_user_title ON personal.watch_events(user_id, tconst);
CREATE INDEX ix_ledger_events_occurred ON personal.watch_events(occurred_at);

-- Current state per (user, title) -- a VIEW, not a separately
-- maintained table: it can never drift out of sync with the sessions
-- it's computed from, at the cost of recomputing on every read (fine
-- at this data volume; revisit as a materialized view if it ever isn't).
CREATE VIEW personal.current_watch_state AS
WITH ranked AS (
    SELECT
        s.*,
        ROW_NUMBER() OVER (PARTITION BY s.user_id, s.tconst ORDER BY s.started_at DESC, s.session_id DESC) AS rn
    FROM personal.watch_sessions s
)
SELECT
    s.user_id,
    s.tconst,
    r.current_status,
    MIN(s.started_at) AS first_started_at,
    MAX(s.started_at) AS last_started_at,
    MIN(s.completed_at) FILTER (WHERE s.completed_at IS NOT NULL) AS first_completed_at,
    MAX(s.completed_at) FILTER (WHERE s.completed_at IS NOT NULL) AS last_completed_at,
    COUNT(*) FILTER (WHERE s.current_status = 'watched') AS completion_count,
    r.progress_seconds AS current_progress_seconds,
    r.progress_percent AS current_progress_percent,
    r.session_id AS last_session_id
FROM personal.watch_sessions s
JOIN ranked r ON r.user_id = s.user_id AND r.tconst = s.tconst AND r.rn = 1
GROUP BY s.user_id, s.tconst, r.current_status, r.progress_seconds, r.progress_percent, r.session_id;

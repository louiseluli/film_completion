-- Film Completion v2 -- migration 014: pending title acquisitions
-- A manually-referenced tconst (e.g. from a conversational IMDb link)
-- may not yet be in core.titles. If it's in the latest downloaded
-- snapshot on disk, it gets imported immediately -- authoritative IMDb
-- data, no fabrication needed. If it's genuinely absent from every
-- snapshot we have (a brand-new title IMDb hasn't indexed yet, or one
-- we simply haven't re-downloaded since), it's queued here instead of
-- inventing core fields from a lesser source.

CREATE TABLE provenance.pending_title_acquisitions (
    tconst        TEXT PRIMARY KEY,
    requested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    requested_by  TEXT,             -- e.g. 'manual_conversation'
    status        TEXT NOT NULL DEFAULT 'pending_next_snapshot'
                    CHECK (status IN ('pending_next_snapshot', 'acquired', 'not_found_in_imdb')),
    resolved_at   TIMESTAMPTZ,
    notes         TEXT
);

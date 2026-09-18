-- Film Completion v2 -- migration 002: provenance
-- Snapshot headers/files, ingestion runs, entity-aware source
-- resolution and snapshot-processing history. Everything else in
-- core/personal/enrichment references an ingestion_run_id here.

CREATE TABLE provenance.ingestion_runs (
    ingestion_run_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at     TIMESTAMPTZ,
    trigger          TEXT NOT NULL,   -- 'watched_batch' | 'imdb_snapshot' | 'manual' | ...
    status           TEXT NOT NULL DEFAULT 'running'
                        CHECK (status IN ('running','complete','failed')),
    notes            TEXT
);

-- One row per downloaded IMDb snapshot (a calendar event, e.g. '2026-09-01').
CREATE TABLE provenance.imdb_snapshots (
    snapshot_id   TEXT PRIMARY KEY,
    downloaded_at TIMESTAMPTZ NOT NULL,
    import_status TEXT NOT NULL DEFAULT 'running'
                     CHECK (import_status IN ('running','complete','partial','failed'))
);

-- One row per IMDb bulk file WITHIN a snapshot (title.basics.tsv.gz etc).
CREATE TABLE provenance.imdb_snapshot_files (
    snapshot_id TEXT NOT NULL REFERENCES provenance.imdb_snapshots(snapshot_id),
    file_name   TEXT NOT NULL,
    row_count   BIGINT,
    checksum    TEXT,
    PRIMARY KEY (snapshot_id, file_name)
);

-- Non-IMDb source snapshots (the September watched CSV, a torrent
-- catalog export, etc) -- same shape, different provenance.
CREATE TABLE provenance.source_snapshots (
    snapshot_id    TEXT PRIMARY KEY,
    source         TEXT NOT NULL,     -- 'watched_csv' | 'owned_csv' | ...
    file_path      TEXT NOT NULL,
    sha256         TEXT NOT NULL,
    registered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    row_count      INTEGER,
    immutable      BOOLEAN NOT NULL DEFAULT true
);

-- Per-title-or-person processing outcome for one IMDb file in one
-- snapshot. entity-aware: supports both tconst and nconst.
CREATE TABLE provenance.entity_snapshot_processing (
    entity_type TEXT NOT NULL CHECK (entity_type IN ('title','person')),
    entity_id   TEXT NOT NULL,
    snapshot_id TEXT NOT NULL REFERENCES provenance.imdb_snapshots(snapshot_id),
    file_name   TEXT NOT NULL,
    outcome     TEXT NOT NULL CHECK (outcome IN (
                    'processed_with_rows', 'processed_zero_rows',
                    'absent_from_snapshot', 'import_failed', 'not_applicable'
                )),
    row_count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entity_type, entity_id, snapshot_id, file_name)
);
CREATE INDEX ix_esp_entity ON provenance.entity_snapshot_processing(entity_type, entity_id);

-- Widened resolution ledger: one row per (entity, source, dataset,
-- ingestion run). Covers titles AND people, not just titles --
-- renamed from title_source_resolution per the architecture review.
CREATE TABLE provenance.source_resolution (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_type          TEXT NOT NULL CHECK (entity_type IN ('title','person')),
    entity_id            TEXT NOT NULL,
    source               TEXT NOT NULL,   -- 'imdb' | 'tmdb' | 'omdb' | 'wikidata' | 'ddd' | 'cinemorgue'
    dataset              TEXT NOT NULL,   -- 'basics' | 'akas' | 'principals' | 'credits' | 'keywords' | ...
    endpoint_or_file     TEXT,
    resolution_state     TEXT NOT NULL CHECK (resolution_state IN (
                            'pending','matched','no_match','not_applicable','blocked','needs_review'
                          )),
    acquisition_state    TEXT NOT NULL CHECK (acquisition_state IN (
                            'not_attempted','fetched','fetch_failed','cached'
                          )),
    normalization_state  TEXT NOT NULL CHECK (normalization_state IN (
                            'not_normalized','normalized','normalization_failed'
                          )),
    attempt_count        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at      TIMESTAMPTZ,
    next_retry_at        TIMESTAMPTZ,
    external_id          TEXT,
    match_method         TEXT,   -- 'exact_id' | 'title_year' | 'fuzzy' | 'manual'
    match_confidence     REAL,
    snapshot_id          TEXT,
    payload_hash         TEXT,
    ingestion_run_id      UUID NOT NULL REFERENCES provenance.ingestion_runs(ingestion_run_id),
    reason_code          TEXT,
    reason_detail        TEXT,
    UNIQUE (entity_type, entity_id, source, dataset, ingestion_run_id)
);
CREATE INDEX ix_sr_entity ON provenance.source_resolution(entity_type, entity_id);
CREATE INDEX ix_sr_state  ON provenance.source_resolution(source, dataset, resolution_state);

-- Field-level provenance/conflict record: which source's value won for
-- a given canonical field, and what the losing candidates were.
CREATE TABLE provenance.field_conflicts (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_type   TEXT NOT NULL CHECK (entity_type IN ('title','person')),
    entity_id     TEXT NOT NULL,
    field_name    TEXT NOT NULL,
    winning_source TEXT NOT NULL,
    winning_value  TEXT,
    losing_source  TEXT NOT NULL,
    losing_value   TEXT,
    detected_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolution     TEXT NOT NULL DEFAULT 'imdb_wins' CHECK (resolution IN ('imdb_wins','needs_review','manual'))
);
CREATE INDEX ix_fc_entity ON provenance.field_conflicts(entity_type, entity_id);

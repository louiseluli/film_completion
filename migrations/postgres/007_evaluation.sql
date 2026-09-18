-- Film Completion v2 -- migration 007: evaluation
-- Recommendation experiments, candidate pools, and human judgments --
-- kept structurally separate from features/personal so an evaluation
-- run is fully reproducible and never mutates taste data.

CREATE TABLE evaluation.experiments (
    experiment_id TEXT PRIMARY KEY,
    build_id      TEXT REFERENCES features.feature_builds(build_id),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    description   TEXT
);

CREATE TABLE evaluation.anchors (
    experiment_id TEXT NOT NULL REFERENCES evaluation.experiments(experiment_id),
    tconst        TEXT NOT NULL REFERENCES core.titles(tconst),
    stratum       TEXT NOT NULL,   -- e.g. 'thriller_crime_horror_mystery_axis'
    PRIMARY KEY (experiment_id, tconst)
);

CREATE TABLE evaluation.candidate_pools (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES evaluation.experiments(experiment_id),
    anchor_tconst TEXT REFERENCES core.titles(tconst),  -- null for non-anchor-specific pools
    tconst        TEXT NOT NULL REFERENCES core.titles(tconst),
    pool_type     TEXT NOT NULL CHECK (pool_type IN ('close_match','discovery','control')),
    rank          INTEGER,
    score         REAL,
    richness_gate_passed BOOLEAN NOT NULL DEFAULT false
);
CREATE INDEX ix_cp_experiment ON evaluation.candidate_pools(experiment_id);

CREATE TABLE evaluation.human_judgments (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES evaluation.experiments(experiment_id),
    item_id       TEXT NOT NULL,     -- blind-packet item identifier
    question      TEXT NOT NULL,
    answer        TEXT,
    judged_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

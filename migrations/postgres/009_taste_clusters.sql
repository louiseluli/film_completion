-- Film Completion v2 -- migration 009: taste clusters
-- Not part of the original 7-schema/8-migration plan -- added when step
-- 16 of the watched-foundation build (generate initial taste clusters)
-- found no destination table for cluster centroids/assignments anywhere
-- in features/evaluation. Mirrors SQLite's user_taste_clusters /
-- user_taste_assignments shape, tied to a build_id so a clustering run
-- is always traceable to the exact feature build it was computed from.

CREATE TABLE features.taste_clusters (
    build_id        TEXT NOT NULL REFERENCES features.feature_builds(build_id),
    cluster_id      INTEGER NOT NULL,
    label           TEXT,
    centroid        REAL[] NOT NULL,
    silhouette_score REAL,
    built_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (build_id, cluster_id)
);

CREATE TABLE features.taste_cluster_assignments (
    build_id    TEXT NOT NULL,
    cluster_id  INTEGER NOT NULL,
    tconst      TEXT NOT NULL REFERENCES core.titles(tconst),
    distance    REAL,
    PRIMARY KEY (build_id, tconst),
    FOREIGN KEY (build_id, cluster_id) REFERENCES features.taste_clusters(build_id, cluster_id)
);
CREATE INDEX ix_tca_cluster ON features.taste_cluster_assignments(build_id, cluster_id);

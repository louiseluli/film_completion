-- Film Completion v2 -- migration 012: overlapping taste profiles
-- The original migration 009 PK (build_id, tconst) forces exactly one
-- cluster per title. The quality-correction phase asked for taste
-- profiles that MAY overlap (a title close to two centroids belongs to
-- both), which needs one row per (title, cluster) membership instead.

ALTER TABLE features.taste_cluster_assignments DROP CONSTRAINT taste_cluster_assignments_pkey;
ALTER TABLE features.taste_cluster_assignments ADD COLUMN is_primary BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE features.taste_cluster_assignments
    ADD PRIMARY KEY (build_id, tconst, cluster_id);

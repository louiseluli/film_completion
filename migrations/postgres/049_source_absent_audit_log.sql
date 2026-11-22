-- Film Completion v2 -- migration 049: durable log of which source_absent
-- titles the local-dump recovery audit has checked, against WHICH
-- Cinemorgue snapshot and WHICH resolver version.
--
-- Without this, every recovery batch re-selected titles by a
-- deterministic sample and had no way to know a title was already
-- audited, so unchanged cases would be picked again forever. A row here
-- says "this exact tconst was checked against this exact pinned dump by
-- this exact resolver logic, with this outcome". A NEW snapshot or a NEW
-- resolver_version legitimately makes a title eligible again (different
-- evidence or different rules); the same pair never does.
--
-- Append-only evidence: rows are never updated to look like a different
-- run. classification mirrors source_absent_audit.audit_title's three
-- outcomes exactly.
CREATE TABLE cinemorgue.source_absent_audit_log (
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),
    snapshot_id       TEXT NOT NULL REFERENCES cinemorgue.source_snapshots(snapshot_id),
    resolver_version  TEXT NOT NULL,
    classification    TEXT NOT NULL CHECK (classification IN
                        ('recoverable_matching_gap', 'unresolved_possible_match', 'no_evidence_found')),
    batch_label       TEXT NOT NULL,
    checked_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    evidence          JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (tconst, snapshot_id, resolver_version)
);
CREATE INDEX ix_source_absent_audit_log_batch ON cinemorgue.source_absent_audit_log(batch_label);

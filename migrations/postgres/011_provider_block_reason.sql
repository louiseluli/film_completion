-- Film Completion v2 -- migration 011: provider-block reason tracking
-- Cinemorgue has an active site-wide Cloudflare 403 block (confirmed,
-- persistent, not a code defect -- see the standing project memory on
-- this). Titles never attempted while the block is in effect need a
-- distinct, honest state: not "blocked" collapsed into "no data", and
-- not silently absent as if nobody had looked. A `reason` column lets
-- 'blocked' carry WHY, instead of overloading resolution_state alone.

ALTER TABLE enrichment.cinemorgue_status ADD COLUMN reason TEXT;

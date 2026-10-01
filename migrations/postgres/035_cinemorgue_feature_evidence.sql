-- Film Completion v2 -- migration 035: Cinemorgue feature-evidence contract
--
-- The reusable evidence-selection contract feature generation, actor-
-- level statistics, filters, and explanations should all read through,
-- instead of each writing its own ad hoc join against cinemorgue.*.
-- One row per qualifying death/survival event, with full provenance
-- and a single `settled` flag: TRUE for evidence safe to treat as
-- fact, FALSE for anything still disputed. "Settled" quarantines the
-- SPECIFIC event, never the title -- a title with one disputed event
-- and nine confirmed ones still has nine settled rows here.
--
-- evidence_source_type mirrors the legacy enrichment.cinemorgue_deaths
-- vocabulary ('film' = evidence from the title's own death list,
-- 'artist' = evidence from the actor's own person page) so existing
-- consumers migrate with a one-line value mapping, not a schema
-- rewrite: 'title' page_type -> 'film', 'person' page_type -> 'artist'.
--
-- Known, reported gap: death_sex has no equivalent in the new schema
-- (cinemorgue_parse.parse_title_page captures Male/Female from the
-- section heading but currently discards it -- see _gender in that
-- function). This view does not fabricate it; consumers that need a
-- sex breakdown get NULL/unknown honestly rather than a guess, same
-- principle build_features.py's own module docstring already states
-- ("Honest per-title availability, never invented zeros").

CREATE VIEW reporting.cinemorgue_feature_evidence AS
SELECT
    de.event_id,
    de.nconst,
    de.tconst,
    de.character_name,
    de.event_scope,
    de.death_depiction,
    de.finality,
    de.certainty,
    de.canonical_outcome,
    de.claim_id,
    oc.source_page_id,
    CASE sp.page_type WHEN 'title' THEN 'film' WHEN 'person' THEN 'artist' ELSE sp.page_type END
        AS evidence_source_type,
    (de.certainty != 'disputed') AS settled
FROM cinemorgue.death_events de
JOIN cinemorgue.outcome_claims oc ON oc.claim_id = de.claim_id
JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id;

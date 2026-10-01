-- Film Completion v2 -- migration 037: evidence-policy correction
--
-- reporting.cinemorgue_feature_evidence's settled = certainty !=
-- 'disputed' was too weak: it let canonical_outcome='unresolved'
-- records (a GENUINELY ambiguous fate -- "possibly killed... we learn
-- they crash later" with no resolution ever given, death_depiction=
-- 'ambiguous_event') count as settled just because nobody disputed
-- them. Nobody disputing an unresolved claim does not make it a
-- confirmed death or survival -- there is no dispute because there is
-- no claim to dispute. Real example caught: Back to the Future's
-- "Libyan Terrorist" and "Terrorist Van Driver", both certainty=
-- possible, canonical_outcome=unresolved, were both counted in
-- death_content_vector's total before this fix.
--
-- evidence_class replaces the single settled boolean with an explicit,
-- mutually-exclusive classification -- death, survival, and
-- uncertain/disputed/unidentified evidence are now structurally
-- distinct, not merged into "not disputed":
--   settled_death      identity resolved, not disputed, canonical_
--                      outcome = 'dies' -- the ONLY class a death
--                      count may include.
--   settled_survives   identity resolved, not disputed, canonical_
--                      outcome = 'survives'.
--   uncertain          identity resolved, not disputed, but canonical_
--                      outcome is 'unresolved' or 'not_applicable' --
--                      a real claim exists, but it doesn't resolve to
--                      either fate. Never counted as a death or a
--                      survival; never silently zeroed either -- kept
--                      visible as its own class for review/explanation.
--   disputed           certainty = 'disputed', regardless of
--                      canonical_outcome -- never settled no matter
--                      what outcome is recorded.
--   identity_unresolved  nconst or tconst is NULL (a quarantined
--                      direct-link conflict, e.g.) -- never settled.
-- `settled` is kept as a convenience boolean (TRUE only for
-- settled_death/settled_survives) for anything that just needs "is
-- this safe to treat as fact", but evidence_class is now the
-- authoritative field.

DROP VIEW reporting.cinemorgue_feature_evidence;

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
    CASE
        WHEN de.certainty = 'disputed' THEN 'disputed'
        WHEN de.nconst IS NULL OR de.tconst IS NULL THEN 'identity_unresolved'
        WHEN de.canonical_outcome = 'dies' THEN 'settled_death'
        WHEN de.canonical_outcome = 'survives' THEN 'settled_survives'
        ELSE 'uncertain'   -- canonical_outcome IN ('unresolved', 'not_applicable')
    END AS evidence_class,
    (de.certainty != 'disputed' AND de.nconst IS NOT NULL AND de.tconst IS NOT NULL
        AND de.canonical_outcome IN ('dies', 'survives')) AS settled
FROM cinemorgue.death_events de
JOIN cinemorgue.outcome_claims oc ON oc.claim_id = de.claim_id
JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id;

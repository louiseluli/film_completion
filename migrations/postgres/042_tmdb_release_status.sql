-- Film Completion v2 -- migration 042: TMDB release_status

-- enrichment.tmdb_detail never captured TMDB's own "status" field
-- (Released / Planned / In Production / Post Production / Canceled /
-- Rumored). Confirmed live during checkpoint A2's sparse-data
-- investigation: tt32094399 ("Gods Unknown") and tt1667308 ("Sugar
-- Bandits") both have null start_year, null runtime, and zero votes on
-- every source -- not data corruption, but genuinely unreleased
-- projects (TMDB reports "Canceled" and "Planned" respectively). With
-- no release_status column, this schema could not distinguish "a real
-- but obscure released film" from "a film that was never made," and a
-- null numeric field looked identical either way -- exactly what must
-- not happen per the standing "preserve unknowns honestly" principle.

ALTER TABLE enrichment.tmdb_detail
    ADD COLUMN IF NOT EXISTS release_status TEXT;

COMMENT ON COLUMN enrichment.tmdb_detail.release_status IS
    'TMDB''s own status field verbatim (Released, Planned, In Production, '
    'Post Production, Canceled, Rumored), or NULL meaning not yet checked -- '
    'never inferred from other fields being null.';

-- Film Completion v2 -- migration 028: full-catalog direct-link audit
-- The direct-link conflict guard (migration 026) only checks a page's
-- embedded tconst against core.titles -- which is watched-cohort-
-- scoped, so it can only catch a conflict for a title Louise has
-- already watched. The other 6,850 title pages whose embedded link
-- points OUTSIDE the cohort were left as bare 'needs_review', with no
-- record of whether that link is even trustworthy. Since local
-- title.basics covers the FULL IMDb catalog (not just the cohort),
-- those links can be pre-vetted now, before any of those titles ever
-- enters a later batch -- a cache a future batch can consult instead
-- of re-scanning a 217MB file.

CREATE TABLE cinemorgue.full_catalog_link_audit (
    source_page_id   BIGINT PRIMARY KEY REFERENCES cinemorgue.source_pages(id),
    embedded_tconst  TEXT NOT NULL,
    audit_status     TEXT NOT NULL CHECK (audit_status IN (
        'compatible', 'title_conflict', 'year_conflict', 'missing_from_imdb_snapshot'
    )),
    imdb_title       TEXT,
    imdb_year        INTEGER,
    cinemorgue_page_title TEXT NOT NULL,
    checked_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_full_catalog_link_audit_status ON cinemorgue.full_catalog_link_audit(audit_status);
CREATE INDEX ix_full_catalog_link_audit_tconst ON cinemorgue.full_catalog_link_audit(embedded_tconst);

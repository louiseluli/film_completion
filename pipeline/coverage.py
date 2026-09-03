"""pipeline/coverage.py — Batch 10.1 Part C: read-only acquisition-
coverage classification for movie-catalog titles, replacing "has this
title appeared in a tracked wave manifest" as the completion signal.

Batch 10 proved the manifest-union approach was incomplete: 5,080
titles carried real pre-program enrichment that no manifest ever
recorded (see scratchpad/full_catalog_enrichment/batch_10/
legacy_partial_prestate.json). The correct question for "is this title
done" is always the title's own current durable state per source, not
whether some prior wave happened to include it.

Deliberately does NOT invent a RETRY_REQUIRED state distinct from
"not yet attempted": every source in this program already treats a
transient SOURCE_FAILURE as unpersisted and therefore indistinguishable
from a title that was simply never tried (the "absence == retryable"
convention shared by pipeline.ddd_attempts, pipeline.cinemorgue_attempts,
pipeline.wikidata_full_attempts, and pipeline.semantic_enrich's TMDB
identity state). Fabricating a separate RETRY_REQUIRED bucket here
would claim a distinction the underlying data does not actually carry.
Each source's own existing state vocabulary (pipeline.source_status) is
used directly and reported alongside a derived `is_complete` per
source and one overall `fully_covered` flag."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from pipeline.source_status import (
    cinemorgue_title_state,
    ddd_state,
    tmdb_full_detail_state,
    tmdb_identity_state,
    wikidata_full_state,
)

TMDB_IDENTITY_COMPLETE_STATES = frozenset({"matched", "attempted_no_match"})
TMDB_FULL_COMPLETE_STATES = frozenset({"full_enriched", "no_tmdb_id"})  # no_tmdb_id: nothing further possible
DDD_COMPLETE_STATES = frozenset({"matched", "no_match"})
CINEMORGUE_COMPLETE_STATES = frozenset({"matched", "no_match"})
WIKIDATA_COMPLETE_STATES = frozenset({"full_success_with_data", "full_success_empty", "not_applicable"})


@dataclass(frozen=True)
class TitleCoverage:
    tconst: str
    tmdb_identity_state: str
    tmdb_identity_complete: bool
    tmdb_full_state: str
    tmdb_full_complete: bool
    ddd_state: str
    ddd_complete: bool
    cinemorgue_state: str
    cinemorgue_complete: bool
    wikidata_state: str
    wikidata_complete: bool

    @property
    def fully_covered(self) -> bool:
        return (
            self.tmdb_identity_complete and self.tmdb_full_complete
            and self.ddd_complete and self.cinemorgue_complete and self.wikidata_complete
        )


def title_coverage(conn: sqlite3.Connection, tconst: str) -> TitleCoverage:
    """Per-title coverage across all 5 acquisition sources, using each
    source's own existing durable-state helper (pipeline.source_status)
    -- read-only, makes no network calls, mutates nothing."""
    ti = tmdb_identity_state(conn, tconst)
    tf = tmdb_full_detail_state(conn, tconst)
    dd = ddd_state(conn, tconst)
    cm = cinemorgue_title_state(conn, tconst)
    wd = wikidata_full_state(conn, tconst)
    return TitleCoverage(
        tconst=tconst,
        tmdb_identity_state=ti, tmdb_identity_complete=ti in TMDB_IDENTITY_COMPLETE_STATES,
        tmdb_full_state=tf, tmdb_full_complete=tf in TMDB_FULL_COMPLETE_STATES,
        ddd_state=dd, ddd_complete=dd in DDD_COMPLETE_STATES,
        cinemorgue_state=cm, cinemorgue_complete=cm in CINEMORGUE_COMPLETE_STATES,
        wikidata_state=wd, wikidata_complete=wd in WIKIDATA_COMPLETE_STATES,
    )


def uncovered_tconsts(conn: sqlite3.Connection, tconsts: list[str]) -> list[str]:
    """The reusable replacement for manifest-union exclusion: given a
    candidate tconst list, returns only those NOT fully_covered across
    all 5 sources right now. A future cohort-builder should draw from
    this, not from 'not in any prior wave manifest'."""
    return [t for t in tconsts if not title_coverage(conn, t).fully_covered]


def compute_global_coverage(conn: sqlite3.Connection) -> dict:
    """Aggregate SQL coverage counts across the whole movie/tvMovie
    catalog (892,060 titles as of movie-catalog@1) -- pure SQL, not a
    Python loop calling title_coverage() 892,060 times, for speed on a
    full-catalog scan. Mirrors title_coverage()'s exact same completion
    predicates per source; kept in sync deliberately (see the shared
    *_COMPLETE_STATES frozensets above -- if either drifts, the
    dedicated regression test in tests/test_coverage.py catches it by
    cross-checking a sample of titles both ways)."""
    total = conn.execute(
        "SELECT COUNT(*) FROM titles WHERE titleType IN ('movie','tvMovie')"
    ).fetchone()[0]

    row = conn.execute("""
        SELECT
          SUM(CASE WHEN sa.status='matched' THEN 1 ELSE 0 END) AS tmdb_identity_matched,
          SUM(CASE WHEN sa.status='attempted_no_match' THEN 1 ELSE 0 END) AS tmdb_identity_no_match,
          SUM(CASE WHEN sa.status IS NULL THEN 1 ELSE 0 END) AS tmdb_identity_not_attempted,

          SUM(CASE WHEN te.enriched_at IS NOT NULL THEN 1 ELSE 0 END) AS tmdb_full_complete,
          SUM(CASE WHEN te.tconst IS NOT NULL AND te.tmdb_id IS NULL THEN 1 ELSE 0 END) AS tmdb_full_no_tmdb_id,
          SUM(CASE WHEN te.tmdb_id IS NOT NULL AND te.enriched_at IS NULL THEN 1 ELSE 0 END) AS tmdb_full_semantic_only,
          SUM(CASE WHEN te.tconst IS NULL THEN 1 ELSE 0 END) AS tmdb_full_not_attempted,

          SUM(CASE WHEN da.status='matched' THEN 1 ELSE 0 END) AS ddd_matched,
          SUM(CASE WHEN da.status='no_match' THEN 1 ELSE 0 END) AS ddd_no_match,
          SUM(CASE WHEN da.status IS NULL THEN 1 ELSE 0 END) AS ddd_not_attempted,

          SUM(CASE WHEN ca.status='matched' THEN 1 ELSE 0 END) AS cinemorgue_matched,
          SUM(CASE WHEN ca.status='no_match' THEN 1 ELSE 0 END) AS cinemorgue_no_match,
          SUM(CASE WHEN ca.status IS NULL THEN 1 ELSE 0 END) AS cinemorgue_not_attempted,

          SUM(CASE WHEN wa.status='full_success_with_data' THEN 1 ELSE 0 END) AS wikidata_with_data,
          SUM(CASE WHEN wa.status='full_success_empty' THEN 1 ELSE 0 END) AS wikidata_empty,
          SUM(CASE WHEN wa.status='not_applicable' THEN 1 ELSE 0 END) AS wikidata_not_applicable,
          SUM(CASE WHEN wa.status IS NULL THEN 1 ELSE 0 END) AS wikidata_not_attempted,

          SUM(CASE WHEN
                (sa.status IN ('matched','attempted_no_match'))
                AND (te.enriched_at IS NOT NULL OR (te.tconst IS NOT NULL AND te.tmdb_id IS NULL))
                AND da.status IN ('matched','no_match')
                AND ca.status IN ('matched','no_match')
                AND wa.status IN ('full_success_with_data','full_success_empty','not_applicable')
              THEN 1 ELSE 0 END) AS fully_covered
        FROM titles t
        LEFT JOIN (
            SELECT tconst, CASE WHEN tmdb_id IS NOT NULL THEN 'matched' ELSE 'attempted_no_match' END AS status
            FROM title_enrichment
        ) sa ON sa.tconst = t.tconst
        LEFT JOIN title_enrichment te ON te.tconst = t.tconst
        LEFT JOIN title_ddd_attempts da ON da.tconst = t.tconst
        LEFT JOIN title_cinemorgue_attempts ca ON ca.tconst = t.tconst
        LEFT JOIN title_wikidata_full_attempts wa ON wa.tconst = t.tconst
        WHERE t.titleType IN ('movie','tvMovie')
    """).fetchone()

    return {"total_titles": total, **dict(row)}

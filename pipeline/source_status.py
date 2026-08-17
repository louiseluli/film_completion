"""
pipeline/source_status.py — small, typed read-only status helpers for
every enrichment source, so a future bulk runner never needs to
reimplement per-source SQL to answer "has this title already been
attempted, and how."

Each function returns one of that source's own status strings (never a
bare boolean or a row count) — callers branch on named states, not on
inferred row presence."""
from __future__ import annotations

import sqlite3


def tmdb_identity_state(conn: sqlite3.Connection, tconst: str) -> str:
    """MATCHED / ATTEMPTED_NO_MATCH / UNATTEMPTED — same states
    `pipeline.semantic_enrich.tmdb_attempt_state` already returns
    (reused directly, not duplicated)."""
    from pipeline.semantic_enrich import tmdb_attempt_state
    return tmdb_attempt_state(conn, tconst)


def tmdb_full_detail_state(conn: sqlite3.Connection, tconst: str) -> str:
    """One of: 'no_tmdb_id' (no title_enrichment row or NULL tmdb_id —
    identity must be resolved first), 'full_enriched' (enriched_at set),
    'semantic_only' (row exists, tmdb_id set, enriched_at NULL —
    eligible for enrich_title_full_detail)."""
    row = conn.execute(
        "SELECT tmdb_id, enriched_at FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if row is None or row["tmdb_id"] is None:
        return "no_tmdb_id"
    if row["enriched_at"] is not None:
        return "full_enriched"
    return "semantic_only"


def wikidata_full_state(conn: sqlite3.Connection, tconst: str) -> str:
    """FULL_SUCCESS_WITH_DATA / FULL_SUCCESS_EMPTY / NOT_APPLICABLE /
    'not_attempted' (covers both a genuine first attempt and a prior
    source failure — both safely retryable)."""
    from pipeline.wikidata_full_attempts import full_attempt_state
    return full_attempt_state(conn, tconst)


def ddd_state(conn: sqlite3.Connection, tconst: str) -> str:
    """MATCHED / NO_MATCH / 'not_attempted'."""
    from pipeline.ddd_attempts import attempt_state
    return attempt_state(conn, tconst)


def cinemorgue_title_state(conn: sqlite3.Connection, tconst: str) -> str:
    """MATCHED / NO_MATCH / 'not_attempted'."""
    from pipeline.cinemorgue_attempts import attempt_state
    return attempt_state(conn, tconst)

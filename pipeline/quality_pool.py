"""
pipeline/quality_pool.py — the single, shared definition of the
"quality pool" row-eligibility SQL fragment several feature builders
(and their read-only contract-description counterparts) filter on:
watched titles, titles with any enrichment record, or unwatched titles
clearing a minimum rating/vote-count bar.

Extracted (R4-2B.2, controller closure #16) so
pipeline/build_features.py and pipeline/feature_contract.py never carry
independently-typed copies of this fragment that could silently drift
apart from each other. This module is a deliberate leaf: it imports
nothing from either of those two modules, so both can import it with no
circular-import risk.

Read-only: no INSERT/UPDATE/DELETE/DDL anywhere in this file.
"""
from __future__ import annotations

import sqlite3

# Every caller must alias the titles table as `t` and, if selecting
# columns through it, join title_enrichment as `te` (an EXISTS subquery
# here works whether or not the caller's own query happens to also LEFT
# JOIN title_enrichment for other columns — see
# pipeline.build_features._build_metadata_vectors, which does both).
QUALITY_POOL_WHERE = """(
    t.isWatched = 1
    OR EXISTS (SELECT 1 FROM title_enrichment te WHERE te.tconst = t.tconst)
    OR (
        t.titleType IN ('movie', 'tvMovie', 'tvMiniSeries', 'tvSeries')
        AND EXISTS (
            SELECT 1 FROM ratings r
            WHERE r.tconst = t.tconst
              AND r.averageRating >= 5.0
              AND r.numVotes >= 500
        )
    )
)"""


def quality_pool_tconsts(conn: sqlite3.Connection, *, extra_where: str = "") -> list[str]:
    """The ordered (by tconst) list of tconsts in the quality pool,
    optionally narrowed by an additional `t.`-qualified WHERE fragment
    (e.g. "t.genres IS NOT NULL AND t.genres != ''" for genre's own
    stricter row-eligibility, on top of pool membership). Read-only."""
    extra = f"AND {extra_where}" if extra_where else ""
    rows = conn.execute(
        f"""
        SELECT t.tconst
        FROM titles t
        WHERE {QUALITY_POOL_WHERE}
        {extra}
        ORDER BY t.tconst
        """
    ).fetchall()
    return [r[0] for r in rows]

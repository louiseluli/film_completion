"""Review-score reconciliation: SQLite's title_review_scores (Wikidata-
sourced critic/audience scores) -> enrichment.review_scores.

This table had no PostgreSQL destination in the original 8 migrations
(migrations/postgres/010 added it). IMDb stays canonical throughout --
this is independent enrichment, never blended into one rating.

Also fixes a real bug found while building this: `pipeline.enrich.
_normalize_score` uses `float(parts[0])` on the numerator of an "x/y"
score, which raises (and is swallowed to None) on comma-decimal values
like "8,5/10" or "4,42/5" -- both real, currently-stored formats. 682
of 1,873 watched IMDb-source rows and a smaller fraction of the
Wikidata-QID-sourced rows use commas. `normalize_score` below fixes
this by replacing ',' with '.' before parsing, and records which
formula was applied (`normalization_method`) rather than only the
number.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class NormalizedScore:
    value: float | None
    method: str


def normalize_score(raw: str) -> NormalizedScore:
    """Normalize a raw review-score string to a 0-100 scale, recording
    which formula was applied. Handles comma-decimal notation, which
    the legacy pipeline.enrich._normalize_score does not."""
    if not raw:
        return NormalizedScore(None, "empty")
    raw = raw.strip().replace(",", ".")
    if raw.endswith("%"):
        try:
            return NormalizedScore(float(raw[:-1]), "percent_direct")
        except ValueError:
            return NormalizedScore(None, "unparseable_percent")
    if "/" in raw:
        num_s, _, denom_s = raw.partition("/")
        try:
            num, denom = float(num_s), float(denom_s)
        except ValueError:
            return NormalizedScore(None, "unparseable_fraction")
        if denom <= 0:
            return NormalizedScore(None, "invalid_denominator")
        return NormalizedScore(round(num / denom * 100, 1), f"x_of_{denom_s}_scaled")
    try:
        val = float(raw)
    except ValueError:
        return NormalizedScore(None, "unparseable_plain_number")
    if val <= 10:
        return NormalizedScore(val * 10, "unscaled_assumed_out_of_10")
    return NormalizedScore(val, "unscaled_assumed_out_of_100")


def reconcile_review_scores(sconn, pcur, tconsts: list[str]) -> list[tuple]:
    """Reads title_review_scores from SQLite for the given tconsts,
    re-normalizes every raw score (not trusting the cached
    score_normalized column, which inherited the comma-decimal bug),
    and returns the rows ready for INSERT INTO enrichment.review_scores.
    Does not write -- caller controls the transaction/commit, matching
    the rest of pipeline/postgres/reconcile_enrichment.py."""
    ph = ",".join("?" * len(tconsts))
    raw_rows = sconn.execute(
        f"SELECT tconst, source_qid, source_name, score, review_count, determination_qid, retrieved_at "
        f"FROM title_review_scores WHERE tconst IN ({ph})", tconsts,
    ).fetchall()
    out = []
    for tconst, source_qid, source_name, score, review_count, determination_qid, retrieved_at in raw_rows:
        normalized = normalize_score(score)
        out.append((
            tconst, source_qid, source_name, score, normalized.value, review_count,
            determination_qid, retrieved_at, "wikidata", normalized.method,
        ))
    return out

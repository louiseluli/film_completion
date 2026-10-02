"""Combines Cinemorgue's automated evidence with manual human
observations into one "effective outcome" per (tconst, nconst) pair,
under an explicit, small set of states -- never a silent pick between
disagreeing sources.

This is a DISPLAY-layer combination only. It never writes anything,
never feeds death_content_vector or any other feature/recommendation
input (manual observations stay excluded from recommendation scoring
this iteration), and never changes Cinemorgue's own
title_cinemorgue_status / coverage tracking -- source-processing
coverage and manual-review coverage are deliberately kept separate
concepts."""
from __future__ import annotations

STATES = (
    "no_evidence", "cinemorgue_only", "manual_only",
    "agreement", "conflict", "manual_marked_unclear",
)


def _cinemorgue_outcome_for_pair(cur, tconst: str, nconst: str) -> str | None:
    """'dies' / 'survives' / None (no settled Cinemorgue outcome for
    this pair -- disputed/possible/uncertain evidence or no evidence at
    all are ALL None here; the caller must not treat None as a
    confirmed absence, only as 'Cinemorgue has no settled opinion')."""
    cur.execute(
        "SELECT evidence_class FROM reporting.cinemorgue_feature_evidence "
        "WHERE tconst = %s AND nconst = %s", (tconst, nconst),
    )
    classes = {r[0] for r in cur.fetchall()}
    if "settled_death" in classes:
        return "dies"
    if "settled_survives" in classes:
        return "survives"
    return None


def effective_outcome_for_pair(cur, tconst: str, nconst: str) -> dict:
    """The combined view for one (tconst, nconst) pair. 'state' is
    always one of STATES; 'effective_outcome' is 'dies'/'survives'/
    None -- None whenever the state is anything other than a clean
    agreement or a single-source opinion, so a UI can never read an
    unresolved conflict as a settled fact."""
    cinemorgue_outcome = _cinemorgue_outcome_for_pair(cur, tconst, nconst)

    cur.execute(
        "SELECT outcome FROM personal.manual_death_observations mdo "
        "WHERE mdo.tconst = %s AND mdo.nconst = %s AND mdo.action != 'undo' "
        "AND NOT EXISTS (SELECT 1 FROM personal.manual_death_observations s "
        "WHERE s.supersedes_observation_id = mdo.observation_id) "
        "ORDER BY mdo.created_at DESC LIMIT 1", (tconst, nconst),
    )
    row = cur.fetchone()
    manual_outcome = row[0] if row else None

    if cinemorgue_outcome is None and manual_outcome is None:
        return {"state": "no_evidence", "effective_outcome": None,
                "cinemorgue_outcome": None, "manual_outcome": None}
    if cinemorgue_outcome is not None and manual_outcome is None:
        return {"state": "cinemorgue_only", "effective_outcome": cinemorgue_outcome,
                "cinemorgue_outcome": cinemorgue_outcome, "manual_outcome": None}
    if cinemorgue_outcome is None and manual_outcome is not None:
        if manual_outcome == "unclear":
            return {"state": "manual_marked_unclear", "effective_outcome": None,
                     "cinemorgue_outcome": None, "manual_outcome": manual_outcome}
        return {"state": "manual_only", "effective_outcome": manual_outcome,
                "cinemorgue_outcome": None, "manual_outcome": manual_outcome}

    # Both sources have something to say.
    if manual_outcome == "unclear":
        return {"state": "manual_marked_unclear", "effective_outcome": None,
                "cinemorgue_outcome": cinemorgue_outcome, "manual_outcome": manual_outcome}
    if manual_outcome == cinemorgue_outcome:
        return {"state": "agreement", "effective_outcome": cinemorgue_outcome,
                "cinemorgue_outcome": cinemorgue_outcome, "manual_outcome": manual_outcome}
    return {"state": "conflict", "effective_outcome": None,
            "cinemorgue_outcome": cinemorgue_outcome, "manual_outcome": manual_outcome}

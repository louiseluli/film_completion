"""Point 1 of this round's third correction: imports the two
recoverable actor-page gaps the corrected source_absent_audit.py found
and this round's controller asked to be actually RECOVERED, not just
reported -- Young and Innocent (1937, tt0029811) via Pamela Carme's
own person page, and Diabolique (1955, tt0046911) via Vera Clouzot's.

Each case was independently verified before being listed here:
  - Pamela Carme (nm0138340): pinned-catalog primary_name matches
    exactly, birth/death years (1902-1995) match the person page's own
    text, and tt0029811 is directly among her known_for_titles.
  - Vera Clouzot (nm0167243): pinned-catalog primary_name matches
    (accented form), birth/death years (1913-1960) match the person
    page's own text, and tt0046911 is directly among her
    known_for_titles.
Both nconsts already have a 'matched' cinemorgue.person_matches row
(established by an earlier, unrelated pass) -- this script does not
invent an identity, it recovers a FILM LINK for an identity already
on record.

Uses cinemorgue_reconcile.populate_title_page_claims_for_titles's new
extra_person_page_ids parameter (added this round specifically for
this case) -- the EXISTING reconciliation pipeline, not a new
insertion path, so provenance (source_page_id, original_text_excerpt,
death_event_sources) is recorded exactly the same way every other
claim in this database is."""
from __future__ import annotations

import json

from pilot.identity_review import apply_reconciliation

CASES = [
    {
        "tconst": "tt0029811", "film": "Young and Innocent (1937)",
        "person_page_title": "Pamela Carme", "nconst": "nm0138340",
    },
    {
        "tconst": "tt0046911", "film": "Diabolique (1955)",
        "person_page_title": "Vera Clouzot", "nconst": "nm0167243",
    },
]


def _before_state(cur, tconst: str) -> dict:
    cur.execute("SELECT status FROM reporting.title_cinemorgue_status WHERE tconst=%s", (tconst,))
    row = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM cinemorgue.outcome_claims WHERE tconst=%s", (tconst,))
    claims = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM cinemorgue.death_events WHERE tconst=%s", (tconst,))
    events = cur.fetchone()[0]
    return {"status": row[0] if row else None, "outcome_claims": claims, "death_events": events}


def run(conn) -> dict:
    cur = conn.cursor()
    results = []
    for case in CASES:
        cur.execute(
            "SELECT id FROM cinemorgue.source_pages WHERE page_title=%s AND page_type='person'",
            (case["person_page_title"],),
        )
        row = cur.fetchone()
        if row is None:
            results.append({**case, "error": "person page not found in snapshot"})
            continue
        page_id = row[0]

        cur.execute(
            "SELECT 1 FROM cinemorgue.person_matches WHERE source_page_id=%s AND nconst=%s AND match_status='matched'",
            (page_id, case["nconst"]),
        )
        if cur.fetchone() is None:
            results.append({**case, "error": "person_matches row not found/not matched -- refusing to guess"})
            continue

        before = _before_state(cur, case["tconst"])
        diff = apply_reconciliation(conn, [case["tconst"]], extra_person_page_ids=[page_id])
        after = _before_state(cur, case["tconst"])

        cur.execute(
            "SELECT character_name, outcome_claimed, original_text_excerpt FROM cinemorgue.outcome_claims "
            "WHERE tconst=%s AND nconst=%s", (case["tconst"], case["nconst"]),
        )
        imported_claims = [{"character_name": c, "outcome_claimed": o, "excerpt": e} for c, o, e in cur.fetchall()]
        cur.execute(
            "SELECT character_name, canonical_outcome, finality, certainty, death_depiction FROM "
            "cinemorgue.death_events WHERE tconst=%s AND nconst=%s", (case["tconst"], case["nconst"]),
        )
        imported_events = [
            {"character_name": c, "canonical_outcome": o, "finality": f, "certainty": ce, "death_depiction": d}
            for c, o, f, ce, d in cur.fetchall()
        ]

        results.append({
            **case, "page_id": page_id, "before": before, "after": after,
            "reconcile_report": diff["reconcile_report"],
            "imported_claims": imported_claims, "imported_events": imported_events,
        })
    return {"cases": results}


if __name__ == "__main__":
    import os

    import psycopg2

    conn = psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
    report = run(conn)
    print(json.dumps(report, indent=2, default=str))

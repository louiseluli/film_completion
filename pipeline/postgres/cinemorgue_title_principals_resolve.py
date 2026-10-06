"""Second-tier Cinemorgue actor-identity resolution, for mentions the
knownForTitles method (cinemorgue_person_import.py) cannot resolve --
confirmed live: 0 of 216 pairs resolved for the first watched-first
batch, because knownForTitles is a person's own few MOST-NOTABLE
credits across their whole career, not this specific film's cast list.

This module checks a different, title-SPECIFIC signal instead: is the
mentioned name a normalized match for one of THIS title's own already-
canonical core.title_principals cast members (actor/actress)? Every
one of those people is already in core.persons -- they were imported
as part of the original watched-cohort import, which processes
title.principals for every requested tconst unconditionally. So unlike
the knownForTitles method, this one never imports a NEW person; it
only writes a resolution RECORD (cinemorgue.person_identity_candidates,
evidence_type='resolved_by_other_evidence') that the EXISTING, already-
tested resolve_actor_name() (cinemorgue_resolve.py) already knows how
to consult as its own authoritative fallback tier -- no change to that
already-tested resolution code at all; this is purely a new way of
populating evidence it already reads.

Why this needs normalization where resolve_actor_name's own exact-
match tier doesn't catch it: resolve_actor_name does a bare
`primary_name = %s` lookup. Cinemorgue's own page text and IMDb's
name.basics spelling can differ by accent, case, or whitespace even
for the exact same, already-known person -- exactly the gap
_normalize_person_name (shared with cinemorgue_person_import.py) was
built to close, scoped here to one title's own cast so a normalized
match is never a guess across the whole ~30k-person cohort, only
within the specific film's own credited actors.

IMPORTANT caveat, stated honestly rather than glossed over: IMDb
title_principals is a SELECTED-credits list (commonly the top ~10
billed), not every person who appeared in a film. A mentioned name
that matches nobody in this title's own principals is NOT proof the
person didn't appear -- it only means this specific signal has
nothing to offer; the mention stays genuinely unresolved, never
guessed."""
from __future__ import annotations

from dataclasses import dataclass, field

from pipeline.postgres.cinemorgue_person_import import _normalize_person_name

ACTOR_CATEGORIES = ("actor", "actress")


@dataclass
class TitlePrincipalsResolveReport:
    pairs_checked: int = 0
    unique_normalized_match: int = 0
    multiple_normalized_matches_ambiguous: int = 0
    no_normalized_match_among_principals: int = 0
    examples: list = field(default_factory=list)


def resolve_via_title_principals(conn, cinemorgue_snapshot_id: str, tconsts: list[str]) -> TitlePrincipalsResolveReport:
    """Bounded to an explicit tconst list, like every other step in
    this pipeline -- never an unscoped sweep. Only processes pairs NOT
    already resolved=true in person_identity_candidates (so this is
    safe to run after, and layered on top of, the knownForTitles pass
    without re-deciding what it already settled)."""
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT um.mentioned_name, tm.tconst
        FROM cinemorgue.unresolved_mentions um
        JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
        JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
        LEFT JOIN cinemorgue.person_identity_candidates pic
            ON pic.mentioned_name = um.mentioned_name AND pic.tconst = tm.tconst
        WHERE tm.tconst IS NOT NULL AND sp.snapshot_id = %s AND tm.tconst = ANY(%s)
          AND (pic.resolved IS NULL OR pic.resolved = false)
    """, (cinemorgue_snapshot_id, tconsts))
    pairs = cur.fetchall()
    report = TitlePrincipalsResolveReport(pairs_checked=len(pairs))

    # One query for every tconst's own principal cast, grouped --
    # bounded by the explicit tconst list, never the whole cohort.
    cur.execute("""
        SELECT tp.tconst, p.nconst, p.primary_name
        FROM core.title_principals tp
        JOIN core.persons p ON p.nconst = tp.nconst
        WHERE tp.tconst = ANY(%s) AND tp.category = ANY(%s)
    """, (tconsts, list(ACTOR_CATEGORIES)))
    principals_by_tconst: dict[str, list[tuple[str, str]]] = {}
    for tconst, nconst, primary_name in cur.fetchall():
        principals_by_tconst.setdefault(tconst, []).append((nconst, primary_name))

    candidate_rows = []  # (mentioned_name, tconst, candidate_nconst, candidate_count, evidence_type, resolved)
    for mentioned_name, tconst in pairs:
        normalized_mention = _normalize_person_name(mentioned_name)
        cast = principals_by_tconst.get(tconst, [])
        matches = [nconst for nconst, name in cast if _normalize_person_name(name) == normalized_mention]
        if len(matches) == 1:
            candidate_rows.append((mentioned_name, tconst, matches[0], 1, "resolved_by_other_evidence", True))
            report.unique_normalized_match += 1
            if len(report.examples) < 15:
                report.examples.append({"mentioned_name": mentioned_name, "tconst": tconst, "nconst": matches[0]})
        elif len(matches) > 1:
            # Genuinely ambiguous (more than one of this title's own
            # credited actors normalize-match the same mentioned name)
            # -- real for this cohort: two actors can share a name.
            # Routed to manual_review, never guessed.
            candidate_rows.append((mentioned_name, tconst, None, len(matches), "manual_review", False))
            report.multiple_normalized_matches_ambiguous += 1
        else:
            candidate_rows.append((mentioned_name, tconst, None, 0, "no_match_among_title_principals", False))
            report.no_normalized_match_among_principals += 1

    if candidate_rows:
        cur.executemany(
            "INSERT INTO cinemorgue.person_identity_candidates "
            "(mentioned_name, tconst, candidate_nconst, candidate_count, evidence_type, resolved) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (mentioned_name, tconst) DO UPDATE SET "
            "candidate_nconst=EXCLUDED.candidate_nconst, candidate_count=EXCLUDED.candidate_count, "
            "evidence_type=EXCLUDED.evidence_type, resolved=EXCLUDED.resolved, checked_at=now()",
            candidate_rows,
        )
    conn.commit()
    return report

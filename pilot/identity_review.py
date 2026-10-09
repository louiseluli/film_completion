"""Checkpoint C (continued): a manual review workflow for Cinemorgue
unresolved actor-name mentions, built on top of the existing
read-only pilot.manual_enrichment.get_unresolved_mentions_for_title
listing. Adds the missing write path: an explicit "confirm this
mention is nconst X" or "leave unresolved" decision, recorded durably
with revision history (personal.identity_corrections, migration 047)
-- entirely separate from cinemorgue.person_identity_candidates (an
explicitly recomputable automated-resolver CACHE that a future rerun
can legitimately overwrite) and from personal.manual_death_observations
/personal.character_assessments (death/survival facts and narrative
role, never identity).

A confirmed correction is written to BOTH tables: the durable,
revision-tracked personal.identity_corrections row (the real decision,
never silently overwritten), and an upsert into
cinemorgue.person_identity_candidates (resolved=true,
evidence_type='manual_review') so the EXISTING, already-tested
resolve_actor_name() (cinemorgue_resolve.py) picks it up on the very
next claims-reconciliation pass with zero changes to that code."""
from __future__ import annotations

import re

from pilot.manual_enrichment import get_unresolved_mentions_for_title

EXCERPT_RADIUS = 200


class IdentityReviewError(ValueError):
    pass


def _excerpt(raw_wikitext: str | None, needle: str, radius: int = EXCERPT_RADIUS) -> str | None:
    if not raw_wikitext or not needle:
        return None
    idx = raw_wikitext.find(needle)
    if idx == -1:
        return None
    start = max(0, idx - radius)
    end = min(len(raw_wikitext), idx + len(needle) + radius)
    return raw_wikitext[start:end]


def _actor_page_excerpt(wikitext: str | None, mentioned_name: str) -> str | None:
    """Prefers an excerpt around the mentioned name itself; falls back
    to a lead excerpt of the page when that exact string doesn't
    appear verbatim (common after following a redirect -- the target
    page's own bio text usually spells the name its own way, e.g. the
    accented "François Guétary" rather than the ASCII redirect-source
    "Francois Guetary"), so a found page is never reported as if it
    were empty just because the search string doesn't recur in it."""
    if not wikitext:
        return None
    return _excerpt(wikitext, mentioned_name) or wikitext[:400]


def _resolve_actor_page(cur, mentioned_name: str, max_hops: int = 3) -> tuple[str | None, str | None, str | None]:
    """Looks up a Cinemorgue page under this exact name and follows
    MediaWiki redirects -- confirmed real and previously unhandled:
    ~2,653 pages in the pinned snapshot are bare "#REDIRECT [[Target]]"
    stubs (accent variants like "Francois Guetary" -> "François
    Guétary", nicknames like "Rick Schroeder" -> "Ricky Schroder"),
    almost none of them classified page_type='person' at ingest time
    (searched 'unknown' too for exactly this reason) -- so a plain
    page_type='person' lookup would either miss them or, worse, show
    the redirect stub's own near-empty wikitext as if it were the
    actor's page. Bounded to max_hops to guard against a chain/loop.
    Returns (wikitext, final_page_title, redirected_from) -- all None
    if nothing is found; redirected_from is None if the lookup
    resolved directly, without following anything."""
    from pipeline.postgres.cinemorgue_parse import extract_redirect_target

    current_title = mentioned_name
    redirected_from = None
    for _ in range(max_hops):
        cur.execute(
            "SELECT raw_wikitext FROM cinemorgue.source_pages WHERE page_title=%s "
            "AND page_type IN ('person', 'unknown') LIMIT 1", (current_title,),
        )
        row = cur.fetchone()
        if row is None:
            return None, None, redirected_from
        wikitext = row[0]
        target = extract_redirect_target(wikitext)
        if target is None:
            return wikitext, current_title, redirected_from
        if redirected_from is None:
            redirected_from = mentioned_name
        current_title = target
    return None, None, redirected_from


def get_mention_review_context(cur, mention_id: int) -> dict:
    """Everything a reviewer needs for one unresolved mention: film/
    year, the original name and character as Cinemorgue recorded them,
    a film-page excerpt around the mention, an actor-page excerpt if a
    Cinemorgue person page with this exact name exists, every candidate
    identity on record with its evidence, and the current correction
    (if any)."""
    cur.execute(
        "SELECT um.mentioned_name, um.character_name, tm.tconst, sp.raw_wikitext "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE um.id = %s", (mention_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise IdentityReviewError(f"No unresolved mention {mention_id}")
    mentioned_name, character_name, tconst, film_wikitext = row

    cur.execute("SELECT primary_title, start_year FROM core.titles WHERE tconst=%s", (tconst,))
    primary_title, start_year = cur.fetchone()

    actor_page_wikitext, actor_page_title, actor_page_redirected_from = _resolve_actor_page(cur, mentioned_name)

    cur.execute(
        "SELECT candidate_nconst, candidate_count, evidence_type, resolved, checked_at "
        "FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
        (mentioned_name, tconst),
    )
    candidate_row = cur.fetchone()
    candidate = None
    if candidate_row:
        cnconst, count, evidence_type, resolved, checked_at = candidate_row
        candidate = {
            "nconst": cnconst, "primary_name": None, "candidate_count": count,
            "evidence_type": evidence_type, "resolved": resolved, "checked_at": checked_at,
        }
        if cnconst:
            cur.execute("SELECT primary_name FROM core.persons WHERE nconst=%s", (cnconst,))
            r = cur.fetchone()
            candidate["primary_name"] = r[0] if r else None

    current = get_current_correction(cur, mentioned_name, tconst)
    # If this mention_id still exists, reconciliation has (by
    # definition) not yet resolved this pair -- populate_claims/
    # populate_title_page_claims_for_titles delete and re-derive every
    # unresolved_mentions row for a title, so a successfully-applied
    # pair simply stops existing here. State is therefore always
    # 'not_applicable' or 'pending' at this call site, never 'applied'.
    recon = reconciliation_status(cur, mentioned_name, tconst)

    return {
        "mention_id": mention_id, "mentioned_name": mentioned_name, "character_name": character_name,
        "tconst": tconst, "primary_title": primary_title, "start_year": start_year,
        "film_page_excerpt": _excerpt(film_wikitext, mentioned_name),
        "actor_page_excerpt": _actor_page_excerpt(actor_page_wikitext, mentioned_name),
        "actor_page_found": actor_page_wikitext is not None,
        "actor_page_title": actor_page_title,
        "actor_page_redirected_from": actor_page_redirected_from,
        "candidate": candidate,
        "current_correction": current,
        "reconciliation_state": recon["state"],
    }


def list_mentions_for_review(cur, tconsts: list[str]) -> list[dict]:
    """The review queue for an explicit, bounded title list -- every
    currently-unresolved mention, each with its stored candidate
    evidence (if any) and current correction status, never an
    unbounded sweep of the whole Cinemorgue dataset."""
    cur.execute(
        "SELECT um.id, um.mentioned_name, um.character_name, tm.tconst, t.primary_title, t.start_year "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "JOIN core.titles t ON t.tconst = tm.tconst "
        "WHERE tm.tconst = ANY(%s) ORDER BY t.tconst, um.mentioned_name", (tconsts,),
    )
    rows = cur.fetchall()
    out = []
    for mention_id, mentioned_name, character_name, tconst, primary_title, start_year in rows:
        cur.execute(
            "SELECT candidate_nconst, candidate_count, evidence_type, resolved "
            "FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
            (mentioned_name, tconst),
        )
        c = cur.fetchone()
        candidate = (
            {"nconst": c[0], "candidate_count": c[1], "evidence_type": c[2], "resolved": c[3]} if c else None
        )
        current = get_current_correction(cur, mentioned_name, tconst)
        out.append({
            "mention_id": mention_id, "mentioned_name": mentioned_name, "character_name": character_name,
            "tconst": tconst, "primary_title": primary_title, "start_year": start_year,
            "candidate": candidate, "current_correction": current,
        })
    return out


_CORRECTION_COLUMNS = [
    "correction_id", "mentioned_name", "tconst", "resolution", "nconst",
    "note", "action", "supersedes_correction_id", "created_at",
]


def _reduce_to_current(rows: list[dict]) -> list[dict]:
    superseded_ids = {r["supersedes_correction_id"] for r in rows if r["supersedes_correction_id"]}
    latest: dict[tuple, dict] = {}
    for r in rows:
        if r["correction_id"] in superseded_ids:
            continue
        latest[(r["mentioned_name"], r["tconst"])] = r
    return [r for r in latest.values() if r["action"] != "undo"]


def get_current_correction(cur, mentioned_name: str, tconst: str) -> dict | None:
    cur.execute(
        f"SELECT {', '.join(_CORRECTION_COLUMNS)} FROM personal.identity_corrections "
        "WHERE mentioned_name=%s AND tconst=%s ORDER BY correction_id", (mentioned_name, tconst),
    )
    rows = [dict(zip(_CORRECTION_COLUMNS, row, strict=True)) for row in cur.fetchall()]
    current = _reduce_to_current(rows)
    return current[0] if current else None


def _sync_candidate_cache_resolved(cur, mentioned_name: str, tconst: str, nconst: str) -> None:
    cur.execute(
        "INSERT INTO cinemorgue.person_identity_candidates "
        "(mentioned_name, tconst, candidate_nconst, candidate_count, evidence_type, resolved) "
        "VALUES (%s, %s, %s, 1, 'manual_review', true) ON CONFLICT (mentioned_name, tconst) DO UPDATE SET "
        "candidate_nconst=EXCLUDED.candidate_nconst, candidate_count=1, evidence_type='manual_review', "
        "resolved=true, checked_at=now()",
        (mentioned_name, tconst, nconst),
    )


def confirm_identity(
    cur, mentioned_name: str, tconst: str, nconst: str, *, note: str | None = None,
    supersedes_correction_id: int | None = None,
) -> int:
    """Records a durable, revision-tracked human decision AND syncs
    cinemorgue.person_identity_candidates so the existing claims
    pipeline (cinemorgue_resolve.resolve_actor_name) picks it up on
    its next run -- never changes that already-tested resolution code
    itself. This writes the CACHE layer only: the mention still shows
    in unresolved_mentions, and no outcome_claims/death_events exist
    for it, until a reconciliation pass actually runs for this tconst
    (see apply_reconciliation / reconciliation_status) -- confirming an
    identity is not the same as the film being enriched."""
    cur.execute("SELECT 1 FROM core.persons WHERE nconst=%s", (nconst,))
    if cur.fetchone() is None:
        raise IdentityReviewError(f"Unknown nconst {nconst!r} -- must be a real core.persons identity.")
    action = "edit" if supersedes_correction_id is not None else "create"
    cur.execute(
        "INSERT INTO personal.identity_corrections (mentioned_name, tconst, resolution, nconst, note, "
        "action, supersedes_correction_id) VALUES (%s, %s, 'confirmed', %s, %s, %s, %s) "
        "RETURNING correction_id",
        (mentioned_name, tconst, nconst, note, action, supersedes_correction_id),
    )
    correction_id = cur.fetchone()[0]
    _sync_candidate_cache_resolved(cur, mentioned_name, tconst, nconst)
    return correction_id


def leave_unresolved(
    cur, mentioned_name: str, tconst: str, *, note: str | None = None,
    supersedes_correction_id: int | None = None,
) -> int:
    """Records an explicit "reviewed, no identifiable match" decision.
    Deliberately does NOT touch cinemorgue.person_identity_candidates
    at all -- leaving a mention unresolved must never create or imply
    an identity link, and must never mark the cache resolved."""
    action = "edit" if supersedes_correction_id is not None else "create"
    cur.execute(
        "INSERT INTO personal.identity_corrections (mentioned_name, tconst, resolution, note, action, "
        "supersedes_correction_id) VALUES (%s, %s, 'left_unresolved', %s, %s, %s) RETURNING correction_id",
        (mentioned_name, tconst, note, action, supersedes_correction_id),
    )
    return cur.fetchone()[0]


def undo_correction(cur, correction_id: int) -> int:
    """Reverts BOTH layers: records the undo as a new row (history is
    never deleted), and -- this is the part a cache-only undo would
    miss -- also reverts cinemorgue.person_identity_candidates back to
    unresolved. Without this second step, a reconciliation pass run
    AFTER the undo would still read the stale resolved=true cache row
    and silently re-create the exact claim/event the human just
    retracted, making Undo a lie in the UI while the underlying
    pipeline kept using the old identity. The automated resolvers'
    own evidence is not restored here -- that cache is recomputable by
    rerunning them, which is their job, not this one's."""
    cur.execute(
        "SELECT mentioned_name, tconst FROM personal.identity_corrections WHERE correction_id=%s",
        (correction_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise IdentityReviewError(f"No correction {correction_id}")
    mentioned_name, tconst = row
    cur.execute(
        "INSERT INTO personal.identity_corrections (mentioned_name, tconst, resolution, action, "
        "supersedes_correction_id) VALUES (%s, %s, 'left_unresolved', 'undo', %s) RETURNING correction_id",
        (mentioned_name, tconst, correction_id),
    )
    new_id = cur.fetchone()[0]
    cur.execute(
        "UPDATE cinemorgue.person_identity_candidates SET resolved=false, candidate_nconst=NULL, "
        "candidate_count=0, evidence_type='manual_review', checked_at=now() "
        "WHERE mentioned_name=%s AND tconst=%s AND resolved=true", (mentioned_name, tconst),
    )
    return new_id


def reconciliation_status(cur, mentioned_name: str, tconst: str) -> dict:
    """Whether a confirmed correction has actually been PICKED UP by a
    reconciliation pass yet, as distinct from merely being recorded.
    The signal: a resolved pair's mentioned_name/tconst still appearing
    in cinemorgue.unresolved_mentions means reconciliation has not
    (yet) re-derived claims for it -- populate_claims/
    populate_title_page_claims_for_titles are the only things that
    remove a row from that table, and they only do it by actually
    resolving the name via resolve_actor_name. 'pending' is an honest
    state, not an error -- this cache-sync step and the reconciliation
    step are deliberately separate so a confirm never has to block on a
    full title reprocess."""
    current = get_current_correction(cur, mentioned_name, tconst)
    if current is None or current["resolution"] != "confirmed":
        return {"state": "not_applicable", "current_correction": current}
    cur.execute(
        "SELECT 1 FROM cinemorgue.unresolved_mentions um JOIN cinemorgue.source_pages sp "
        "ON sp.id = um.source_page_id JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE um.mentioned_name = %s AND tm.tconst = %s LIMIT 1", (mentioned_name, tconst),
    )
    still_pending = cur.fetchone() is not None
    nconst = current["nconst"]
    cur.execute(
        "SELECT claim_id FROM cinemorgue.outcome_claims WHERE nconst=%s AND tconst=%s", (nconst, tconst),
    )
    claim_ids = [r[0] for r in cur.fetchall()]
    cur.execute(
        "SELECT event_id, character_name, certainty, canonical_outcome FROM cinemorgue.death_events "
        "WHERE nconst=%s AND tconst=%s", (nconst, tconst),
    )
    events = [
        {"event_id": r[0], "character_name": r[1], "certainty": r[2], "canonical_outcome": r[3]}
        for r in cur.fetchall()
    ]
    return {
        "state": "pending" if still_pending else "applied",
        "current_correction": current,
        "attributed_claim_ids": claim_ids,
        "attributed_events": events,
    }


def apply_reconciliation(conn, tconsts: list[str], *, extra_person_page_ids: list[int] | None = None) -> dict:
    """The working, explicit way to turn confirmed identity
    corrections (or a parser/classification fix) into actual enriched
    claims/events/coverage -- bounded to an explicit tconst list, never
    a sweep. Thin wrapper around the EXISTING, already-tested
    cinemorgue_reconcile.populate_title_page_claims_for_titles,
    recording a before/after diff so the effect of applying it is
    visible, not just asserted. extra_person_page_ids passes straight
    through -- see that function's own docstring for the recoverable-
    gap case it exists for (a verified person-page claim with no
    pre-existing title-page match or outcome_claims row to auto-
    discover from)."""
    from pipeline.postgres.cinemorgue_reconcile import populate_title_page_claims_for_titles

    cur = conn.cursor()

    def _snapshot():
        cur.execute(
            "SELECT tconst, status FROM reporting.title_cinemorgue_status WHERE tconst = ANY(%s)", (tconsts,),
        )
        status = dict(cur.fetchall())
        cur.execute(
            "SELECT tconst, COUNT(*) FROM cinemorgue.outcome_claims WHERE tconst = ANY(%s) GROUP BY tconst",
            (tconsts,),
        )
        claims = dict(cur.fetchall())
        cur.execute(
            "SELECT tconst, COUNT(*) FROM cinemorgue.death_events WHERE tconst = ANY(%s) GROUP BY tconst",
            (tconsts,),
        )
        events = dict(cur.fetchall())
        return {"status": status, "claims": claims, "events": events}

    before = _snapshot()
    report = populate_title_page_claims_for_titles(conn, tconsts, extra_person_page_ids=extra_person_page_ids)
    after = _snapshot()
    return {"tconsts": tconsts, "before": before, "after": after, "reconcile_report": report}


_DISAMBIGUATION_SUFFIX_RE = re.compile(r"\s*\((?:[IVXLCDM]+|\d+)\)\s*$")


def _strip_disambiguation_suffix(name: str) -> str | None:
    """Cinemorgue mentions sometimes carry an IMDb-style disambiguator
    ("Don Lynch (II)") when the site itself needed to tell two same-
    named people apart. IMDb's own name.basics primaryName field never
    includes that suffix -- it disambiguates by nconst instead -- so
    searching the full mentioned string finds nothing even when the
    base name has real candidates (confirmed: "Don Lynch (II)" finds 0
    in the pinned catalog; "Don Lynch" alone finds 7, several plausibly
    period-appropriate). Returns the suffix-stripped name, or None if
    there was no such suffix to strip."""
    stripped = _DISAMBIGUATION_SUFFIX_RE.sub("", name)
    return stripped if stripped != name else None


def search_pinned_name_basics(name_basics_path: str, index_path: str, mentioned_name: str) -> list[dict]:
    """Reaches people who exist on IMDb but aren't in core.persons or
    this title's own title.principals -- the actual gap the automated
    knownForTitles resolver reports as "name candidates exist but none
    has this tconst in their own knownFor" (184 of 210 mentions in
    batch 5 fall exactly here). Queries the snapshot-keyed index
    (name_basics_index.py) over the FULL ~13M-person pinned catalog,
    not the watched-cohort-scoped core.persons table -- every
    candidate with this normalized name is returned, including ones
    whose knownForTitles doesn't include this specific film, so a
    reviewer can disambiguate by birth year/professions/other known
    titles instead of being limited to what the automated tier already
    ruled out. A missing title.principals credit never blocks this
    path. Indexed: ~0.5ms per call once the index exists (built once,
    lazily, on first use -- the same ~20-30s a full unindexed scan
    always cost), vs. ~22s for a scan-per-call against the real
    13M-row catalog.

    If the mentioned name as written finds nothing AND it carries an
    IMDb-style disambiguation suffix, also searches the base name --
    the suffix alone is never enough to pick which of the resulting
    candidates is correct, so each one here is tagged accordingly
    (matched_via='base_name_disambiguation_suffix_stripped') rather
    than silently presented as if it matched the mention exactly. The
    original mentioned_name is never altered or lost -- only the
    search uses the stripped form."""
    from pipeline.postgres.name_basics_index import search_index

    candidates = search_index(index_path, name_basics_path, mentioned_name)
    if candidates:
        for c in candidates:
            c["matched_via"] = "exact"
        return candidates

    base_name = _strip_disambiguation_suffix(mentioned_name)
    if base_name:
        base_candidates = search_index(index_path, name_basics_path, base_name)
        for c in base_candidates:
            c["matched_via"] = "base_name_disambiguation_suffix_stripped"
        return base_candidates

    return candidates


def inspect_pinned_nconst(cur, name_basics_path: str, index_path: str, nconst: str) -> dict | None:
    """Looks up ONE specific nconst a reviewer has already found (e.g.
    on imdb.com itself, for an alias/married-name/spelling difference
    beyond what normalization catches) directly against the pinned
    catalog, so its canonical identity can be inspected BEFORE
    importing -- never imports blind off of an entered id string.
    Also reports whether this person is already in core.persons, since
    that changes what confirm_identity vs. import_and_confirm_identity
    needs to do."""
    from pipeline.postgres.name_basics_index import lookup_nconst_index

    identity = lookup_nconst_index(index_path, name_basics_path, nconst)
    if identity is None:
        return None
    cur.execute("SELECT 1 FROM core.persons WHERE nconst=%s", (nconst,))
    identity["already_in_core_persons"] = cur.fetchone() is not None
    return identity


def import_and_confirm_identity(
    conn, name_basics_path: str, index_path: str, mentioned_name: str, tconst: str, nconst: str, snapshot_id: str, *,
    note: str | None = None, supersedes_correction_id: int | None = None,
) -> dict:
    """The missing-person counterpart to confirm_identity: for a
    reviewer-verified nconst that is NOT yet in core.persons (so plain
    confirm_identity's core.persons existence check would reject it).
    Validates the identity against the pinned name.basics catalog
    first -- never creates a person from a Cinemorgue name string
    alone -- then imports through the SAME provenance-aware path
    cinemorgue_person_import.py already uses
    (cinemorgue.person_import_provenance, insert-once/
    reconfirm-on-rerun), storing IMDb's own canonical primary_name
    exactly as name.basics spells it, never the Cinemorgue-side search
    term. Finishes with the identical identity_corrections + candidate-
    cache sync confirm_identity performs, so both entry points leave
    the system in the same state."""
    from pipeline.postgres.cinemorgue_person_import import IMPORTER_VERSION

    cur = conn.cursor()
    identity = inspect_pinned_nconst(cur, name_basics_path, index_path, nconst)
    if identity is None:
        raise IdentityReviewError(
            f"{nconst!r} is not in the pinned IMDb name.basics snapshot -- cannot import an unverifiable identity."
        )

    if not identity["already_in_core_persons"]:
        cur.execute(
            "INSERT INTO provenance.imdb_snapshots (snapshot_id, downloaded_at, import_status) "
            "VALUES (%s, now(), 'complete') ON CONFLICT (snapshot_id) DO NOTHING", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO core.persons (nconst, primary_name, birth_year, death_year, snapshot_id) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (nconst) DO NOTHING",
            (nconst, identity["primary_name"], identity["birth_year"], identity["death_year"], snapshot_id),
        )
        for rank, profession in enumerate(identity["professions"]):
            cur.execute(
                "INSERT INTO core.person_professions (nconst, profession, rank) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING", (nconst, profession, rank),
            )
        cur.execute(
            "INSERT INTO cinemorgue.person_import_provenance "
            "(nconst, import_source, source_snapshot, evidence_type, evidence_tconst, "
            "evidence_mentioned_name, importer_version) "
            "VALUES (%s, 'manual_identity_review', %s, 'manual_identity_review', %s, %s, %s) "
            "ON CONFLICT (nconst) DO UPDATE SET last_confirmed_at = now()",
            (nconst, snapshot_id, tconst, mentioned_name, IMPORTER_VERSION),
        )

    correction_id = confirm_identity(
        cur, mentioned_name, tconst, nconst, note=note, supersedes_correction_id=supersedes_correction_id,
    )
    return {"correction_id": correction_id, "imported_new_person": not identity["already_in_core_persons"], "identity": identity}

"""Reusable Wikidata cast-member (P161) identity-resolution pipeline
for Cinemorgue unresolved actor-name mentions.

Confirmed real and valuable (watched-first batch 5): a film's own
Wikidata item frequently documents cast members IMDb's own
title.principals never selected (community-maintained, especially for
notable genre films -- Once Upon a Time in the West's Wikidata item
alone accounted for 14 of 28 resolutions in one run), and each cast
member's own Wikidata item often carries P345 (IMDb ID) directly --
real, title-specific, independently-sourced identity evidence, never a
bare name guess.

Boundaries this module exists to enforce, each corresponding to a
mistake the first one-off version of this method made:
  - Evidence is PERSISTED (enrichment.wikidata_cast_statements,
    migration 048) before it is ever used to resolve anything. The
    first version's SPARQL responses lived only in scratchpad JSON
    that got deleted, leaving free-text notes as the only surviving
    trace.
  - Wikidata cast membership is SUPPLEMENTAL evidence toward an
    identity decision -- it is never written into any table presented
    as IMDb-sourced credits, and IMDb stays canonical for the person's
    own name/identifiers.
  - name.basics catalog membership validates that an nconst is a REAL
    PERSON with that name -- it says nothing about whether they were
    in a specific film. Only the Wikidata P161 statement is evidence
    of film membership. Earlier confirmation notes phrased catalog
    uniqueness as "independent corroboration" of the film credit,
    which overstated it; this module's generated notes don't repeat
    that.
  - A conflict (two DIFFERENT Wikidata persons both named-matching the
    same mention, with different P345 values) is flagged, never
    silently resolved by picking one.
  - Profession implausibility is surfaced as a review flag, not used
    to drop a candidate -- a credited cameo by a director, writer, or
    crew member is real and not something this method gets to rule
    out on its own.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field

WIKIDATA_SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"
USER_AGENT = "FilmCompletionPersonalProject/1.0 (bounded identity-resolution research)"

RANK_URI_TO_LABEL = {
    "http://wikiba.se/ontology#PreferredRank": "preferred",
    "http://wikiba.se/ontology#NormalRank": "normal",
    "http://wikiba.se/ontology#DeprecatedRank": "deprecated",
}

_DISAMBIGUATION_SUFFIX_RE = re.compile(r"\s*\((?:[IVXLCDM]+|\d+)\)\s*$")


def _strip_disambiguation_suffix(name: str) -> str:
    return _DISAMBIGUATION_SUFFIX_RE.sub("", name)


def _qid_from_uri(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def fetch_cast_statements(film_qids: list[str], *, timeout: float = 90.0) -> list[dict]:
    """One bounded SPARQL query against Wikidata's public endpoint for
    an explicit list of film QIDs -- never an unscoped sweep. Returns
    the raw parsed SPARQL JSON bindings verbatim; the caller persists
    these before using them for anything (see persist_cast_statements)."""
    values = " ".join(f"wd:{q}" for q in film_qids)
    query = f"""
    SELECT ?film ?castStatement ?cast ?castLabel ?rank ?imdbId ?role ?roleLabel WHERE {{
      VALUES ?film {{ {values} }}
      ?film p:P161 ?castStatement .
      ?castStatement ps:P161 ?cast ;
                      wikibase:rank ?rank .
      OPTIONAL {{ ?castStatement pq:P453 ?role . }}
      OPTIONAL {{ ?cast wdt:P345 ?imdbId . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
    }}
    """
    url = WIKIDATA_SPARQL_ENDPOINT + "?" + urllib.parse.urlencode({"query": query, "format": "json"})
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    return data["results"]["bindings"]


def persist_cast_statements(conn, bindings: list[dict], tconst_by_qid: dict[str, str], query_label: str) -> int:
    """Writes every binding as its own row -- append-only, never
    upserted. A rerun for the same film adds new rows with a fresh
    retrieved_at instead of overwriting or backdating what's already
    on record, so the evidence log always shows what was actually
    fetched and when. Bindings for a film QID not in tconst_by_qid are
    skipped (defensive: never guess a tconst)."""
    cur = conn.cursor()
    rows = []
    for b in bindings:
        film_qid = _qid_from_uri(b["film"]["value"])
        tconst = tconst_by_qid.get(film_qid)
        if tconst is None:
            continue
        person_qid = _qid_from_uri(b["cast"]["value"])
        rank_uri = b.get("rank", {}).get("value")
        rows.append((
            tconst, film_qid, b.get("castStatement", {}).get("value"),
            person_qid, b.get("castLabel", {}).get("value"),
            b.get("imdbId", {}).get("value"),
            _qid_from_uri(b["role"]["value"]) if "role" in b else None,
            b.get("roleLabel", {}).get("value"),
            RANK_URI_TO_LABEL.get(rank_uri, rank_uri),
            query_label, json.dumps(b),
        ))
    if rows:
        cur.executemany(
            "INSERT INTO enrichment.wikidata_cast_statements "
            "(tconst, film_qid, cast_statement_id, person_qid, person_label, nconst, "
            "character_qid, character_label, statement_rank, query_label, raw_binding) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows,
        )
    conn.commit()
    return len(rows)


_STATEMENT_COLUMNS = ("tconst", "person_qid", "person_label", "nconst", "character_label", "statement_rank", "retrieved_at")


def _dedupe_and_validate_statements(rows: list[dict]) -> list[dict]:
    """The single eligibility rule shared by find_candidate_matches
    (identity resolution) and actor_filmography.get_actor_filmography
    (filmography membership) -- previously each had its own ad hoc
    'most recent fetch per (tconst, person_qid)' query with no rank or
    conflict check at all, which is exactly how a real production bug
    slipped through: Wikidata's Q320167 ("Raekwon") carries P345
    statements for BOTH the actual rapper (nm0706095) and an unrelated
    person (nm6665844) at the SAME retrieval, and the old `DISTINCT ON`
    query silently picked whichever one Postgres happened to return
    first -- batch 9 confirmed the wrong one as a result (correction_id
    166, since corrected).

    `rows` must already be restricted to statement_rank != 'deprecated'
    by the caller's own WHERE clause (a deprecated rank is Wikidata's
    own retraction signal -- it stays visible in the data but is no
    longer asserted, so it must never be treated as valid evidence).
    This groups the remaining rows by (tconst, person_qid), keeps only
    the most recent retrieved_at within each group, and DROPS the
    whole group -- never guesses one -- if that latest retrieval
    carries more than one distinct non-null nconst for the same
    Wikidata person. That is an invalid/conflicting identifier mapping
    on Wikidata's own side, not something this pipeline is in a
    position to adjudicate."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["tconst"], r["person_qid"])].append(r)
    eligible = []
    for members in groups.values():
        latest = max(m["retrieved_at"] for m in members)
        latest_members = [m for m in members if m["retrieved_at"] == latest]
        distinct_nconsts = {m["nconst"] for m in latest_members if m["nconst"]}
        if len(distinct_nconsts) > 1:
            continue
        eligible.append(latest_members[0])
    return eligible


def eligible_cast_statements_for_titles(cur, tconsts: list[str]) -> dict[str, list[dict]]:
    """Every Wikidata cast statement eligible to be used as evidence
    for these titles, keyed by tconst -- see
    _dedupe_and_validate_statements for the eligibility rule."""
    cur.execute(
        "SELECT tconst, person_qid, person_label, nconst, character_label, statement_rank, retrieved_at "
        "FROM enrichment.wikidata_cast_statements WHERE tconst = ANY(%s) AND statement_rank != 'deprecated'",
        (tconsts,),
    )
    rows = [dict(zip(_STATEMENT_COLUMNS, row, strict=True)) for row in cur.fetchall()]
    by_tconst: dict[str, list[dict]] = defaultdict(list)
    for r in _dedupe_and_validate_statements(rows):
        by_tconst[r["tconst"]].append(r)
    return by_tconst


def eligible_cast_statements_for_person(cur, nconst: str) -> list[dict]:
    """Every Wikidata cast statement eligible to be used as filmography
    evidence for this exact nconst. Looks up the FULL (tconst,
    person_qid) groups this nconst appears in first -- never filters
    by nconst up front -- so a conflicting second nconst on the same
    Wikidata person is actually seen and the group correctly excluded,
    rather than silently invisible because it doesn't match the WHERE
    clause. See _dedupe_and_validate_statements for the shared rule."""
    cur.execute(
        "SELECT DISTINCT tconst, person_qid FROM enrichment.wikidata_cast_statements WHERE nconst = %s", (nconst,),
    )
    pairs = cur.fetchall()
    if not pairs:
        return []
    tconsts = sorted({t for t, _ in pairs})
    person_qids = sorted({q for _, q in pairs})
    cur.execute(
        "SELECT tconst, person_qid, person_label, nconst, character_label, statement_rank, retrieved_at "
        "FROM enrichment.wikidata_cast_statements WHERE tconst = ANY(%s) AND person_qid = ANY(%s) "
        "AND statement_rank != 'deprecated'",
        (tconsts, person_qids),
    )
    rows = [dict(zip(_STATEMENT_COLUMNS, row, strict=True)) for row in cur.fetchall()]
    return [r for r in _dedupe_and_validate_statements(rows) if r["nconst"] == nconst]


@dataclass
class CastMatchCandidate:
    mentioned_name: str
    tconst: str
    hits: list[dict] = field(default_factory=list)   # each: {person_qid, person_label, nconst, statement_rank, character_label}
    distinct_nconsts: set = field(default_factory=set)
    conflict: bool = False             # multiple DIFFERENT nconsts matched -- never auto-confirm
    matched_via: str = "exact"         # 'exact' | 'base_name_disambiguation_suffix_stripped'


def find_candidate_matches(cur, tconsts: list[str]) -> list[CastMatchCandidate]:
    """Cross-references ELIGIBLE, PERSISTED enrichment.wikidata_cast_statements
    (see eligible_cast_statements_for_titles) against currently-
    unresolved Cinemorgue mentions for an explicit tconst list --
    reads only what's already on record, never fetches live. Returns
    EVERY match found, including conflicts and statements with no
    attached nconst -- the caller decides what's safe to act on."""
    cur.execute("""
        SELECT DISTINCT um.mentioned_name, tm.tconst
        FROM cinemorgue.unresolved_mentions um
        JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
        JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
        WHERE tm.tconst = ANY(%s)
    """, (tconsts,))
    unresolved = cur.fetchall()
    if not unresolved:
        return []

    by_tconst = eligible_cast_statements_for_titles(cur, tconsts)

    results = []
    for mentioned_name, tconst in unresolved:
        base = _strip_disambiguation_suffix(mentioned_name)
        exact_hits = [s for s in by_tconst.get(tconst, []) if s["person_label"] == mentioned_name]
        matched_via = "exact"
        hits = exact_hits
        if not hits and base != mentioned_name:
            hits = [s for s in by_tconst.get(tconst, []) if s["person_label"] == base]
            matched_via = "base_name_disambiguation_suffix_stripped"
        if not hits:
            continue
        distinct_nconsts = {h["nconst"] for h in hits if h["nconst"]}
        results.append(CastMatchCandidate(
            mentioned_name=mentioned_name, tconst=tconst, hits=hits,
            distinct_nconsts=distinct_nconsts, conflict=len(distinct_nconsts) > 1,
            matched_via=matched_via,
        ))
    return results


def profession_review_flag(identity: dict | None) -> str | None:
    """A non-blocking review signal, never a filter -- a credited
    cameo by someone whose primary IMDb profession isn't actor/actress
    is real and documented elsewhere; this only surfaces it for a
    human to weigh, it never excludes the candidate."""
    if identity is None:
        return "nconst not found in the pinned name.basics catalog"
    if not any(p in ("actor", "actress") for p in identity.get("professions", [])):
        return f"primary IMDb profession(s) {identity.get('professions')} don't include actor/actress -- still possible (e.g. a cameo), review before confirming"
    return None

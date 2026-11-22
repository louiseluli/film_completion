"""Cross-film identity review queue for the watched cohort's unresolved
Cinemorgue actor mentions.

pilot.identity_review already handles ONE film at a time (confirm / leave
unresolved / undo, durably, in personal.identity_corrections). What was
missing is the cohort-wide view: which of the ~1,200 unresolved mentions
can a person actually settle in one look, and why can't the rest be.

classify_identity_queue() classifies EVERY unresolved mention in the
watched cohort (never a sample -- the earlier reason report covered only
500 of 1,194) into exactly one tier, from this mention's own evidence:

  reviewed_confirmed / reviewed_left_unresolved
      a human decision already exists (personal.identity_corrections).
  ambiguous_character_attribution
      the Cinemorgue claim itself names several characters ("A / B");
      which person owns which death is not decidable from a name.
  no_name_candidate
      no person of that name exists in the pinned IMDb catalog -- needs
      outside evidence (stage name, spelling variant).
  no_plausible_candidate
      people of that name exist but none is a plausible actor for this
      film (not an actor/actress, or born after / died well before it).
  multiple_plausible_candidates
      two or more plausible same-named actors -- a human must choose.
  candidate_age_unverifiable
      exactly one plausible same-named actor, but IMDb has no birth year
      to rule out a same-named younger/older person.
  actionable_unique_plausible
      exactly one plausible actor with a known birth year that fits the
      film's year.
  actionable_corroborated
      the above, AND an independent source (identifier-verified Wikidata
      cast statements for this film) lists that same nconst in the cast.

Only the two actionable tiers are proposed for one-click review; the
decision itself is always a human's, through the existing confirm /
leave-unresolved / undo endpoints. This module is read-only: IMDb stays
canonical for identity, and nothing here writes an identity.
"""
from __future__ import annotations

import re
from collections import Counter

from pilot.media import type_label
from pilot.identity_review import (
    _CORRECTION_COLUMNS, _reduce_to_current, _resolve_actor_page, get_mention_review_context,
)

_IMDB_NAME_LINK_RE = re.compile(r"imdb\.com/name/(nm\d+)")

ACTOR_PROFESSIONS = {"actor", "actress"}
ACTIONABLE_TIERS = ("actionable_corroborated", "actionable_unique_plausible")
ALL_TIERS = (
    "actionable_corroborated", "actionable_unique_plausible", "candidate_age_unverifiable",
    "multiple_plausible_candidates", "no_plausible_candidate", "no_name_candidate",
    "ambiguous_character_attribution", "reviewed_confirmed", "reviewed_left_unresolved",
)


def _norm(name: str) -> str:
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def assess_candidate(candidate: dict, film_year: int | None) -> dict:
    """Plausibility of ONE same-named IMDb person for a film of
    `film_year`. Reasons are returned, never just a boolean, so the UI
    can show exactly why a candidate is or isn't plausible."""
    professions = {p.lower() for p in (candidate.get("professions") or [])}
    birth, death = candidate.get("birth_year"), candidate.get("death_year")
    reasons: list[str] = []
    profession_ok = bool(professions & ACTOR_PROFESSIONS)
    reasons.append("credited as actor/actress on IMDb" if profession_ok
                   else f"IMDb professions {sorted(professions) or 'none listed'} do not include actor/actress")
    if film_year is None:
        age_status = "unknown"
        reasons.append("film year unknown")
    elif birth is None:
        age_status = "unknown"
        reasons.append("no IMDb birth year to check against the film year")
    elif birth > film_year:
        age_status = "implausible"
        reasons.append(f"born {birth}, after the film ({film_year})")
    elif death is not None and death < film_year - 1:
        age_status = "implausible"
        reasons.append(f"died {death}, before the film ({film_year})")
    else:
        age_status = "ok"
        reasons.append(f"born {birth}" + (f", died {death}" if death else "") + f" -- fits a {film_year} film")
    return {
        "profession_ok": profession_ok, "age_status": age_status,
        "plausible": profession_ok and age_status != "implausible",
        "verified_age": age_status == "ok", "reasons": reasons,
    }


def tier_for(candidates: list[dict], assessments: list[dict], corroborated: set[str], character_name: str | None,
             current_correction: dict | None) -> tuple[str, str]:
    """(tier, one-line reason). Pure function of the evidence, so it is
    testable without a database."""
    if current_correction:
        if current_correction["resolution"] == "confirmed":
            return "reviewed_confirmed", "a human already confirmed an identity for this mention"
        return "reviewed_left_unresolved", "a human already reviewed this mention and left it unresolved"
    if character_name and "/" in character_name:
        return "ambiguous_character_attribution", "the claim names several characters; ownership is not decidable from a name"
    if not candidates:
        return "no_name_candidate", "no person with this name in the pinned IMDb catalog"
    plausible = [i for i, a in enumerate(assessments) if a["plausible"]]
    if not plausible:
        return "no_plausible_candidate", f"{len(candidates)} same-named people, none a plausible actor for this film"
    if len(plausible) > 1:
        return "multiple_plausible_candidates", f"{len(plausible)} plausible same-named actors; a human must choose"
    only = plausible[0]
    if not assessments[only]["verified_age"]:
        return "candidate_age_unverifiable", "one plausible actor, but no birth year to rule out a namesake"
    if candidates[only]["nconst"] in corroborated:
        return "actionable_corroborated", "one plausible actor, also listed in this film's Wikidata cast statements"
    return "actionable_unique_plausible", "exactly one plausible actor whose birth year fits the film"


def _mentions(cur) -> list[tuple]:
    cur.execute(
        "SELECT DISTINCT ON (um.mentioned_name, tm.tconst) um.id, um.mentioned_name, um.character_name, tm.tconst, "
        "t.primary_title, t.start_year, t.title_type FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "JOIN core.titles t ON t.tconst = tm.tconst "
        "WHERE EXISTS (SELECT 1 FROM personal.watch_sessions ws WHERE ws.tconst = tm.tconst) "
        "ORDER BY um.mentioned_name, tm.tconst, um.id",
    )
    return cur.fetchall()


def _wikidata_cast(cur) -> dict[str, set[str]]:
    cur.execute("SELECT tconst, nconst FROM enrichment.wikidata_cast_statements WHERE nconst IS NOT NULL")
    out: dict[str, set[str]] = {}
    for tconst, nconst in cur.fetchall():
        out.setdefault(tconst, set()).add(nconst)
    return out


class _Preloaded:
    """Per-run lookups loaded once, so classifying ~1,200 mentions is a
    handful of queries instead of several per mention."""

    def __init__(self, cur):
        cur.execute("SELECT nconst, primary_name, birth_year, death_year FROM core.persons")
        self.persons = cur.fetchall()
        self.core_nconsts = {r[0] for r in self.persons}
        self.by_name: dict[str, list[tuple]] = {}
        for row in self.persons:
            self.by_name.setdefault(row[1].lower(), []).append(row)
        cur.execute("SELECT nconst, profession FROM core.person_professions ORDER BY nconst, rank")
        self.professions: dict[str, list[str]] = {}
        for nconst, profession in cur.fetchall():
            self.professions.setdefault(nconst, []).append(profession)
        cur.execute(
            f"SELECT {', '.join(_CORRECTION_COLUMNS)} FROM personal.identity_corrections ORDER BY correction_id",
        )
        rows = [dict(zip(_CORRECTION_COLUMNS, r, strict=True)) for r in cur.fetchall()]
        self.corrections = {(r["mentioned_name"], r["tconst"]): r for r in _reduce_to_current(rows)}
        self.wikidata_cast = _wikidata_cast(cur)


def _catalog_candidates(pre: _Preloaded, search, mentioned_name: str) -> list[dict]:
    """Same-named people: the pinned IMDb catalog first (the full
    ~13M-person file), then core.persons by exact name, merged by nconst.
    The core.persons pass finds nobody the catalog missed in production;
    it keeps the queue working on a catalog-less database."""
    found = {c["nconst"]: dict(c) for c in (search(mentioned_name) or [])}
    for nconst, primary_name, birth, death in pre.by_name.get(mentioned_name.lower(), []):
        if nconst not in found:
            found[nconst] = {
                "nconst": nconst, "primary_name": primary_name, "birth_year": birth, "death_year": death,
                "professions": pre.professions.get(nconst, []), "known_for_titles": [],
                "matched_via": "core_persons",
            }
    for c in found.values():
        c["already_in_core_persons"] = c["nconst"] in pre.core_nconsts
    return list(found.values())


def classify_identity_queue(cur, search, *, wikidata_cast: dict | None = None) -> list[dict]:
    """One classified row per unresolved mention in the watched cohort --
    the FULL queue. `search(name) -> [candidate dicts]` is injected (the
    pinned name.basics index in production)."""
    pre = _Preloaded(cur)
    if wikidata_cast is not None:
        pre.wikidata_cast = wikidata_cast
    rows = []
    for mention_id, name, character, tconst, title, year, title_type in _mentions(cur):
        candidates = _catalog_candidates(pre, search, name)
        assessments = [assess_candidate(c, year) for c in candidates]
        corroborating = pre.wikidata_cast.get(tconst, set())
        tier, reason = tier_for(candidates, assessments, corroborating, character, pre.corrections.get((name, tconst)))
        rows.append({
            "mention_id": mention_id, "mentioned_name": name, "character_name": character, "tconst": tconst,
            "primary_title": title, "start_year": year, "title_type": title_type, "tier": tier, "reason": reason,
            "candidates": candidates, "assessments": assessments,
            "corroborating_nconsts": sorted(corroborating & {c["nconst"] for c in candidates}),
        })
    return rows


def summarize(rows: list[dict]) -> dict:
    counts = Counter(r["tier"] for r in rows)
    return {"total": len(rows), "counts_by_tier": {t: counts.get(t, 0) for t in ALL_TIERS}}


def select_actionable(rows: list[dict], limit: int = 10) -> list[dict]:
    """The cases worth a person's attention first: EVERY corroborated case
    (never cut off by `limit` -- they are the ones to review first), then
    merely unique-and-plausible ones until `limit` cases are shown. At most
    one per film (so the page isn't ten mentions from one cast list),
    deterministic order."""
    ranked = sorted(
        (r for r in rows if r["tier"] in ACTIONABLE_TIERS),
        key=lambda r: (ACTIONABLE_TIERS.index(r["tier"]), r["tconst"], r["mentioned_name"]),
    )
    picked, films = [], set()
    for r in ranked:
        if r["tconst"] in films:
            continue
        if len(picked) >= limit and r["tier"] != ACTIONABLE_TIERS[0]:
            break
        films.add(r["tconst"])
        picked.append(r)
    return picked


def _wikidata_statements(cur, tconst: str, nconst: str) -> list[dict]:
    """The Wikidata cast statements that put this nconst in this film's
    cast -- attributed to Wikidata, never merged into IMDb identity."""
    cur.execute(
        "SELECT person_qid, person_label, character_label, statement_rank, query_label, retrieved_at "
        "FROM enrichment.wikidata_cast_statements WHERE tconst=%s AND nconst=%s ORDER BY id", (tconst, nconst),
    )
    return [{"source": "wikidata", "person_qid": q, "person_label": lbl, "character_label": ch,
             "rank": rank, "query_label": ql, "retrieved_at": str(at)} for q, lbl, ch, rank, ql, at in cur.fetchall()]


def _title_names(cur, tconsts: list[str]) -> dict[str, str]:
    if not tconsts:
        return {}
    cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE tconst = ANY(%s)", (tconsts,))
    return {t: f"{n} ({y})" if y else n for t, n, y in cur.fetchall()}


def build_identity_queue(cur, search, *, limit: int = 10) -> dict:
    """Summary of the FULL queue plus `limit` actionable cases, each with
    the film-page and actor-page excerpts, the candidate's IMDb identity
    and plausibility reasons, corroboration, and any current correction
    (with its id, so the UI can offer undo)."""
    rows = classify_identity_queue(cur, search)
    cases = []
    for r in select_actionable(rows, limit):
        ctx = get_mention_review_context(cur, r["mention_id"])
        known_for = sorted({t for c in r["candidates"] for t in (c.get("known_for_titles") or [])})
        names = _title_names(cur, known_for)
        actor_wikitext, _title, _from = _resolve_actor_page(cur, r["mentioned_name"])
        actor_page_ids = set(_IMDB_NAME_LINK_RE.findall(actor_wikitext or ""))
        candidates = []
        for c, a in zip(r["candidates"], r["assessments"], strict=True):
            candidates.append({
                **{k: c.get(k) for k in ("nconst", "primary_name", "birth_year", "death_year", "professions",
                                         "already_in_core_persons", "matched_via")},
                "known_for": [{"tconst": t, "title": names.get(t)} for t in (c.get("known_for_titles") or [])],
                "assessment": a,
                "corroborated_by_wikidata": c["nconst"] in r["corroborating_nconsts"],
                "wikidata_statements": (_wikidata_statements(cur, r["tconst"], c["nconst"])
                                        if c["nconst"] in r["corroborating_nconsts"] else []),
                # Cinemorgue's own actor page links an IMDb id: independent of
                # name matching, shown as evidence (it does not change the tier).
                "actor_page_links_this_imdb_id": c["nconst"] in actor_page_ids,
            })
        cases.append({
            "mention_id": r["mention_id"], "mentioned_name": r["mentioned_name"],
            "character_name": r["character_name"], "tconst": r["tconst"], "primary_title": r["primary_title"],
            "start_year": r["start_year"], "title_type": r["title_type"], "title_type_label": type_label(r["title_type"]),
            "tier": r["tier"], "reason": r["reason"],
            "film_page_excerpt": ctx["film_page_excerpt"], "actor_page_excerpt": ctx["actor_page_excerpt"],
            "actor_page_found": ctx["actor_page_found"], "candidates": candidates,
            "current_correction": ctx["current_correction"],
        })
    return {"summary": summarize(rows), "cases": cases,
            "corroborated_total": sum(1 for r in rows if r["tier"] == "actionable_corroborated")}


def list_current_decisions(cur, limit: int = 100, *, with_total: bool = False):
    """Every identity decision that currently stands (confirmed or deferred), newest first, with the
    film and the chosen person. Reconciling a confirmed mention removes it from the unresolved queue,
    so without this list a decided case could no longer be reopened (film page, actor page, undo)."""
    cur.execute(f"SELECT {', '.join(_CORRECTION_COLUMNS)} FROM personal.identity_corrections ORDER BY correction_id")
    rows = [dict(zip(_CORRECTION_COLUMNS, r, strict=True)) for r in cur.fetchall()]
    all_current = sorted(_reduce_to_current(rows), key=lambda r: r["correction_id"], reverse=True)
    current = all_current[:limit]
    out = []
    for r in current:
        cur.execute("SELECT primary_title, start_year, title_type FROM core.titles WHERE tconst=%s", (r["tconst"],))
        title, year, ttype = cur.fetchone()
        person = None
        if r["nconst"]:
            cur.execute("SELECT primary_name, birth_year, death_year FROM core.persons WHERE nconst=%s", (r["nconst"],))
            row = cur.fetchone()
            person = {"nconst": r["nconst"], "primary_name": row[0] if row else None,
                      "birth_year": row[1] if row else None, "death_year": row[2] if row else None}
        out.append({
            "correction_id": r["correction_id"], "mentioned_name": r["mentioned_name"], "tconst": r["tconst"],
            "primary_title": title, "start_year": year, "title_type": ttype, "title_type_label": type_label(ttype),
            "resolution": r["resolution"], "person": person, "note": r["note"], "decided_at": str(r["created_at"]),
        })
    return (out, len(all_current)) if with_total else out


def decision_ledger_stats(cur) -> dict:
    """What the two different numbers on the page count. personal.identity_corrections is an append-only
    LEDGER: every create/edit/undo is a row and nothing is deleted, so ledger rows > standing decisions.
    ledger_rows = standing + superseded edits + undo markers (+ rows whose pair was later re-decided)."""
    cur.execute(f"SELECT {', '.join(_CORRECTION_COLUMNS)} FROM personal.identity_corrections ORDER BY correction_id")
    rows = [dict(zip(_CORRECTION_COLUMNS, r, strict=True)) for r in cur.fetchall()]
    standing = _reduce_to_current(rows)
    superseded = {r["supersedes_correction_id"] for r in rows if r["supersedes_correction_id"]}
    return {
        "ledger_rows": len(rows), "standing_decisions": len(standing),
        "confirmed": sum(1 for r in standing if r["resolution"] == "confirmed"),
        "deferred": sum(1 for r in standing if r["resolution"] == "left_unresolved"),
        "superseded_rows": len(superseded), "undo_markers": sum(1 for r in rows if r["action"] == "undo"),
    }

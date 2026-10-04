"""Expands core.persons with IMDb people needed by Cinemorgue evidence
about the watched cohort -- never by adding new titles, and never by
creating a person from an unverified Cinemorgue name alone.

core.persons already includes every title.principals/title.crew row
for the 2,358 watched titles, unconditionally (see import_imdb_watched.
py). But IMDb's own title.principals dataset averages only ~10 actor/
actress rows per title -- most of a Cinemorgue death list's 15-40
named characters were never IN that dataset for any title, so a
"cohort scoping" fix alone can't resolve them.

The safe expansion: name.basics.tsv (the full IMDb name catalog, not
title-scoped) carries each person's own knownForTitles -- their few
most notable credits. When a Cinemorgue-mentioned name has EXACTLY ONE
name.basics candidate whose knownForTitles includes the specific
tconst in question, that's real, title-specific IMDb evidence.

Four distinct outcomes, not one bare "not found" -- knownForTitles is
only a person's own few most-notable credits, not their full
filmography, so absence from it is NOT absence from IMDb:
  no_name_candidate_in_name_basics        no primary name in the
                                           ~13M-person catalog matches
                                           this name, case/accent/
                                           whitespace-insensitively --
                                           NOT proof the person is
                                           absent from IMDb: an alias,
                                           married name, or a spelling
                                           that differs by more than
                                           accents/case/whitespace
                                           could still be present under
                                           a name we did not try
  name_candidates_without_knownfor_match  candidates exist, but none's
                                           knownForTitles includes this
                                           tconst -- other evidence
                                           (a Cinemorgue person-page
                                           link, TMDB/Wikidata credits,
                                           aliases, character names,
                                           human review) could still
                                           resolve this
  unique_knownfor_match                   exactly one candidate's
                                           knownForTitles includes this
                                           tconst -- imported
  multiple_knownfor_matches               more than one does -- stays
                                           unresolved, conservative
"""
from __future__ import annotations

import gzip
import re
import unicodedata
from dataclasses import dataclass, field


def _normalize_person_name(name: str) -> str:
    """Case/accent/whitespace-insensitive comparison key for a
    person's name -- Cinemorgue and name.basics disagree on
    capitalization and diacritics often enough (e.g. an accented
    Cinemorgue name vs. name.basics' ASCII spelling) that exact string
    equality alone under-matches. Deliberately narrower than a fuzzy
    match: only accents, case, and whitespace are folded away, so an
    actually different name (a different person, a nickname) still
    does not compare equal."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", ascii_name).strip().lower()


def _read_name_basics(path: str, names_needed: set[str]) -> dict[str, list[tuple]]:
    """Streams name.basics.tsv.gz once, keeping only rows whose
    primaryName normalizes to one we're looking for. Returns
    {normalized_name: [(nconst, real_primary_name, birth_year,
    death_year, professions, known_for_titles_set), ...]}.

    real_primary_name is name.basics' OWN spelling -- distinct from
    whatever Cinemorgue-side name string the caller searched with. The
    whole point of normalized matching is that the two can legitimately
    differ (accents, case, whitespace); importing a NEWLY-found person
    must store the authoritative IMDb spelling, never the search term
    that happened to match it."""
    normalized_needed = {_normalize_person_name(n) for n in names_needed}
    matches: dict[str, list[tuple]] = {}
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        f.readline()  # header
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 6:
                continue
            nconst, primary_name, birth, death, prof, known_for = parts
            norm = _normalize_person_name(primary_name)
            if norm in normalized_needed:
                matches.setdefault(norm, []).append(
                    (nconst, primary_name, birth, death, prof, set(known_for.split(",")))
                )
    return matches


def _nn(value: str) -> int | None:
    return None if value in ("\\N", "", None) else int(value)


def _read_name_basics_by_nconst(path: str, nconsts_needed: set[str]) -> dict[str, tuple]:
    """Streams name.basics.tsv.gz once, keyed by nconst rather than
    name -- for validating an nconst a Cinemorgue page already claims
    (an embedded imdb.com/name/nmXXXXXXX link), not for guessing one
    from a name string. Returns {nconst: (primary_name, birth_year,
    death_year, professions, known_for_titles_set)}."""
    out: dict[str, tuple] = {}
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        f.readline()
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 6:
                continue
            nconst, primary_name, birth, death, prof, known_for = parts
            if nconst in nconsts_needed:
                out[nconst] = (primary_name, birth, death, prof, set(known_for.split(",")))
    return out


@dataclass
class NeedsReviewImportReport:
    pages_checked: int = 0
    imported_and_confirmed: int = 0
    nconst_not_in_name_basics: int = 0
    birth_year_incompatible: int = 0
    already_in_cohort_confirmed: int = 0
    examples: list = field(default_factory=list)


def import_and_confirm_needs_review_persons(
    conn, name_basics_path: str, snapshot_id: str, source_page_ids: list[int],
) -> NeedsReviewImportReport:
    """For an explicit, bounded list of cinemorgue.source_pages ids
    whose person_matches row is currently match_status='needs_review'
    (resolve_person_page already found a real imdb.com/name/nmXXXXXXX
    link on the page, but that nconst wasn't yet in the watched-cohort-
    scoped core.persons table -- NOT the same as the name not existing
    on IMDb at all): validates each nconst against the pinned full
    name.basics catalog and, if it exists there and its stated birth
    year (if any) on the Cinemorgue page is compatible, imports the
    person and promotes the existing person_matches row to
    match_status='matched', review_status='confirmed' -- confirmed
    rows are protected from cinemorgue_reconcile.resolve_all_pages'
    snapshot-wide delete-and-recompute, so this decision persists.

    This is a STRONGER signal than cinemorgue_person_import's
    knownForTitles check (an explicit ID the page itself asserts, not
    a name+notable-credits guess), so it is checked independently and
    takes priority when both could apply to the same person.

    Scoped to source_page_ids explicitly -- never an unscoped sweep of
    all ~46,000 needs_review rows in the real snapshot, which is a
    separate, much larger decision this function deliberately does not
    make on its own."""
    from pipeline.postgres.cinemorgue_parse import extract_imdb_nconst
    from pipeline.postgres.cinemorgue_resolve import STATED_BIRTH_YEAR_RE

    cur = conn.cursor()
    cur.execute(
        "SELECT pm.id, pm.source_page_id, sp.page_title, sp.raw_wikitext FROM cinemorgue.person_matches pm "
        "JOIN cinemorgue.source_pages sp ON sp.id = pm.source_page_id "
        "WHERE pm.source_page_id = ANY(%s) AND pm.match_status = 'needs_review'",
        (source_page_ids,),
    )
    rows = cur.fetchall()
    report = NeedsReviewImportReport(pages_checked=len(rows))

    page_nconsts = {}
    for match_id, page_id, page_title, wikitext in rows:
        nconst = extract_imdb_nconst(wikitext or "")
        if nconst:
            page_nconsts[match_id] = (page_id, page_title, nconst, wikitext or "")

    nb_rows = _read_name_basics_by_nconst(name_basics_path, {n for _p, _t, n, _w in page_nconsts.values()})

    cur.execute("SELECT nconst FROM core.persons")
    already_in_cohort = {r[0] for r in cur.fetchall()}

    cur.execute(
        "INSERT INTO provenance.imdb_snapshots (snapshot_id, downloaded_at, import_status) "
        "VALUES (%s, now(), 'complete') ON CONFLICT (snapshot_id) DO NOTHING", (snapshot_id,),
    )
    for match_id, (page_id, page_title, nconst, wikitext) in page_nconsts.items():
        nb = nb_rows.get(nconst)
        if nb is None:
            report.nconst_not_in_name_basics += 1
            continue
        real_name, birth, death, prof, _kft = nb
        stated = STATED_BIRTH_YEAR_RE.search(wikitext)
        if stated and birth not in ("\\N", "", None) and abs(int(birth) - int(stated.group(1))) > 1:
            report.birth_year_incompatible += 1
            continue

        if nconst not in already_in_cohort:
            cur.execute(
                "INSERT INTO core.persons (nconst, primary_name, birth_year, death_year, snapshot_id) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (nconst) DO NOTHING",
                (nconst, real_name, _nn(birth), _nn(death), snapshot_id),
            )
            for rank, profession in enumerate(p for p in prof.split(",") if p and p != "\\N"):
                cur.execute(
                    "INSERT INTO core.person_professions (nconst, profession, rank) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (nconst, profession, rank),
                )
            already_in_cohort.add(nconst)
        else:
            report.already_in_cohort_confirmed += 1

        cur.execute(
            "UPDATE cinemorgue.person_matches SET nconst=%s, match_status='matched', confidence=1.0, "
            "evidence=%s, review_status='confirmed' WHERE id=%s",
            (nconst, f"imdb.com/name/{nconst} (validated against name.basics; was needs_review)", match_id),
        )
        cur.execute(
            "INSERT INTO cinemorgue.person_import_provenance "
            "(nconst, import_source, source_snapshot, evidence_type, evidence_tconst, "
            "evidence_mentioned_name, importer_version) "
            "VALUES (%s, 'embedded_imdb_link_needs_review', %s, 'embedded_imdb_link', NULL, %s, %s) "
            "ON CONFLICT (nconst) DO UPDATE SET last_confirmed_at = now()",
            (nconst, snapshot_id, page_title, IMPORTER_VERSION),
        )
        report.imported_and_confirmed += 1
        if len(report.examples) < 15:
            report.examples.append({"source_page_id": page_id, "nconst": nconst, "name": real_name})

    conn.commit()
    return report


@dataclass
class PersonImportReport:
    pairs_checked: int = 0
    unique_knownfor_matches: int = 0
    multiple_knownfor_matches: int = 0
    name_candidates_without_knownfor_match: int = 0
    no_name_candidate_in_name_basics: int = 0
    new_persons_imported: int = 0
    already_in_cohort: int = 0
    candidate_examples: list = field(default_factory=list)


IMPORTER_VERSION = "cinemorgue_person_import.v1"


def import_persons_from_cinemorgue_evidence(
    conn, name_basics_path: str, snapshot_id: str, cinemorgue_snapshot_id: str,
    tconsts: list[str] | None = None,
) -> PersonImportReport:
    """For every unresolved (mentioned_name, tconst) pair on a title
    page from cinemorgue_snapshot_id, searches name.basics for title-
    specific evidence and imports any unambiguous new person into
    core.persons (registered under the IMDb snapshot_id). Records a
    full audit row (resolved or not) in
    cinemorgue.person_identity_candidates every time -- rerunning is
    safe and idempotent (ON CONFLICT upserts the same pair).

    Scoped to one Cinemorgue snapshot, like every other step in this
    pipeline -- an unscoped sweep of the whole unresolved_mentions
    table would make this unsafe to run against a database that also
    holds other snapshots' data (tests included). `tconsts`, if given,
    additionally bounds the sweep to an explicit title list (e.g. one
    watched-first batch) -- every existing caller omits it and keeps
    the prior full-snapshot behavior unchanged."""
    cur = conn.cursor()
    if tconsts is not None:
        cur.execute("""
            SELECT DISTINCT um.mentioned_name, tm.tconst
            FROM cinemorgue.unresolved_mentions um
            JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
            JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
            WHERE tm.tconst IS NOT NULL AND sp.snapshot_id = %s AND tm.tconst = ANY(%s)
        """, (cinemorgue_snapshot_id, tconsts))
    else:
        cur.execute("""
            SELECT DISTINCT um.mentioned_name, tm.tconst
            FROM cinemorgue.unresolved_mentions um
            JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id
            JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id
            WHERE tm.tconst IS NOT NULL AND sp.snapshot_id = %s
        """, (cinemorgue_snapshot_id,))
    pairs = cur.fetchall()
    report = PersonImportReport(pairs_checked=len(pairs))

    names_needed = {n for n, _t in pairs}
    matches = _read_name_basics(name_basics_path, names_needed)

    cur.execute("SELECT nconst FROM core.persons")
    already_in_cohort = {r[0] for r in cur.fetchall()}

    to_import: dict[str, tuple] = {}
    candidate_rows = []  # (mentioned_name, tconst, candidate_nconst, candidate_count, evidence_type, resolved)
    provenance_rows = []  # (nconst, source_snapshot, evidence_tconst, evidence_mentioned_name)
    for name, tconst in pairs:
        candidates = matches.get(_normalize_person_name(name), [])
        if not candidates:
            # No primary name in the full ~13M-person name.basics
            # catalog matches this one, even case/accent/whitespace-
            # insensitively -- not proof of absence from IMDb; an
            # alias, married name, or a more substantial spelling
            # difference could still resolve this some other way.
            candidate_rows.append((name, tconst, None, 0, "no_name_candidate_in_name_basics", False))
            report.no_name_candidate_in_name_basics += 1
            continue
        hits = [c for c in candidates if tconst in c[5]]
        if len(hits) == 1:
            nconst, real_name, birth, death, prof, _kft = hits[0]
            candidate_rows.append((name, tconst, nconst, 1, "unique_knownfor_match", True))
            provenance_rows.append((nconst, snapshot_id, tconst, name))
            if nconst in already_in_cohort:
                report.already_in_cohort += 1
            else:
                # real_name (name.basics' own authoritative spelling),
                # never `name` (the Cinemorgue-side search term that
                # happened to normalized-match it) -- see
                # _read_name_basics' docstring. A real bug this fixes:
                # 32 people imported earlier this session were stored
                # under their Cinemorgue-page spelling instead (e.g.
                # "Aimee Leigh" instead of name.basics' "Aimée Leigh"),
                # caught by a full-cohort validation against the pinned
                # file and corrected there; this prevents recurrence.
                to_import[nconst] = (nconst, real_name, _nn(birth), _nn(death), prof)
            report.unique_knownfor_matches += 1
            if len(report.candidate_examples) < 15:
                report.candidate_examples.append({"name": name, "tconst": tconst, "nconst": nconst})
        elif len(hits) == 0:
            # candidates with this name exist in IMDb, but NONE has
            # this specific tconst among their own (few, most-notable)
            # knownForTitles -- absence from knownForTitles is NOT
            # absence from IMDb; other evidence (a Cinemorgue person-
            # page link, TMDB/Wikidata credits, aliases, character
            # names, human review) could still resolve this.
            candidate_rows.append((name, tconst, None, 0, "name_candidates_without_knownfor_match", False))
            report.name_candidates_without_knownfor_match += 1
        else:
            candidate_rows.append((name, tconst, None, len(hits), "multiple_knownfor_matches", False))
            report.multiple_knownfor_matches += 1

    cur.execute(
        "INSERT INTO provenance.imdb_snapshots (snapshot_id, downloaded_at, import_status) "
        "VALUES (%s, now(), 'complete') ON CONFLICT (snapshot_id) DO NOTHING", (snapshot_id,),
    )
    if to_import:
        cur.executemany(
            "INSERT INTO core.persons (nconst, primary_name, birth_year, death_year, snapshot_id) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (nconst) DO NOTHING",
            [(nconst, name, birth, death, snapshot_id) for nconst, name, birth, death, _prof in to_import.values()],
        )
        profession_rows = []
        for nconst, _name, _birth, _death, prof in to_import.values():
            for rank, profession in enumerate(p for p in prof.split(",") if p and p != "\\N"):
                profession_rows.append((nconst, profession, rank))
        if profession_rows:
            cur.executemany(
                "INSERT INTO core.person_professions (nconst, profession, rank) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING", profession_rows,
            )
        report.new_persons_imported = len(to_import)

    cur.executemany(
        "INSERT INTO cinemorgue.person_identity_candidates "
        "(mentioned_name, tconst, candidate_nconst, candidate_count, evidence_type, resolved) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (mentioned_name, tconst) DO UPDATE SET "
        "candidate_nconst=EXCLUDED.candidate_nconst, candidate_count=EXCLUDED.candidate_count, "
        "evidence_type=EXCLUDED.evidence_type, resolved=EXCLUDED.resolved, checked_at=now()",
        candidate_rows,
    )
    if provenance_rows:
        # Insert-once: first_imported_at is set only on the FIRST row
        # for a given nconst and never touched again. A rerun that
        # re-confirms the same evidence only advances last_confirmed_at
        # -- it must never look like a fresh import.
        cur.executemany(
            "INSERT INTO cinemorgue.person_import_provenance "
            "(nconst, import_source, source_snapshot, evidence_type, evidence_tconst, "
            "evidence_mentioned_name, importer_version) "
            "VALUES (%s, 'name_basics_known_for_titles', %s, 'unique_knownfor_match', %s, %s, %s) "
            "ON CONFLICT (nconst) DO UPDATE SET last_confirmed_at = now()",
            [(nconst, snap, tconst, name, IMPORTER_VERSION) for nconst, snap, tconst, name in provenance_rows],
        )
    conn.commit()
    return report

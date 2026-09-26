"""Pre-vets every out-of-cohort Cinemorgue title-page embedded IMDb
link against the FULL local title.basics catalog (not just
core.titles, which is watched-cohort-scoped) -- so a link that's wrong
is caught now, before that title ever enters a later batch, rather
than discovered the way Hellraiser was: after claims and events had
already been built on it.

Reuses the same punctuation-insensitive comparison as the cohort-scoped
conflict guard (cinemorgue_resolve._title_year_compatible) so a page
titled "Foo: Or, Bar" vs IMDb's own "Foo or: Bar" doesn't false-positive.
"""
from __future__ import annotations

import gzip
import re
import unicodedata

from pipeline.postgres.cinemorgue_parse import extract_imdb_tconst


def _loose_title_key(title: str) -> str:
    """Punctuation-, accent-, and ampersand-insensitive comparison key.
    Diacritics ("Compañeros" vs "Companeros", "Rififí" vs "Rififi")
    and "&" vs "and" (a real, common IMDb-vs-source formatting
    difference, not a different film) were found as systematic false
    positives in the full-catalog audit before this normalization."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    ascii_title = ascii_title.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", ascii_title.lower()).strip()


def _read_title_basics(path: str, tconsts_needed: set[str]) -> dict[str, tuple]:
    """Streams title.basics.tsv.gz once, keeping only the rows whose
    tconst is one we're looking for. Returns {tconst: (primary_title,
    original_title, start_year)}."""
    found: dict[str, tuple] = {}
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        header = f.readline().rstrip("\n").split("\t")
        idx = {c: i for i, c in enumerate(header)}
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) <= max(idx.values()):
                continue
            tconst = parts[idx["tconst"]]
            if tconst in tconsts_needed:
                year_raw = parts[idx["startYear"]]
                year = int(year_raw) if year_raw not in ("\\N", "") else None
                found[tconst] = (parts[idx["primaryTitle"]], parts[idx["originalTitle"]], year)
    return found


def audit_out_of_cohort_links(conn, title_basics_path: str, snapshot_id: str) -> dict:
    """For every title page whose embedded IMDb link points OUTSIDE
    core.titles (match_status='needs_review', match_method=
    'imdb_link_direct'), classifies the link against the full IMDb
    catalog: compatible / title_conflict / year_conflict / missing_
    from_imdb_snapshot (the id doesn't exist in title.basics AT ALL --
    a genuinely broken or very-recently-delisted id, not just "not in
    our cohort"). Idempotent: clears and recomputes every run.

    Scoped to one Cinemorgue snapshot, like every other step in this
    pipeline -- an unscoped clear-and-recompute over the whole table
    made this unsafe to run against a database that also holds other
    snapshots' data, tests included: a unit test calling this against
    a real connection with a tiny fixture title_basics_path once wiped
    and overwrote the entire real production audit (6,850 rows) with
    "missing_from_imdb_snapshot" for everything, since none of the real
    embedded tconsts were in the test's own tiny catalog file.

    title_matches.tconst has an FK to core.titles, so for an out-of-
    cohort link resolve_title_page stores NULL there by construction
    (see cinemorgue_resolve.resolve_title_page) -- the actual embedded
    id is never persisted anywhere for these pages. Re-extracts it
    from the page's own raw_wikitext instead."""
    cur = conn.cursor()
    cur.execute("""
        SELECT sp.id, sp.page_title, sp.raw_wikitext
        FROM cinemorgue.title_matches tm JOIN cinemorgue.source_pages sp ON sp.id = tm.source_page_id
        WHERE tm.match_status = 'needs_review' AND tm.match_method = 'imdb_link_direct'
        AND sp.snapshot_id = %s
    """, (snapshot_id,))
    raw_pages = cur.fetchall()
    pages = []
    for page_id, page_title, wikitext in raw_pages:
        embedded_tconst = extract_imdb_tconst(wikitext or "")
        if embedded_tconst:
            pages.append((page_id, embedded_tconst, page_title))
    tconsts_needed = {t for _pid, t, _pt in pages}
    catalog = _read_title_basics(title_basics_path, tconsts_needed)

    counts = {"compatible": 0, "title_conflict": 0, "year_conflict": 0, "missing_from_imdb_snapshot": 0}
    rows = []
    for page_id, embedded_tconst, page_title in pages:
        info = catalog.get(embedded_tconst)
        if info is None:
            counts["missing_from_imdb_snapshot"] += 1
            rows.append((page_id, embedded_tconst, "missing_from_imdb_snapshot", None, None, page_title))
            continue
        primary_title, original_title, imdb_year = info
        norm_title = re.sub(r"\s*\(\d{4}\)\s*$", "", page_title).strip()
        year_match = re.search(r"\((\d{4})\)\s*$", page_title)
        norm_year = int(year_match.group(1)) if year_match else None

        norm_key = _loose_title_key(norm_title)
        title_ok = any(
            t and (_loose_title_key(t) == norm_key or norm_key in _loose_title_key(t) or _loose_title_key(t) in norm_key)
            for t in (primary_title, original_title)
        )
        year_ok = norm_year is None or imdb_year is None or abs(imdb_year - norm_year) <= 1

        if not title_ok:
            status = "title_conflict"
        elif not year_ok:
            status = "year_conflict"
        else:
            status = "compatible"
        counts[status] += 1
        rows.append((page_id, embedded_tconst, status, primary_title, imdb_year, page_title))

    cur.execute(
        "DELETE FROM cinemorgue.full_catalog_link_audit WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
    )
    cur.executemany(
        "INSERT INTO cinemorgue.full_catalog_link_audit "
        "(source_page_id, embedded_tconst, audit_status, imdb_title, imdb_year, cinemorgue_page_title) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        rows,
    )
    conn.commit()
    return counts

"""A snapshot-keyed, on-disk index over the pinned IMDb name.basics
catalog, so an identity-review search doesn't have to stream the full
~13M-row gzip (confirmed ~22 seconds) on every interactive lookup.

Built once per pinned snapshot (a one-time ~20-30s cost, same work the
unindexed scan always did), then every subsequent lookup is a single
indexed SQLite query. The index is pure derived data -- never checked
into git (data/*.db is gitignored) and always rebuildable from the
pinned, sha256-verified gzip; it carries no independent authority of
its own."""
from __future__ import annotations

import gzip
import os
import sqlite3

from pipeline.postgres.cinemorgue_person_import import _normalize_person_name

_BATCH_SIZE = 10_000


def build_index(name_basics_path: str, index_path: str) -> int:
    """Streams name.basics.tsv.gz once and writes a normalized-name-
    indexed SQLite file. Returns the row count written. Overwrites any
    existing index at index_path (e.g. after a snapshot refresh)."""
    tmp_path = index_path + ".building"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    conn = sqlite3.connect(tmp_path)
    conn.execute(
        "CREATE TABLE candidates (normalized_name TEXT, nconst TEXT, primary_name TEXT, "
        "birth_year TEXT, death_year TEXT, professions TEXT, known_for_titles TEXT)"
    )
    rows_written = 0
    batch = []
    with gzip.open(name_basics_path, "rt", encoding="utf-8", errors="replace") as f:
        f.readline()  # header
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 6:
                continue
            nconst, primary_name, birth, death, prof, known_for = parts
            batch.append((_normalize_person_name(primary_name), nconst, primary_name, birth, death, prof, known_for))
            if len(batch) >= _BATCH_SIZE:
                conn.executemany("INSERT INTO candidates VALUES (?,?,?,?,?,?,?)", batch)
                rows_written += len(batch)
                batch = []
    if batch:
        conn.executemany("INSERT INTO candidates VALUES (?,?,?,?,?,?,?)", batch)
        rows_written += len(batch)
    conn.execute("CREATE INDEX ix_candidates_norm ON candidates(normalized_name)")
    conn.execute("CREATE INDEX ix_candidates_nconst ON candidates(nconst)")
    conn.commit()
    conn.close()
    os.replace(tmp_path, index_path)   # atomic -- a reader never sees a half-built index
    return rows_written


def ensure_index(name_basics_path: str, index_path: str) -> None:
    if not os.path.exists(index_path):
        build_index(name_basics_path, index_path)


def _row_to_dict(row: tuple) -> dict:
    nconst, primary_name, birth, death, prof, known_for = row
    return {
        "nconst": nconst, "primary_name": primary_name,
        "birth_year": None if birth in ("\\N", "", None) else int(birth),
        "death_year": None if death in ("\\N", "", None) else int(death),
        "professions": [p for p in prof.split(",") if p and p != "\\N"],
        "known_for_titles": sorted(t for t in known_for.split(",") if t and t != "\\N"),
    }


def search_index(index_path: str, name_basics_path: str, mentioned_name: str) -> list[dict]:
    """Indexed equivalent of identity_review.search_pinned_name_basics
    -- same normalized-match semantics, same result shape, but reads a
    single indexed query instead of a full-catalog scan. Builds the
    index on first use if it doesn't exist yet."""
    ensure_index(name_basics_path, index_path)
    norm = _normalize_person_name(mentioned_name)
    conn = sqlite3.connect(index_path)
    try:
        cur = conn.execute(
            "SELECT nconst, primary_name, birth_year, death_year, professions, known_for_titles "
            "FROM candidates WHERE normalized_name = ?", (norm,),
        )
        return [_row_to_dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def lookup_nconst_index(index_path: str, name_basics_path: str, nconst: str) -> dict | None:
    ensure_index(name_basics_path, index_path)
    conn = sqlite3.connect(index_path)
    try:
        cur = conn.execute(
            "SELECT nconst, primary_name, birth_year, death_year, professions, known_for_titles "
            "FROM candidates WHERE nconst = ? LIMIT 1", (nconst,),
        )
        row = cur.fetchone()
        return _row_to_dict(row) if row else None
    finally:
        conn.close()

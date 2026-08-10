"""
pipeline/genre_facets.py — the one authoritative module for genre
provenance semantics (Part 2 Repair R3-2B).

Three distinct concepts, never conflated:

  source-native genre
      Exactly what one source says, in that source's own spelling.
      Storage: titles.genres (IMDb), title_enrichment.tmdb_genres (TMDB,
      JSON array of names), title_wikidata_genres (Wikidata, QID+label).
      Canonical storage is never rewritten in place by normalization —
      GENRE_ALIAS is applied at read/derive time only.

  normalized application facet
      A source-native genre translated through GENRE_ALIAS (or, for
      TMDB/Wikidata, preferentially through the genre_mapping
      crosswalk) into this app's canonical vocabulary — e.g. IMDb's
      "Sci-Fi" becomes the facet "Science Fiction".

  effective title facets
      The deduplicated, deterministically ordered union of every
      source's normalized facets for one title. This is what
      title_genres stores and what the product displays as `genres`.
      It is DERIVED and REBUILDABLE, never a source of truth itself.

Wikidata genres only ever contribute an effective facet when their QID
has an explicit genre_mapping(source='wikidata') crosswalk entry —
unmapped Wikidata concepts (e.g. "romantic comedy", "silent film")
stay visible via title_wikidata_genres but are deliberately excluded
from the primary application genre vocabulary.
"""
from __future__ import annotations

import json
import sqlite3

from config import GENRE_ALIAS, IMDB_GENRES


def normalize_genre(raw: str) -> str:
    """The single canonical alias mapping, source-agnostic. IMDb, TMDB,
    and Wikidata source labels all funnel through this same function."""
    return GENRE_ALIAS.get(raw, raw)


def _imdb_facets(genres_csv: str | None) -> list[str]:
    """Normalized IMDb facets, in raw source order, deduplicated."""
    if not genres_csv:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for g in genres_csv.split(","):
        g = g.strip()
        if not g or g == "\\N":
            continue
        norm = normalize_genre(g)
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


def _crosswalk_multimap(conn: sqlite3.Connection, key_col: str, source: str) -> dict[str, list[str]]:
    """{provider_key: [canonical_name, ...]} for one source.

    genre_mapping's own PK — (source, source_id, canonical_name) — is a
    deliberate multimap: one provider concept can map to more than one
    application facet (TMDB "Action & Adventure" -> Action + Adventure;
    Wikidata Q4765076 -> Documentary + Animation; confirmed live: 3 TMDB
    keys and 56 Wikidata QIDs currently do this in production). A plain
    dict(...) over these rows silently keeps only the last row per key —
    this is the multimap-safe replacement.

    genre_mapping is optional (older/minimal schemas may not have it
    yet) — its absence just means no crosswalk is available, not an
    error. Canonical names are deduplicated but NOT reordered — ordering
    within one provider key is handled by the caller (see _tmdb_facets/
    _wikidata_facets), not baked in here, since SQL row order is
    otherwise unspecified.
    """
    multimap: dict[str, list[str]] = {}
    try:
        rows = conn.execute(
            f"SELECT {key_col}, canonical_name FROM genre_mapping WHERE source=?",
            (source,),
        ).fetchall()
    except sqlite3.OperationalError:
        return multimap
    for key, canonical in rows:
        bucket = multimap.setdefault(key, [])
        if canonical not in bucket:
            bucket.append(canonical)
    return multimap


def _tmdb_crosswalk(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """TMDB source_label (TMDB's own genre name, the lookup key actually
    available from title_enrichment.tmdb_genres) -> list of canonical
    names (usually one, sometimes two for a compound TV label like
    "Action & Adventure")."""
    return _crosswalk_multimap(conn, "source_label", "tmdb")


def _wikidata_crosswalk(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Wikidata genre_qid (source_id) -> list of canonical names (usually
    one, sometimes two for a compound concept like Q4765076 -> Documentary
    + Animation) — mapped QIDs only."""
    return _crosswalk_multimap(conn, "source_id", "wikidata")


def _accepted_vocabulary(conn: sqlite3.Connection) -> set[str]:
    """The recognized application-level genre vocabulary: every
    canonical_name genre_mapping currently knows, plus the IMDb
    vocabulary normalized via GENRE_ALIAS as a floor — so facet
    computation still behaves sanely before genre_mapping has ever
    been (re)populated, or doesn't exist in a minimal schema."""
    vocab = {normalize_genre(g) for g in IMDB_GENRES}
    try:
        vocab.update(
            row[0] for row in conn.execute("SELECT DISTINCT canonical_name FROM genre_mapping")
        )
    except sqlite3.OperationalError:
        pass
    return vocab


def _tmdb_facets(
    tmdb_genres_json: str | None,
    crosswalk: dict[str, list[str]],
    vocabulary: set[str],
) -> list[str]:
    """Normalized TMDB facets, in TMDB's own JSON response order,
    deduplicated. Prefers the genre_mapping crosswalk; falls back to
    GENRE_ALIAS; retains the source name verbatim only if it's already
    part of the accepted application vocabulary. Never invents a new
    mapping for an unrecognized TMDB genre name.

    A single TMDB source label can map to more than one canonical facet
    (a compound TV label like "Action & Adventure" -> Action + Adventure,
    confirmed live) — every mapped facet is emitted, not just one. The
    outer sequence still follows TMDB's own JSON response order; facets
    arising from one compound label are emitted in deterministic
    alphabetical order among themselves (genre_mapping's row order for a
    single key is otherwise unspecified, and there is no persisted
    ordering field for this — see module notes)."""
    if not tmdb_genres_json:
        return []
    try:
        names = json.loads(tmdb_genres_json)
    except (ValueError, TypeError):
        return []

    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name in crosswalk:
            canons = sorted(crosswalk[name], key=str.lower)
        else:
            canon = normalize_genre(name)
            canons = [canon] if canon in vocabulary else []
        for canon in canons:
            key = canon.lower()
            if key not in seen:
                seen.add(key)
                out.append(canon)
    return out


def _wikidata_facets(
    conn: sqlite3.Connection, tconst: str, crosswalk: dict[str, list[str]]
) -> list[str]:
    """Normalized Wikidata facets for one title — ONLY QIDs explicitly
    mapped via genre_mapping(source='wikidata'). A single QID can map to
    more than one canonical facet (Q4765076 -> Documentary + Animation,
    confirmed live) — every mapped facet is emitted. Ordered
    deterministically by canonical application name (Wikidata's own QID
    ordering carries no product meaning, and this also naturally
    resolves compound-QID expansion order)."""
    if not crosswalk:
        return []
    try:
        rows = conn.execute(
            "SELECT genre_qid FROM title_wikidata_genres WHERE tconst=?", (tconst,)
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for (qid,) in rows:
        for canon in crosswalk.get(qid, []):
            key = canon.lower()
            if key not in seen:
                seen.add(key)
                out.append(canon)
    return sorted(out, key=str.lower)


def get_effective_genres(conn: sqlite3.Connection, tconst: str) -> list[str]:
    """The deterministic, deduplicated, ordered effective genre facet
    list for one title: normalized IMDb genres (source order) first,
    then TMDB additions not already present (TMDB response order),
    then mapped Wikidata additions not already present (alphabetical
    by canonical name). Read-only — never mutates any table."""
    row = conn.execute("SELECT genres FROM titles WHERE tconst=?", (tconst,)).fetchone()
    imdb_csv = row[0] if row else None

    # tmdb_genres is optional (older/minimal schemas may model
    # title_enrichment without it) — treat as no TMDB data, not an error.
    try:
        te_row = conn.execute(
            "SELECT tmdb_genres FROM title_enrichment WHERE tconst=?", (tconst,)
        ).fetchone()
        tmdb_json = te_row[0] if te_row else None
    except sqlite3.OperationalError:
        tmdb_json = None

    tmdb_crosswalk = _tmdb_crosswalk(conn)
    vocabulary = _accepted_vocabulary(conn)
    wd_crosswalk = _wikidata_crosswalk(conn)

    imdb = _imdb_facets(imdb_csv)
    tmdb = _tmdb_facets(tmdb_json, tmdb_crosswalk, vocabulary)
    wikidata = _wikidata_facets(conn, tconst, wd_crosswalk)

    seen = {g.lower() for g in imdb}
    effective = list(imdb)
    for g in tmdb:
        key = g.lower()
        if key not in seen:
            seen.add(key)
            effective.append(g)
    for g in wikidata:
        key = g.lower()
        if key not in seen:
            seen.add(key)
            effective.append(g)
    return effective


def _ensure_title_genres_table(conn: sqlite3.Connection) -> None:
    """title_genres is migration-owned (db_migrations.py v3), but this
    module must not depend on apply_migrations() having run first —
    callers like a first-ever pipeline/build_database.py build, or the
    genre provenance repair script's transaction, can reach this before
    any migration has ever been applied. Mirrors v3's exact DDL (IF NOT
    EXISTS, so this is a no-op wherever v3 already ran) — no schema/
    migration ownership change, no v7."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS title_genres (
            tconst TEXT NOT NULL,
            genre  TEXT NOT NULL,
            PRIMARY KEY (tconst, genre)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_title_genres_genre ON title_genres(genre)")


def sync_title_genres_for_title(conn: sqlite3.Connection, tconst: str) -> None:
    """Recompute and persist title_genres rows for exactly one title
    from its current effective facet set. Idempotent. Does NOT commit
    — the caller owns the transaction. Read-only against titles,
    title_enrichment, and title_wikidata_genres; only title_genres
    itself is written."""
    _ensure_title_genres_table(conn)
    effective = get_effective_genres(conn, tconst)
    conn.execute("DELETE FROM title_genres WHERE tconst=?", (tconst,))
    if effective:
        conn.executemany(
            "INSERT INTO title_genres (tconst, genre) VALUES (?, ?)",
            [(tconst, g) for g in effective],
        )


def rebuild_title_genres(conn: sqlite3.Connection) -> int:
    """Full deterministic rebuild of title_genres for the whole
    database. Does NOT commit — caller owns the transaction.

    Two-phase strategy (evidence: R3-2B query-plan gate, production,
    read-only): a pure-Python loop over all ~12.3M titles is
    unnecessary — the bulk phase below computed the full (tconst,
    normalized genre) set for the entire titles table in 9s read-only
    on production. So:

      Phase 1 — bulk SQL-native normalized-IMDb facets for every
      title with a non-empty titles.genres, via the same json_each/
      REPLACE decomposition migration v3 originally used, plus a
      temp alias-mapping table so GENRE_ALIAS normalization happens
      in SQL without a Python round-trip per row.

      Phase 2 — targeted per-title sync (via sync_title_genres_for_title,
      which recomputes the FULL effective set including IMDb+TMDB+WD)
      for the much smaller population that can also contribute
      TMDB/Wikidata facets: title_enrichment UNION title_wikidata_genres
      — a few thousand titles, not millions.

    Returns the final title_genres row count.
    """
    _ensure_title_genres_table(conn)
    conn.execute("DELETE FROM title_genres")

    conn.execute("DROP TABLE IF EXISTS temp._genre_alias_map")
    conn.execute("CREATE TEMP TABLE _genre_alias_map (raw TEXT PRIMARY KEY, canonical TEXT)")
    conn.executemany(
        "INSERT INTO _genre_alias_map (raw, canonical) VALUES (?, ?)",
        list(GENRE_ALIAS.items()),
    )

    conn.execute(r"""
        INSERT INTO title_genres (tconst, genre)
        SELECT DISTINCT t.tconst, COALESCE(m.canonical, g.value)
        FROM titles t, json_each('["' || REPLACE(t.genres, ',', '","') || '"]') g
        LEFT JOIN _genre_alias_map m ON m.raw = g.value
        WHERE t.genres IS NOT NULL AND t.genres != ''
          AND g.value != '' AND g.value != '\N'
    """)

    conn.execute("DROP TABLE temp._genre_alias_map")

    # title_enrichment/title_wikidata_genres are owned by pipeline/enrich.py's
    # ensure_schema(), not this module or db_migrations.py — on a genuinely
    # first-ever build (before enrichment has ever run) they may not exist
    # yet. That's a legitimate state, not an error: there's simply no
    # provider-backed population to refresh.
    try:
        provider_backed_tconsts = [
            r[0]
            for r in conn.execute(
                "SELECT tconst FROM title_enrichment "
                "UNION SELECT DISTINCT tconst FROM title_wikidata_genres"
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        provider_backed_tconsts = []

    for tconst in provider_backed_tconsts:
        sync_title_genres_for_title(conn, tconst)

    return conn.execute("SELECT COUNT(*) FROM title_genres").fetchone()[0]

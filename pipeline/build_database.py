"""
Build the SQLite database from IMDb TSV datasets + user watched list.

Tables:
  titles, persons, principals, crew, ratings, title_akas

Features:
  - **Cached**: tables that already contain data are skipped automatically.
    Pass ``--force`` to rebuild everything from scratch.
  - **Verbose**: every step logs timestamps, elapsed time, row counts, and
    file sizes so you can monitor long-running imports.

Usage:
    python pipeline/build_database.py                       # incremental / cached
    python pipeline/build_database.py --force               # full rebuild
    python pipeline/build_database.py path/to/custom.csv    # custom CSV
    python pipeline/build_database.py --force custom.csv    # force + custom CSV
"""
import gzip
import csv
import sqlite3
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Set

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH, DB_TABLES, RAW_DIR, USER_CSV_PATH, INSERT_BATCH_SIZE
from pipeline.genre_facets import rebuild_title_genres

# Safety margin only: with quoting=QUOTE_NONE (see read_tsv_gz) fields can no
# longer balloon from unmatched-quote line-merging, so this should never be
# hit in practice — kept as a guard rather than the default 128 KB.
csv.field_size_limit(10 * 1024 * 1024)  # 10 MB

# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------

def _ts() -> str:
    """Return a short timestamp for log lines."""
    return datetime.now().strftime("%H:%M:%S")


def _elapsed(start: float) -> str:
    """Human-readable elapsed time since *start*."""
    secs = time.time() - start
    if secs < 60:
        return f"{secs:.1f}s"
    mins, secs = divmod(secs, 60)
    return f"{int(mins)}m {secs:.0f}s"


def _filesize(path: str) -> str:
    """Human-readable file size."""
    if not os.path.exists(path):
        return "n/a"
    size = os.path.getsize(path)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _log(msg: str) -> None:
    """Print a timestamped log line."""
    print(f"[{_ts()}] {msg}")


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def read_tsv_gz(filename: str):
    """Yield dicts from a gzipped IMDb TSV file, replacing \\N with None.

    IMDb's TSV exports are raw tab-separated values with no CSV-style
    escaping — a literal `"` in a title/character-name field is just a
    character, not a quote delimiter. Without quoting=QUOTE_NONE, the csv
    module treats stray `"` characters as the start of a quoted field and
    silently merges subsequent physical lines into one corrupted row until
    it finds a "closing" quote elsewhere in the data, losing rows.
    """
    filepath = os.path.join(RAW_DIR, filename)
    _log(f"  Opening {filename} ({_filesize(filepath)})")
    with gzip.open(filepath, "rt", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
        for row in reader:
            for key in row:
                if row[key] == "\\N":
                    row[key] = None
            yield row


def _safe_int(value):
    """Convert to int if possible, else None."""
    if not value:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _safe_float(value):
    """Convert to float if possible, else None."""
    if not value:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _table_count(conn: sqlite3.Connection, table: str) -> int:
    """Return the row count for a table (0 if table doesn't exist)."""
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.OperationalError:
        return 0


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS titles (
    tconst TEXT PRIMARY KEY,
    primaryTitle TEXT,
    originalTitle TEXT,
    titleType TEXT,
    isAdult INTEGER,
    startYear INTEGER,
    endYear INTEGER,
    runtimeMinutes INTEGER,
    genres TEXT,
    isWatched INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS persons (
    nconst TEXT PRIMARY KEY,
    primaryName TEXT,
    birthYear INTEGER,
    deathYear INTEGER,
    primaryProfession TEXT
);

CREATE TABLE IF NOT EXISTS principals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst TEXT NOT NULL,
    nconst TEXT NOT NULL,
    ordering INTEGER,
    category TEXT,
    job TEXT,
    characters TEXT
);

CREATE TABLE IF NOT EXISTS crew (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tconst TEXT NOT NULL,
    nconst TEXT NOT NULL,
    role TEXT NOT NULL  -- 'director' or 'writer'
);

CREATE TABLE IF NOT EXISTS ratings (
    tconst TEXT PRIMARY KEY,
    averageRating REAL,
    numVotes INTEGER
);

CREATE TABLE IF NOT EXISTS title_akas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    titleId TEXT NOT NULL,
    ordering INTEGER,
    title TEXT,
    region TEXT,
    language TEXT,
    types TEXT,
    attributes TEXT,
    isOriginalTitle INTEGER
);
"""

_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_titles_type    ON titles(titleType)",
    "CREATE INDEX IF NOT EXISTS idx_titles_year    ON titles(startYear)",
    "CREATE INDEX IF NOT EXISTS idx_titles_watched ON titles(isWatched)",
    "CREATE INDEX IF NOT EXISTS idx_persons_name   ON persons(primaryName)",
    "CREATE INDEX IF NOT EXISTS idx_principals_tc  ON principals(tconst)",
    "CREATE INDEX IF NOT EXISTS idx_principals_nc  ON principals(nconst)",
    "CREATE INDEX IF NOT EXISTS idx_principals_cat ON principals(category)",
    "CREATE INDEX IF NOT EXISTS idx_crew_tc        ON crew(tconst)",
    "CREATE INDEX IF NOT EXISTS idx_crew_nc        ON crew(nconst)",
    "CREATE INDEX IF NOT EXISTS idx_akas_tid       ON title_akas(titleId)",
    # Serves the recommender's rating/vote-filtered candidate queries
    # (_get_hidden_gems, _get_same_vibe, _get_award_winners, etc.), all of
    # which filter on numVotes/averageRating ranges. Without it, SQLite's
    # planner has no selective way to enter these queries and falls back
    # to scanning titles.isWatched=0 (12M+ rows) and probing outward from
    # there — measured 8-12s per section on the real dataset vs sub-second
    # once this index lets it start from the actually-selective side.
    "CREATE INDEX IF NOT EXISTS idx_ratings_votes_rating ON ratings(numVotes, averageRating)",
]


def create_schema(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes."""
    conn.executescript(_SCHEMA_SQL)
    for idx_sql in _INDEX_SQL:
        conn.execute(idx_sql)
    conn.commit()


# ---------------------------------------------------------------------------
# Loaders — each returns the number of rows inserted
# ---------------------------------------------------------------------------

def _flush(cursor, sql, batch, conn):
    """Execute batch insert and commit."""
    if batch:
        cursor.executemany(sql, batch)
        conn.commit()


def load_titles(conn: sqlite3.Connection, watched: Set[str]) -> int:
    t0 = time.time()
    _log("  Parsing title.basics.tsv.gz …")
    c = conn.cursor()
    sql = "INSERT OR REPLACE INTO titles VALUES (?,?,?,?,?,?,?,?,?,?)"
    batch, count, watched_count = [], 0, 0
    for row in read_tsv_gz("title.basics.tsv.gz"):
        tconst = row["tconst"]
        is_watched = 1 if tconst in watched else 0
        watched_count += is_watched
        batch.append((
            tconst, row["primaryTitle"], row["originalTitle"],
            row["titleType"],
            _safe_int(row.get("isAdult")) or 0,
            _safe_int(row.get("startYear")),
            _safe_int(row.get("endYear")),
            _safe_int(row.get("runtimeMinutes")),
            row.get("genres"),
            is_watched,
        ))
        count += 1
        if len(batch) >= INSERT_BATCH_SIZE:
            _flush(c, sql, batch, conn)
            batch = []
            _log(f"  titles: {count:>12,} rows  ({_elapsed(t0)})")
    _flush(c, sql, batch, conn)
    _log(f"  titles: {count:>12,} total rows  |  {watched_count:,} watched  |  {_elapsed(t0)}")
    return count


def load_persons(conn: sqlite3.Connection) -> int:
    t0 = time.time()
    _log("  Parsing name.basics.tsv.gz …")
    c = conn.cursor()
    sql = "INSERT OR REPLACE INTO persons VALUES (?,?,?,?,?)"
    batch, count = [], 0
    for row in read_tsv_gz("name.basics.tsv.gz"):
        batch.append((
            row["nconst"], row["primaryName"],
            _safe_int(row.get("birthYear")),
            _safe_int(row.get("deathYear")),
            row.get("primaryProfession"),
        ))
        count += 1
        if len(batch) >= INSERT_BATCH_SIZE:
            _flush(c, sql, batch, conn)
            batch = []
            _log(f"  persons: {count:>12,} rows  ({_elapsed(t0)})")
    _flush(c, sql, batch, conn)
    _log(f"  persons: {count:>12,} total rows  |  {_elapsed(t0)}")
    return count


def load_principals(conn: sqlite3.Connection) -> int:
    t0 = time.time()
    _log("  Parsing title.principals.tsv.gz …")
    c = conn.cursor()
    sql = ("INSERT INTO principals "
           "(tconst, nconst, ordering, category, job, characters) "
           "VALUES (?,?,?,?,?,?)")
    batch, count = [], 0
    for row in read_tsv_gz("title.principals.tsv.gz"):
        batch.append((
            row["tconst"], row["nconst"],
            _safe_int(row.get("ordering")),
            row.get("category"), row.get("job"), row.get("characters"),
        ))
        count += 1
        if len(batch) >= INSERT_BATCH_SIZE:
            _flush(c, sql, batch, conn)
            batch = []
            _log(f"  principals: {count:>12,} rows  ({_elapsed(t0)})")
    _flush(c, sql, batch, conn)
    _log(f"  principals: {count:>12,} total rows  |  {_elapsed(t0)}")
    return count


def load_crew(conn: sqlite3.Connection) -> int:
    t0 = time.time()
    _log("  Parsing title.crew.tsv.gz …")
    c = conn.cursor()
    sql = "INSERT INTO crew (tconst, nconst, role) VALUES (?,?,?)"
    batch, count = [], 0
    for row in read_tsv_gz("title.crew.tsv.gz"):
        tconst = row["tconst"]
        for field, role in [("directors", "director"), ("writers", "writer")]:
            value = row.get(field)
            if not value:
                continue
            for nconst in value.split(","):
                batch.append((tconst, nconst.strip(), role))
                count += 1
        if len(batch) >= INSERT_BATCH_SIZE:
            _flush(c, sql, batch, conn)
            batch = []
            _log(f"  crew: {count:>12,} rows  ({_elapsed(t0)})")
    _flush(c, sql, batch, conn)
    _log(f"  crew: {count:>12,} total rows  |  {_elapsed(t0)}")
    return count


def load_ratings(conn: sqlite3.Connection) -> int:
    t0 = time.time()
    _log("  Parsing title.ratings.tsv.gz …")
    c = conn.cursor()
    sql = "INSERT OR REPLACE INTO ratings VALUES (?,?,?)"
    batch, count = [], 0
    for row in read_tsv_gz("title.ratings.tsv.gz"):
        batch.append((
            row["tconst"],
            _safe_float(row.get("averageRating")),
            _safe_int(row.get("numVotes")),
        ))
        count += 1
        if len(batch) >= INSERT_BATCH_SIZE:
            _flush(c, sql, batch, conn)
            batch = []
            _log(f"  ratings: {count:>12,} rows  ({_elapsed(t0)})")
    _flush(c, sql, batch, conn)
    _log(f"  ratings: {count:>12,} total rows  |  {_elapsed(t0)}")
    return count


def load_akas(conn: sqlite3.Connection) -> int:
    t0 = time.time()
    _log("  Parsing title.akas.tsv.gz …")
    c = conn.cursor()
    sql = ("INSERT INTO title_akas "
           "(titleId, ordering, title, region, language, types, attributes, isOriginalTitle) "
           "VALUES (?,?,?,?,?,?,?,?)")
    batch, count = [], 0
    for row in read_tsv_gz("title.akas.tsv.gz"):
        batch.append((
            row["titleId"],
            _safe_int(row.get("ordering")),
            row.get("title"), row.get("region"),
            row.get("language"), row.get("types"),
            row.get("attributes"),
            _safe_int(row.get("isOriginalTitle")),
        ))
        count += 1
        if len(batch) >= INSERT_BATCH_SIZE:
            _flush(c, sql, batch, conn)
            batch = []
            _log(f"  akas: {count:>12,} rows  ({_elapsed(t0)})")
    _flush(c, sql, batch, conn)
    _log(f"  akas: {count:>12,} total rows  |  {_elapsed(t0)}")
    return count


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _remove_sidecar_files(db_path: str) -> None:
    """Remove -wal/-shm sidecar files next to *db_path*, if any."""
    for suffix in ("-wal", "-shm"):
        sidecar = db_path + suffix
        if os.path.exists(sidecar):
            os.remove(sidecar)


def _sqlite_backup(src_path: str, dest_path: str) -> None:
    """Take a consistent snapshot of *src_path* into *dest_path* using the
    SQLite Online Backup API.

    A raw filesystem copy (``shutil.copy2``) of a WAL-mode database's main
    file is NOT a safe snapshot mechanism: a transaction can be fully
    committed and durable — visible to any connection against the live
    path — while still living only in the ``-wal`` sidecar, not yet folded
    into the main file a plain file copy would read. ``Connection.backup``
    reads through SQLite's own consistent-snapshot machinery instead, so
    it is guaranteed to include every committed transaction regardless of
    checkpoint timing.

    The source is opened read-only (via a ``mode=ro`` URI) as defense in
    depth: the backup API is documented to never write to its source, but
    opening it read-only makes that a connection-level guarantee rather
    than something this function merely relies on the API to uphold.
    Both connections are closed in properly nested ``finally`` blocks so a
    failure opening the destination (e.g. disk full) can never leak the
    already-open source connection.
    """
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    try:
        dest = sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def _fetchall_if_exists(conn: sqlite3.Connection, sql: str) -> list:
    """Run *sql* and return all rows, or [] if the table it reads doesn't
    exist yet (a very old or brand-new database may predate it)."""
    try:
        return conn.execute(sql).fetchall()
    except sqlite3.OperationalError:
        return []


class CanonicalRebuildAborted(RuntimeError):
    """Raised when a rebuilt canonical dataset would silently drop
    user-owned state (watched titles, tags, or notes) that exists in the
    current live database. The caller must not swap the workspace into
    place when this is raised — the original database is left untouched.
    """


def _capture_user_state(conn: sqlite3.Connection) -> tuple[set, list, list]:
    """Snapshot the current watched set, tags, and notes from *conn* so a
    rebuild can be validated against them before it is allowed to replace
    the live database."""
    watched = {row[0] for row in conn.execute(
        "SELECT tconst FROM titles WHERE isWatched = 1"
    ).fetchall()}
    tags = sorted(_fetchall_if_exists(conn, "SELECT tconst, tag FROM user_tags"))
    notes = sorted(_fetchall_if_exists(conn, "SELECT tconst, note FROM user_notes"))
    return watched, tags, notes


def _validate_user_state_preserved(
    conn: sqlite3.Connection,
    pre_watched: set,
    pre_tags: list,
    pre_notes: list,
) -> None:
    """Confirm the rebuilt workspace's watched state, tags, and notes are
    EXACTLY what was captured from the live database before the rebuild
    started — not merely that titles they reference still exist.

    This is a genuine pre/post equality check in both directions: it
    catches a title silently dropped from watched/tags/notes (e.g. a
    newer IMDb snapshot no longer containing it) exactly as before, but
    also catches an unexpected ADDITION that existence-checking alone
    would miss — anything that leaves the rebuilt titles table with an
    isWatched=1 (or a tags/notes row) *pre_watched* never contained.

    Raises CanonicalRebuildAborted — listing counts and representative
    examples for each direction — if the two states differ at all. The
    caller must not swap the workspace into place when this is raised.
    """
    post_watched = {row[0] for row in conn.execute(
        "SELECT tconst FROM titles WHERE isWatched = 1"
    ).fetchall()}
    post_tags = sorted(_fetchall_if_exists(conn, "SELECT tconst, tag FROM user_tags"))
    post_notes = sorted(_fetchall_if_exists(conn, "SELECT tconst, note FROM user_notes"))

    missing_watched = sorted(pre_watched - post_watched)
    extra_watched = sorted(post_watched - pre_watched)
    missing_tags = sorted(set(pre_tags) - set(post_tags))
    extra_tags = sorted(set(post_tags) - set(pre_tags))
    missing_notes = sorted(set(pre_notes) - set(post_notes))
    extra_notes = sorted(set(post_notes) - set(pre_notes))

    if any((missing_watched, extra_watched, missing_tags, extra_tags, missing_notes, extra_notes)):
        raise CanonicalRebuildAborted(
            "Canonical rebuild aborted: the rebuilt dataset's user state "
            "does not exactly match the existing database. The live "
            "database was left untouched.\n"
            f"  watched — missing: {len(missing_watched)} "
            f"(e.g. {missing_watched[:5]}), unexpected: {len(extra_watched)} "
            f"(e.g. {extra_watched[:5]})\n"
            f"  tags — missing: {len(missing_tags)} (e.g. {missing_tags[:5]}), "
            f"unexpected: {len(extra_tags)} (e.g. {extra_tags[:5]})\n"
            f"  notes — missing: {len(missing_notes)} (e.g. {missing_notes[:5]}), "
            f"unexpected: {len(extra_notes)} (e.g. {extra_notes[:5]})"
        )


def build_database(csv_path: str = USER_CSV_PATH, *, force: bool = False) -> None:
    """
    Full pipeline: parse CSV → create DB → load all tables.

    When *force* is False (default), tables that already contain rows are
    skipped so that a previously interrupted build can be resumed cheaply.

    The whole operation holds the exclusive DB lifecycle lock (see
    db_lifecycle.py), so it cannot start while the API server or any
    other DB-writing pipeline is running, and none of them can start
    while it is running — this is what makes the copy/replace strategy
    below safe: nothing can write to the live database during the entire
    snapshot → workspace work → validation → cutover sequence.
    """
    from db_lifecycle import exclusive_database_rebuild

    with exclusive_database_rebuild(DB_PATH):
        _build_database_locked(csv_path, force=force)


def _build_database_locked(csv_path: str, *, force: bool) -> None:
    """The actual rebuild body. Only ever called with the exclusive DB
    lifecycle lock already held — see build_database()."""
    overall_t0 = time.time()
    _log("=" * 60)
    _log("Film Completion — Database Builder")
    _log("=" * 60)
    _log(f"  Database : {DB_PATH}")
    _log(f"  Raw data : {RAW_DIR}")
    _log(f"  CSV      : {csv_path}")
    _log(f"  Force    : {force}")
    _log("")

    # ── Determine watched-state authority ──────────────────────────
    # An existing Film Completion database is itself the source of truth
    # for what the user has watched — it may contain real-time changes the
    # CSV mirror never received (or received and then failed to persist).
    # The CSV is only used to seed watched state on a genuinely first-ever
    # build, where there is no existing database state to prefer instead.
    existing_db_has_titles = False
    watched: set[str] = set()
    pre_tags: list = []
    pre_notes: list = []

    if os.path.exists(DB_PATH):
        check_conn = sqlite3.connect(DB_PATH)
        try:
            existing_titles = _table_count(check_conn, "titles")
            if existing_titles > 0:
                existing_db_has_titles = True
                watched, pre_tags, pre_notes = _capture_user_state(check_conn)
                _log(
                    f"  Watched-state authority: existing database "
                    f"({len(watched):,} watched tconsts). CSV is not used "
                    f"for this rebuild's watched state."
                )
        finally:
            check_conn.close()

    if not existing_db_has_titles:
        from parse_user_csv import load_watched_tconsts
        watched = load_watched_tconsts(csv_path)
        _log(
            f"  Watched-state authority: CSV, first-ever build "
            f"({len(watched):,} watched tconsts)."
        )
    _log("")

    # ── No-op optimization ──────────────────────────────────────────
    # A non-force run against a database where every canonical table
    # already has rows has nothing to do — every loader below would be
    # skipped anyway (the per-step "already cached" check further down is
    # exactly COUNT(*) > 0, so this is checking the same, cheap thing it
    # would discover step by step, just before paying for a snapshot).
    # "Populated" here means non-empty — it is NOT a completeness or
    # freshness check against the raw datasets. Taking a multi-gigabyte
    # snapshot and swapping it back in for a guaranteed no-op is pure
    # overhead, and was itself part of the exposure window this repair
    # removes: no snapshot means nothing to race, even under lock.
    if not force and existing_db_has_titles:
        check_conn = sqlite3.connect(DB_PATH)
        try:
            all_populated = all(_table_count(check_conn, t) > 0 for t in DB_TABLES)
        finally:
            check_conn.close()
        if all_populated:
            _log(
                "Every canonical table already has at least one row "
                "(non-empty, not verified complete/current) and --force "
                "was not given."
            )
            _log("Nothing to do — skipping workspace snapshot/swap entirely.")
            _log("=" * 60)
            return

    build_path = DB_PATH + ".building"
    if os.path.exists(build_path):
        _log("  Removing stale build workspace from a previous interrupted run …")
        os.remove(build_path)
    _remove_sidecar_files(build_path)

    conn = None
    try:
        if os.path.exists(DB_PATH):
            _log("Taking a consistent SQLite snapshot into the build workspace …")
            _sqlite_backup(DB_PATH, build_path)
        else:
            _log("No existing database — starting a fresh build workspace.")

        conn = sqlite3.connect(build_path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")

        if force:
            # Drop only the tables this script owns — never the whole DB file,
            # which would also destroy title_features/enrichment/user tags &
            # notes/taste clusters built by the other pipeline stages.
            for table in DB_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.commit()
            _log(f"  Dropped existing tables (--force): {', '.join(DB_TABLES)}")

        _log("Creating schema …")
        create_schema(conn)
        _log("  Schema ready.")
        _log("")

        # Each step: (label, table_name, loader_callable)
        steps = [
            ("titles",     "titles",     lambda: load_titles(conn, watched)),
            ("persons",    "persons",    lambda: load_persons(conn)),
            ("principals", "principals", lambda: load_principals(conn)),
            ("crew",       "crew",       lambda: load_crew(conn)),
            ("ratings",    "ratings",    lambda: load_ratings(conn)),
            ("akas",       "title_akas", lambda: load_akas(conn)),
        ]

        for label, table, loader in steps:
            existing = _table_count(conn, table)
            if existing > 0 and not force:
                _log(f"⏭  Skipping {label} — already cached ({existing:,} rows)")
                continue
            _log(f"▶  Loading {label} …")
            step_t0 = time.time()
            n = loader()
            _log(f"✔  {label} done — {n:,} rows in {_elapsed(step_t0)}")
            _log("")

        # ── Derived genre facets (Part 2 Repair R3-2B) ────────────
        # title_genres is migration-owned (db_migrations.py v3+), not one
        # of this script's own DB_TABLES, so --force never drops it — left
        # alone, it would go stale the moment titles.genres above was
        # reloaded fresh from raw IMDb. title_enrichment and
        # title_wikidata_genres (the TMDB/Wikidata provenance this rebuild
        # depends on) are themselves untouched by anything above: they are
        # enrichment-layer tables, never in DB_TABLES, so they're already
        # in their preserved, current state by this point — no ordering
        # dependency to wait on. rebuild_title_genres() ensures its own
        # table exists (mirrors migration v3's exact DDL) so this works
        # even on a first-ever build, before any migration has run.
        _log("Refreshing derived genre facets (title_genres) …")
        genre_t0 = time.time()
        genre_count = rebuild_title_genres(conn)
        conn.commit()
        _log(f"✔  title_genres rebuilt — {genre_count:,} rows in {_elapsed(genre_t0)}")
        _log("")

        # Fold the WAL back into the main file so the workspace file is
        # self-contained before it gets swapped into place.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # ── Validate before allowing cutover ──────────────────────
        # Only meaningful (and only possible) when there was existing
        # database state to protect in the first place.
        if existing_db_has_titles:
            _validate_user_state_preserved(conn, watched, pre_tags, pre_notes)
    except BaseException:
        if conn is not None:
            conn.close()
        _remove_sidecar_files(build_path)
        if os.path.exists(build_path):
            os.remove(build_path)
        raise
    else:
        conn.close()
        _remove_sidecar_files(build_path)

    os.replace(build_path, DB_PATH)
    _remove_sidecar_files(DB_PATH)  # stale sidecars from the pre-swap database, if any

    db_size = _filesize(DB_PATH)
    _log("=" * 60)
    _log(f"Database built successfully: {DB_PATH}  ({db_size})")
    _log(f"Total elapsed: {_elapsed(overall_t0)}")
    _log("=" * 60)


if __name__ == "__main__":
    from db_lifecycle import DatabaseBusyError

    force = "--force" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--force"]
    csv_path = args[0] if args else USER_CSV_PATH
    try:
        build_database(csv_path, force=force)
    except DatabaseBusyError as e:
        _log(f"ERROR: {e}")
        sys.exit(1)
    except CanonicalRebuildAborted as e:
        _log(f"ERROR: {e}")
        sys.exit(1)

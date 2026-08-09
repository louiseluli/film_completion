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
import shutil
import sqlite3
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Set

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH, DB_TABLES, RAW_DIR, USER_CSV_PATH, INSERT_BATCH_SIZE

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


def build_database(csv_path: str = USER_CSV_PATH, *, force: bool = False) -> None:
    """
    Full pipeline: parse CSV → create DB → load all tables.

    When *force* is False (default), tables that already contain rows are
    skipped so that a previously interrupted build can be resumed cheaply.

    The build happens in a workspace copy of the database
    (``DB_PATH + ".building"``) so a concurrently running server keeps
    reading the last-good database for the entire build. Only once the
    build finishes successfully is the workspace file atomically swapped
    in for the real one — a crash or interruption mid-build never leaves
    the live database half-rebuilt.
    """
    overall_t0 = time.time()
    _log("=" * 60)
    _log("Film Completion — Database Builder")
    _log("=" * 60)
    _log(f"  Database : {DB_PATH}")
    _log(f"  Raw data : {RAW_DIR}")
    _log(f"  CSV      : {csv_path}")
    _log(f"  Force    : {force}")
    _log("")

    # ── Parse user CSV ──
    from parse_user_csv import load_watched_tconsts
    watched = load_watched_tconsts(csv_path)
    _log(f"  Watched tconsts loaded: {len(watched):,}")
    _log("")

    build_path = DB_PATH + ".building"
    if os.path.exists(build_path):
        _log("  Removing stale build workspace from a previous interrupted run …")
        os.remove(build_path)
    _remove_sidecar_files(build_path)

    if os.path.exists(DB_PATH):
        _log("Copying existing database into build workspace …")
        shutil.copy2(DB_PATH, build_path)
    else:
        _log("No existing database — starting a fresh build workspace.")

    conn = sqlite3.connect(build_path)
    try:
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

        # Fold the WAL back into the main file so the workspace file is
        # self-contained before it gets swapped into place.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except BaseException:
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
    force = "--force" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--force"]
    csv_path = args[0] if args else USER_CSV_PATH
    build_database(csv_path, force=force)

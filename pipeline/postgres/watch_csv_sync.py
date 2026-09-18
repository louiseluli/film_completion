"""CSV import/export for the watch ledger, now that PostgreSQL is
authoritative for watch history (SQLite/CSV are optional bulk
import-export and backup mechanisms only, per the executor order).

Reuses watched_csv.parse_csv_strict for parsing (same IMDb-export
format, same malformed/ragged-row diagnostics) rather than
reimplementing CSV handling.

The one rule that matters most here: importing an OLDER CSV must never
erase or downgrade a NEWER manual database event. This module only
ever ADDS -- a title present in the DB as 'watched' but absent from an
imported CSV is reported (so you can see the gap), never removed or
marked abandoned on the strength of a CSV's silence.
"""
from __future__ import annotations

import csv
import hashlib
import sys
from dataclasses import dataclass, field

sys.path.insert(0, ".")
from watched_csv import CsvParseResult, parse_csv_strict  # noqa: E402

EXPORT_FIELDNAMES = [
    "Const", "Title", "Original Title", "Year", "Title Type",
    "IMDb Rating", "Num Votes", "Your Rating", "Date Rated",
    "First Started", "Last Completed", "Times Watched", "Current Status",
]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def export_watched_csv(conn, out_path: str, user_id: int = 1) -> int:
    """Exports every title with current_status='watched' -- the
    interoperability/backup mirror, not the source of truth."""
    cur = conn.cursor()
    cur.execute(
        "SELECT cws.tconst, t.primary_title, t.original_title, t.start_year, t.title_type, "
        "r.average_rating, r.num_votes, cws.first_started_at, cws.last_completed_at, cws.completion_count "
        "FROM personal.current_watch_state cws "
        "JOIN core.titles t ON t.tconst = cws.tconst "
        "LEFT JOIN core.ratings r ON r.tconst = cws.tconst "
        "WHERE cws.user_id = %s AND cws.current_status = 'watched' ORDER BY t.primary_title",
        (user_id,),
    )
    rows = cur.fetchall()
    cur.execute(
        "SELECT tconst, rating, rated_at FROM personal.watch_sessions "
        "WHERE user_id = %s AND rating IS NOT NULL ORDER BY rated_at DESC", (user_id,),
    )
    rating_by_t = {}
    for t, rating, rated_at in cur.fetchall():
        rating_by_t.setdefault(t, (rating, rated_at))

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=EXPORT_FIELDNAMES)
        writer.writeheader()
        for (tconst, title, orig_title, year, ttype, avg_rating, votes,
             first_started, last_completed, completion_count) in rows:
            rating, rated_at = rating_by_t.get(tconst, (None, None))
            writer.writerow({
                "Const": tconst, "Title": title, "Original Title": orig_title, "Year": year,
                "Title Type": ttype, "IMDb Rating": avg_rating, "Num Votes": votes,
                "Your Rating": rating, "Date Rated": rated_at,
                "First Started": first_started, "Last Completed": last_completed,
                "Times Watched": completion_count, "Current Status": "watched",
            })
    return len(rows)


def export_full_history_csv(conn, out_path: str, user_id: int = 1) -> int:
    """Every watch session (not just completed ones) -- watching,
    paused, abandoned, and every rewatch as its own row."""
    cur = conn.cursor()
    cur.execute(
        "SELECT s.session_id, s.tconst, t.primary_title, s.started_at, s.started_at_precision, "
        "s.completed_at, s.current_status, s.rating, s.source_platform "
        "FROM personal.watch_sessions s JOIN core.titles t ON t.tconst = s.tconst "
        "WHERE s.user_id = %s ORDER BY s.started_at", (user_id,),
    )
    rows = cur.fetchall()
    fieldnames = ["session_id", "tconst", "title", "started_at", "started_at_precision",
                  "completed_at", "status", "rating", "source"]
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(zip(fieldnames, row, strict=True)))
    return len(rows)


@dataclass
class ImportPreview:
    csv_tconsts: set = field(default_factory=set)
    additions: list = field(default_factory=list)     # in CSV, not currently 'watched' in DB
    already_watched: list = field(default_factory=list)  # in CSV, already 'watched' in DB -- no-op
    db_only: list = field(default_factory=list)        # 'watched' in DB, absent from this CSV -- REPORTED ONLY
    unknown_tconsts: list = field(default_factory=list)  # in CSV, not in core.titles at all
    malformed: bool = False
    malformed_reason: str | None = None


def preview_csv_import(conn, csv_path: str, user_id: int = 1) -> ImportPreview:
    """Dry run: never writes anything. Shows exactly what apply_csv_import
    would add, and separately what the DB has that this CSV doesn't --
    the latter is informational only, never a deletion candidate."""
    parsed: CsvParseResult = parse_csv_strict(csv_path)
    if parsed.malformed:
        return ImportPreview(malformed=True, malformed_reason=parsed.malformed_reason)

    csv_tconsts = parsed.watched_tconsts
    cur = conn.cursor()
    cur.execute("SELECT tconst FROM core.titles WHERE tconst = ANY(%s)", (list(csv_tconsts),))
    known = {r[0] for r in cur.fetchall()}
    unknown = sorted(csv_tconsts - known)

    cur.execute(
        "SELECT tconst FROM personal.current_watch_state WHERE user_id=%s AND current_status='watched'",
        (user_id,),
    )
    db_watched = {r[0] for r in cur.fetchall()}

    additions = sorted((csv_tconsts & known) - db_watched)
    already_watched = sorted(csv_tconsts & db_watched)
    db_only = sorted(db_watched - csv_tconsts)

    return ImportPreview(
        csv_tconsts=csv_tconsts, additions=additions, already_watched=already_watched,
        db_only=db_only, unknown_tconsts=unknown,
    )


def apply_csv_import(conn, csv_path: str, user_id: int = 1, requested_by: str = "manual_csv_import") -> dict:
    """Registers the CSV as a source snapshot, then adds a 'watched'
    session (with an unknown/estimated start date, same honesty
    convention as the legacy migration) for every addition only. Never
    touches db_only titles. Idempotent: importing the same file twice
    adds nothing the second time (idempotency_key is snapshot+tconst)."""
    preview = preview_csv_import(conn, csv_path, user_id)
    if preview.malformed:
        raise ValueError(f"Cannot import malformed CSV: {preview.malformed_reason}")

    sha256 = sha256_file(csv_path)
    snapshot_id = f"csv_import_{sha256[:16]}"
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO provenance.source_snapshots (snapshot_id, source, file_path, sha256, row_count) "
        "VALUES (%s, 'watched_csv', %s, %s, %s) ON CONFLICT (snapshot_id) DO NOTHING",
        (snapshot_id, csv_path, sha256, len(preview.csv_tconsts)),
    )
    cur.execute("SELECT registered_at FROM provenance.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
    registered_at = cur.fetchone()[0]
    conn.commit()

    added = []
    for tconst in preview.additions:
        idem_key = f"{snapshot_id}:{user_id}:{tconst}"
        cur.execute("SELECT 1 FROM personal.watch_events WHERE idempotency_key = %s", (idem_key,))
        if cur.fetchone():
            continue
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, started_at_precision, "
            "current_status, source_platform) VALUES (%s, %s, %s, 'unknown_estimated', 'watched', %s) "
            "RETURNING session_id", (user_id, tconst, registered_at, requested_by),
        )
        session_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO personal.watch_events (session_id, user_id, tconst, event_type, occurred_at, "
            "occurred_at_precision, source, source_reference, idempotency_key) VALUES "
            "(%s, %s, %s, 'completed', %s, 'unknown_estimated', %s, %s, %s)",
            (session_id, user_id, tconst, registered_at, requested_by, snapshot_id, idem_key),
        )
        added.append(tconst)
    conn.commit()

    return {
        "snapshot_id": snapshot_id, "sha256": sha256, "added": added,
        "already_watched_skipped": len(preview.already_watched),
        "db_only_not_touched": preview.db_only, "unknown_tconsts_skipped": preview.unknown_tconsts,
    }

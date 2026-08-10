"""
Watched-state CSV mirror: reconciliation, status, and import/restore.

Architecture (Part 2 Repair R2):

    SQLite `titles.isWatched`
        = authoritative runtime watched state

    data/user_ratings.csv
        = synchronized interoperability / backup mirror

Normal watched-state mutations (mark/unmark/batch) never write the CSV as
an independent "add this row" / "remove this row" operation anymore.
Instead, after a DB commit, `sync_watched_csv_from_db()` reconciles the
mirror against whatever the DB says *right now* — a projection of
authoritative state, not a replay of the triggering event. This is what
makes the mirror convergent under concurrency: if two DB mutations commit
in one order but their CSV syncs run in the other order, the reconciliation
that runs *last* still converges the file to the DB's current truth,
because it always re-reads "what is watched now" rather than remembering
what a specific earlier request meant to do.

CSV -> DB is the opposite direction and is never implicit: it only
happens through the explicit `preview_import()` / `apply_import()` pair,
which requires fingerprint-verified confirmation and blocks on any tconst
that isn't a real canonical title, rather than silently discarding it.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field

from csv_lock import exclusive_csv_mirror_access

CSV_FIELDNAMES = [
    "Position", "Const", "Created", "Modified", "Description",
    "Title", "Original Title", "URL", "Title Type", "IMDb Rating",
    "Runtime (mins)", "Year", "Genres", "Num Votes", "Release Date",
    "Directors", "Your Rating", "Date Rated",
]


class MalformedCsvError(RuntimeError):
    """The existing CSV mirror cannot be safely parsed (missing Const
    column, decode failure, unreadable structure). The file is never
    overwritten when this is raised."""


class MissingCsvError(RuntimeError):
    """No CSV file exists at the expected path — raised only by
    operations (import) where a missing file is a real error, as opposed
    to mirror reconciliation, where it is safely recreated from DB
    state."""


class UnknownTconstsError(RuntimeError):
    """An import would reference tconst(s) absent from the canonical
    `titles` table. Import is blocked rather than silently discarding
    them and reporting success."""


class ImportConflictError(RuntimeError):
    """The CSV or DB watched state changed between preview and apply —
    the caller must preview again rather than apply stale assumptions."""


# ── Parsing ──────────────────────────────────────────────────────────

@dataclass
class CsvParseResult:
    exists: bool
    malformed: bool
    malformed_reason: str | None
    header_line: str | None
    fieldnames: list[str] | None
    # (raw_line_or_None, parsed_row) per data row, in file order. raw_line
    # is None when a byte-preserving line<->row mapping isn't possible
    # (e.g. a quoted field spanning multiple physical lines) — the row is
    # still correctly parsed, just not preservable verbatim if kept.
    rows: list[tuple[str | None, dict]] = field(default_factory=list)
    watched_tconsts: set = field(default_factory=set)
    duplicate_consts: list = field(default_factory=list)
    blank_consts: int = 0
    # Rows with too few or too many comma-separated fields for the
    # header. csv.DictReader tolerates both (missing trailing fields
    # become None; extra fields are bucketed under a None key) without
    # losing the Const value, so these are recorded as a diagnostic —
    # VALID WITH DIAGNOSTIC, not MALFORMED — rather than rejecting a
    # file over what a real, otherwise-valid IMDb export can plausibly
    # contain (e.g. one row with a stray unescaped character).
    ragged_row_count: int = 0
    parse_errors: list = field(default_factory=list)


def parse_csv_strict(csv_path: str) -> CsvParseResult:
    """Parse *csv_path* distinguishing missing / malformed / legitimately
    empty / normal — the ambiguity `parse_user_csv.load_watched_tconsts()`
    deliberately collapses (by design, for the simpler first-build case;
    left unchanged, see R2 report) is not acceptable for runtime mirror
    reconciliation or import diagnostics, which need to react differently
    to each case."""
    if not os.path.exists(csv_path):
        return CsvParseResult(
            exists=False, malformed=False, malformed_reason=None,
            header_line=None, fieldnames=None,
        )

    try:
        with open(csv_path, encoding="utf-8", newline="") as fh:
            raw_lines = fh.readlines()
    except UnicodeDecodeError as e:
        return CsvParseResult(
            exists=True, malformed=True, malformed_reason=f"decode error: {e}",
            header_line=None, fieldnames=None, parse_errors=[str(e)],
        )

    if not raw_lines:
        return CsvParseResult(
            exists=True, malformed=True, malformed_reason="empty file (no header row)",
            header_line=None, fieldnames=None, parse_errors=["empty file"],
        )

    header_line, data_lines = raw_lines[0], raw_lines[1:]

    try:
        fieldnames = next(csv.reader([header_line]))
    except csv.Error as e:
        return CsvParseResult(
            exists=True, malformed=True, malformed_reason=f"unreadable header: {e}",
            header_line=header_line, fieldnames=None, parse_errors=[str(e)],
        )

    if "Const" not in fieldnames:
        return CsvParseResult(
            exists=True, malformed=True,
            malformed_reason="missing required 'Const' column",
            header_line=header_line, fieldnames=fieldnames,
            parse_errors=["missing Const column"],
        )

    if len(fieldnames) != len(set(fieldnames)):
        # csv.DictReader silently keeps only the LAST column's value for
        # a repeated header name — for "Const,Const" that means silently
        # discarding whichever column the file's author actually meant,
        # with no warning. Genuinely ambiguous, not just unusual: treated
        # as malformed rather than guessed at.
        dupe_names = sorted({f for f in fieldnames if fieldnames.count(f) > 1})
        return CsvParseResult(
            exists=True, malformed=True,
            malformed_reason=f"duplicate column name(s) in header: {dupe_names}",
            header_line=header_line, fieldnames=fieldnames,
            parse_errors=[f"duplicate header column(s): {dupe_names}"],
        )

    try:
        parsed_rows = list(csv.DictReader([header_line, *data_lines]))
    except csv.Error as e:
        return CsvParseResult(
            exists=True, malformed=True, malformed_reason=f"CSV parse error: {e}",
            header_line=header_line, fieldnames=fieldnames, parse_errors=[str(e)],
        )

    byte_preserving = len(parsed_rows) == len(data_lines)

    rows: list[tuple[str | None, dict]] = []
    seen: set[str] = set()
    dupes: list[str] = []
    blanks = 0
    ragged = 0
    for i, row in enumerate(parsed_rows):
        const = (row.get("Const") or "").strip()
        line = data_lines[i] if byte_preserving else None
        rows.append((line, row))
        if None in row or None in row.values():
            # DictReader's restkey (too many fields, bucketed under a
            # None key) / restval (too few fields, missing ones become
            # None) sentinels — Const itself is still reliably extracted
            # either way, so this is a per-row diagnostic, not a reason
            # to treat the whole file as malformed.
            ragged += 1
        if not const:
            blanks += 1
            continue
        if const in seen:
            dupes.append(const)
        seen.add(const)

    return CsvParseResult(
        exists=True, malformed=False, malformed_reason=None,
        header_line=header_line, fieldnames=fieldnames,
        rows=rows, watched_tconsts=seen, duplicate_consts=dupes,
        blank_consts=blanks, ragged_row_count=ragged, parse_errors=[],
    )


# ── Fingerprinting ───────────────────────────────────────────────────

def compute_fingerprint(tconsts) -> str:
    """Deterministic SHA-256 over a sorted tconst set — used to detect
    whether CSV/DB watched state changed between an import preview and
    its apply."""
    joined = "\n".join(sorted(tconsts))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# ── Atomic install ───────────────────────────────────────────────────

def _atomic_write_lines(csv_path: str, lines: list[str]) -> None:
    """Write *lines* to *csv_path* atomically: build the complete file in
    a temp file in the SAME directory (so os.replace stays on one
    filesystem and is atomic), fsync it, then os.replace over the real
    path. On any failure, the original file is untouched and the temp
    file is removed."""
    directory = os.path.dirname(csv_path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".user_ratings.", suffix=".tmp", dir=directory)
    try:
        if os.path.exists(csv_path):
            try:
                os.chmod(tmp_path, os.stat(csv_path).st_mode)
            except OSError:
                pass  # best-effort permission preservation only
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.writelines(lines)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, csv_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


# ── Row formatting ───────────────────────────────────────────────────
#
# All row formatting is header-aware: it emits exactly the columns (and
# order) of the CSV actually being reconciled, not the fixed canonical
# 18-column CSV_FIELDNAMES. CSV_FIELDNAMES is used only as the header for
# a brand-new file (no existing CSV to take a header from at all).
# Emitting the fixed schema against an existing file with a different
# (e.g. reduced, reordered, or extended) header would silently produce
# rows whose field count doesn't match the header — a real format
# contract bug, not merely a cosmetic mismatch.

def _format_row(row: dict, fieldnames: list[str], line_ending: str) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=fieldnames, extrasaction="ignore", restval="", lineterminator=line_ending
    )
    writer.writerow(row)
    return buf.getvalue()


def _title_metadata(conn: sqlite3.Connection, tconst: str) -> dict:
    """Positional tuple access throughout — deliberately does not assume
    the caller's connection has row_factory = sqlite3.Row set. This
    module accepts a plain sqlite3.Connection, and mutating a
    caller-supplied connection's row_factory as a side effect here would
    be a surprising, leaky thing for a helper function to do."""
    row = conn.execute(
        "SELECT primaryTitle, originalTitle, titleType, startYear, "
        "runtimeMinutes, genres FROM titles WHERE tconst = ?", (tconst,)
    ).fetchone()
    rating_row = conn.execute(
        "SELECT averageRating, numVotes FROM ratings WHERE tconst = ?", (tconst,)
    ).fetchone()
    primary_title, original_title, title_type, start_year, runtime_minutes, genres = (
        row if row else (None, None, None, None, None, None)
    )
    average_rating, num_votes = rating_row if rating_row else (None, None)

    # Directors: a real, reliable local source (the crew table, role=
    # 'director', joined to persons for display names) — cheap enough for
    # one newly generated row, so populated when available. Not called
    # for every kept/preserved row, only for titles actually missing from
    # the CSV. Tolerant of a DB that predates/lacks these tables (e.g. a
    # minimal test fixture) — a missing table just means blank Directors,
    # not a failure.
    directors = ""
    try:
        director_rows = conn.execute(
            "SELECT p.primaryName FROM crew c JOIN persons p ON p.nconst = c.nconst "
            "WHERE c.tconst = ? AND c.role = 'director'", (tconst,)
        ).fetchall()
        directors = ", ".join(r[0] for r in director_rows if r[0])
    except sqlite3.OperationalError:
        pass  # crew/persons not present on this DB — leave blank, not an error

    # Release Date: no unambiguous single-value local source exists.
    # titles.startYear is a year, not a date; title_akas carries many
    # region-specific release dates rather than one canonical value.
    # Left blank rather than guessing at one of several plausible values.

    return {
        "primaryTitle": primary_title or "",
        "originalTitle": original_title or "",
        "titleType": title_type or "",
        "startYear": start_year if start_year is not None else "",
        "runtimeMinutes": runtime_minutes if runtime_minutes is not None else "",
        "genres": genres or "",
        "averageRating": average_rating if average_rating is not None else "",
        "numVotes": num_votes if num_votes is not None else "",
        "directors": directors,
    }


def _format_generated_row(
    tconst: str, position: int | None, meta: dict, fieldnames: list[str], line_ending: str
) -> str:
    """One Film-Completion-generated compatibility row, in the existing
    CSV's actual column layout. Deliberately blank — never fabricated —
    for Created/Modified/Your Rating/Date Rated: Film Completion does not
    know when a title was actually watched or how the user would rate
    it, so it does not pretend to. *position* is None when the existing
    header has no Position column at all (see _next_position); the field
    is simply omitted via restval="" in that case."""
    row = {
        "Position": position if position is not None else "",
        "Const": tconst,
        "Created": "",
        "Modified": "",
        "Description": "",
        "Title": meta["primaryTitle"],
        "Original Title": meta["originalTitle"],
        "URL": f"https://www.imdb.com/title/{tconst}/",
        "Title Type": meta["titleType"],
        "IMDb Rating": meta["averageRating"],
        "Runtime (mins)": meta["runtimeMinutes"],
        "Year": meta["startYear"],
        "Genres": meta["genres"],
        "Num Votes": meta["numVotes"],
        "Release Date": "",
        "Directors": meta["directors"],
        "Your Rating": "",
        "Date Rated": "",
    }
    return _format_row(row, fieldnames, line_ending)


def _next_position(kept_lines: list[str], fieldnames: list[str]) -> int | None:
    """Best-effort next Position value for newly appended rows, or None
    if the existing header has no Position column at all — in which case
    nothing is computed or written for it.

    Existing rows' Position values are intentionally left as-is on
    removal (not renumbered) — Position is a compatibility/presentation
    field nothing in Film Completion reads back, so gaps after a removal
    are harmless, and leaving them avoids rewriting every surviving
    row's content for a purely cosmetic reason.

    Finds Position's actual column index in *fieldnames* rather than
    assuming it is field zero — a reordered header (e.g. "Const,Position")
    is a real, if unusual, possibility now that formatting is
    header-aware rather than hardcoded to the canonical column order.
    """
    if "Position" not in fieldnames:
        return None
    idx = fieldnames.index("Position")
    max_pos = 0
    for line in kept_lines:
        fields = next(csv.reader([line]), [])
        if idx >= len(fields):
            continue
        try:
            max_pos = max(max_pos, int(fields[idx].strip()))
        except ValueError:
            continue
    return max_pos + 1


# ── Reconciliation (DB -> CSV) ───────────────────────────────────────

def sync_watched_csv_from_db(conn: sqlite3.Connection, csv_path: str) -> dict:
    """Reconcile *csv_path* so its valid Const set exactly equals the
    current authoritative DB watched set.

    Preserves each surviving historical row's exact original text.
    Removes rows for titles no longer watched, and collapses duplicate
    Const rows to the first-seen one. Appends one generated compatibility
    row per DB-watched title missing from the CSV.

    Raises MalformedCsvError — without touching the file at all — if the
    existing CSV can't be safely parsed. A missing CSV is not an error:
    the DB is authoritative, so the mirror is simply (re)created from it.

    The authoritative DB watched set is read AFTER acquiring the CSV
    mirror lock, not before. A reconciliation that has to wait for
    another writer must reconcile against DB state as of when it actually
    gets to write, not state read before it started waiting — reading
    beforehand would let a reconciliation that waited behind another one
    install watched state that a commit made stale while it was waiting
    (see tests/test_watched_csv.py's stale-read race test).
    """
    with exclusive_csv_mirror_access(csv_path):
        db_watched = {r[0] for r in conn.execute(
            "SELECT tconst FROM titles WHERE isWatched = 1"
        ).fetchall()}

        parsed = parse_csv_strict(csv_path)
        if parsed.malformed:
            raise MalformedCsvError(
                f"CSV mirror at {csv_path} is malformed "
                f"({parsed.malformed_reason}) and was not modified."
            )

        line_ending = (
            "\r\n" if parsed.header_line and parsed.header_line.endswith("\r\n") else "\n"
        )
        fieldnames = parsed.fieldnames or CSV_FIELDNAMES
        header_line = parsed.header_line or (",".join(CSV_FIELDNAMES) + line_ending)

        csv_before = set(parsed.watched_tconsts)

        kept_lines: list[str] = []
        seen: set[str] = set()
        for line, row in parsed.rows:
            const = (row.get("Const") or "").strip()
            if const and const in db_watched and const not in seen:
                kept_lines.append(
                    line if line is not None else _format_row(row, fieldnames, line_ending)
                )
                seen.add(const)

        missing = sorted(db_watched - seen)
        next_position = _next_position(kept_lines, fieldnames)
        appended_lines = [
            _format_generated_row(
                tconst, next_position + i if next_position is not None else None,
                _title_metadata(conn, tconst), fieldnames, line_ending,
            )
            for i, tconst in enumerate(missing)
        ]

        _atomic_write_lines(csv_path, [header_line, *kept_lines, *appended_lines])

    return {
        "synced": True,
        "dbWatchedCount": len(db_watched),
        "csvBeforeCount": len(csv_before),
        "csvAfterCount": len(seen) + len(missing),
        "added": len(missing),
        "removed": len(csv_before - db_watched),
        "duplicatesRemoved": len(parsed.duplicate_consts),
    }


# ── Read-only status ─────────────────────────────────────────────────

def get_csv_status(conn: sqlite3.Connection, csv_path: str) -> dict:
    """Read-only comparison of DB watched state vs the CSV mirror. Never
    mutates either side."""
    db_watched = {r[0] for r in conn.execute(
        "SELECT tconst FROM titles WHERE isWatched = 1"
    ).fetchall()}
    parsed = parse_csv_strict(csv_path)

    if not parsed.exists:
        return {
            "status": "missing",
            "dbCount": len(db_watched), "csvCount": None,
            "dbOnlyCount": len(db_watched), "csvOnlyCount": None,
            "duplicateCount": None, "inSync": False,
            "dbOnlySample": sorted(db_watched)[:10], "csvOnlySample": [],
        }

    if parsed.malformed:
        return {
            "status": "malformed", "reason": parsed.malformed_reason,
            "dbCount": len(db_watched), "csvCount": None,
            "dbOnlyCount": None, "csvOnlyCount": None,
            "duplicateCount": None, "inSync": False,
        }

    csv_watched = parsed.watched_tconsts
    db_only = sorted(db_watched - csv_watched)
    csv_only = sorted(csv_watched - db_watched)
    # csv_only is deliberately not the same concept as "unknown tconst":
    # a csv_only title genuinely exists in the canonical titles table
    # (DB just doesn't currently consider it watched); an unknown tconst
    # references no canonical title at all. Collapsing them would hide a
    # real data-quality distinction.
    unknown = _unknown_tconsts(conn, csv_watched)
    in_sync = not db_only and not csv_only and not parsed.duplicate_consts

    return {
        "status": "in_sync" if in_sync else "out_of_sync",
        "dbCount": len(db_watched), "csvCount": len(csv_watched),
        "dbOnlyCount": len(db_only), "csvOnlyCount": len(csv_only),
        "duplicateCount": len(parsed.duplicate_consts),
        "blankConstCount": parsed.blank_consts,
        "unknownTconstCount": len(unknown),
        "inSync": in_sync,
        "dbOnlySample": db_only[:10], "csvOnlySample": csv_only[:10],
        "unknownTconstSample": unknown[:10],
    }


# ── CSV -> DB import (preview / apply) ───────────────────────────────

def _unknown_tconsts(conn: sqlite3.Connection, tconsts: set) -> list:
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    known = {r[0] for r in conn.execute(
        f"SELECT tconst FROM titles WHERE tconst IN ({placeholders})",
        list(tconsts),
    ).fetchall()}
    return sorted(tconsts - known)


def preview_import(conn: sqlite3.Connection, csv_path: str) -> dict:
    """Read-only: what an import/restore from *csv_path* would change in
    the DB. Never mutates DB or CSV."""
    db_watched = {r[0] for r in conn.execute(
        "SELECT tconst FROM titles WHERE isWatched = 1"
    ).fetchall()}
    parsed = parse_csv_strict(csv_path)
    if not parsed.exists:
        raise MissingCsvError(f"No CSV file found at {csv_path}.")
    if parsed.malformed:
        raise MalformedCsvError(
            f"CSV at {csv_path} is malformed ({parsed.malformed_reason}) and cannot be imported."
        )

    csv_watched = parsed.watched_tconsts
    unknown = _unknown_tconsts(conn, csv_watched)
    would_add = sorted(csv_watched - db_watched)
    would_remove = sorted(db_watched - csv_watched)

    return {
        "dbCount": len(db_watched), "csvCount": len(csv_watched),
        "wouldAddCount": len(would_add), "wouldRemoveCount": len(would_remove),
        "wouldAddSample": would_add[:10], "wouldRemoveSample": would_remove[:10],
        "duplicateCount": len(parsed.duplicate_consts),
        "duplicateSample": parsed.duplicate_consts[:10],
        "blankConstCount": parsed.blank_consts,
        "unknownTconstCount": len(unknown), "unknownTconstSample": unknown[:10],
        "csvFingerprint": compute_fingerprint(csv_watched),
        "dbWatchedFingerprint": compute_fingerprint(db_watched),
        "canApply": len(unknown) == 0,
    }


def apply_import(
    conn: sqlite3.Connection,
    csv_path: str,
    *,
    confirm: bool,
    csv_fingerprint: str,
    db_watched_fingerprint: str,
) -> dict:
    """Apply a CSV -> DB watched-state import.

    Requires explicit confirm=True plus the exact fingerprints returned
    by a just-run preview_import().

    Concurrency-safe by construction, not just by convention:

    - Holds the CSV mirror lock for the ENTIRE operation — parsing the
      CSV, verifying its fingerprint, and the whole DB transaction — so a
      concurrent DB->CSV reconciliation cannot replace the CSV file out
      from under an in-progress apply (reconciliation always waits its
      turn for the same lock).
    - The DB comparison and mutation run inside one BEGIN IMMEDIATE
      transaction. BEGIN IMMEDIATE acquires SQLite's write lock up front,
      before this function reads the DB watched set at all — so a
      concurrent watched-state write is either fully committed before
      this transaction starts (fully visible) or blocked until this one
      finishes (SQLite's busy_timeout governs how long); it can never
      interleave partway through.
    - Final-state verification happens BEFORE commit, not after: if the
      computed post-update watched set doesn't exactly match the CSV set
      being imported, this rolls back cleanly, leaving the original DB
      state completely intact — not "already committed with a warning."

    Ordinary watched-state endpoints (mark/unmark/batch) commit their DB
    transaction and close it BEFORE requesting the CSV mirror lock for
    their own best-effort sync — they never hold both locks at once in
    the opposite order, so this function's CSV-lock-then-DB-lock
    ordering cannot deadlock against them.
    """
    if not confirm:
        raise ValueError("Import apply requires explicit confirm=True.")

    with exclusive_csv_mirror_access(csv_path):
        parsed = parse_csv_strict(csv_path)
        if not parsed.exists:
            raise MissingCsvError(f"No CSV file found at {csv_path}.")
        if parsed.malformed:
            raise MalformedCsvError(
                f"CSV at {csv_path} is malformed ({parsed.malformed_reason}) and cannot be imported."
            )

        csv_watched = parsed.watched_tconsts
        current_csv_fp = compute_fingerprint(csv_watched)
        if current_csv_fp != csv_fingerprint:
            raise ImportConflictError(
                "CSV watched state changed since preview. Preview again before applying."
            )

        conn.execute("BEGIN IMMEDIATE")
        try:
            db_watched = {r[0] for r in conn.execute(
                "SELECT tconst FROM titles WHERE isWatched = 1"
            ).fetchall()}
            current_db_fp = compute_fingerprint(db_watched)
            if current_db_fp != db_watched_fingerprint:
                raise ImportConflictError(
                    "DB watched state changed since preview. Preview again before applying."
                )

            unknown = _unknown_tconsts(conn, csv_watched)
            if unknown:
                raise UnknownTconstsError(
                    f"{len(unknown)} tconst(s) in the CSV are not present in the canonical "
                    f"titles table (e.g. {unknown[:5]}). Import blocked — resolve or remove "
                    "them from the CSV and preview again."
                )

            to_watch = sorted(csv_watched - db_watched)
            to_unwatch = sorted(db_watched - csv_watched)

            for tconst in to_watch:
                conn.execute("UPDATE titles SET isWatched = 1 WHERE tconst = ?", (tconst,))
            for tconst in to_unwatch:
                conn.execute("UPDATE titles SET isWatched = 0 WHERE tconst = ?", (tconst,))

            final_watched = {r[0] for r in conn.execute(
                "SELECT tconst FROM titles WHERE isWatched = 1"
            ).fetchall()}
            if final_watched != csv_watched:
                # Verified BEFORE commit — rollback below fully restores
                # the pre-apply state, not merely reports a problem.
                raise RuntimeError(
                    "Import verification failed before commit: computed DB "
                    "watched set does not match the imported CSV set. Rolled "
                    "back; no change was made."
                )

            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    return {
        "added": len(to_watch), "removed": len(to_unwatch),
        "beforeDbCount": len(db_watched), "afterDbCount": len(final_watched),
        "inSync": True,
    }

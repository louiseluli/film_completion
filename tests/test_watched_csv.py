"""Tests for watched_csv.py: DB-authoritative CSV mirror reconciliation,
read-only status, and the CSV -> DB preview/apply import flow.

Part 2 Repair R2. Architecture: SQLite titles.isWatched is authoritative
runtime watched state; data/user_ratings.csv is a synchronized
interoperability/backup mirror, reconciled from current DB state rather
than mutated by operation replay (see watched_csv.py's module docstring).
"""
from __future__ import annotations

import csv
import multiprocessing as mp
import sqlite3
import threading
import time

import pytest

import csv_lock as cl
from watched_csv import (
    CSV_FIELDNAMES,
    ImportConflictError,
    MalformedCsvError,
    MissingCsvError,
    UnknownTconstsError,
    apply_import,
    compute_fingerprint,
    get_csv_status,
    parse_csv_strict,
    preview_import,
    sync_watched_csv_from_db,
)


def _make_db(path, rows):
    """rows: list of (tconst, watched: bool)"""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
        "originalTitle TEXT, titleType TEXT, startYear INT, runtimeMinutes INT, "
        "genres TEXT, isWatched INT DEFAULT 0)"
    )
    conn.execute("CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INT)")
    for tc, watched in rows:
        conn.execute(
            "INSERT INTO titles VALUES (?,?,?,?,?,?,?,?)",
            (tc, f"Title {tc}", f"Title {tc}", "movie", 2000, 100, "Drama", 1 if watched else 0),
        )
        conn.execute("INSERT INTO ratings VALUES (?,?,?)", (tc, 7.0, 100))
    conn.commit()
    return conn


def _write_csv(path, header, data_lines):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(header)
        fh.writelines(data_lines)


def _watched_from_csv(csv_path) -> set:
    with open(csv_path, encoding="utf-8") as fh:
        return {r["Const"].strip() for r in csv.DictReader(fh) if r.get("Const", "").strip()}


HEADER = ",".join(CSV_FIELDNAMES) + "\n"


# ── E: missing CSV mirror is recreated from DB ──────────────────────

def test_e_missing_csv_is_recreated_from_db(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True), ("ttC", False)])
    assert not csv_path.exists()

    result = sync_watched_csv_from_db(conn, str(csv_path))

    assert csv_path.exists()
    assert result["synced"] is True
    assert _watched_from_csv(csv_path) == {"ttA", "ttB"}


# ── F: malformed CSV mirror is NOT overwritten automatically ────────

def test_f_malformed_csv_is_not_overwritten(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, "NotConst,Other\n", ["x,y\n"])  # missing required Const column
    original = csv_path.read_bytes()

    with pytest.raises(MalformedCsvError):
        sync_watched_csv_from_db(conn, str(csv_path))

    assert csv_path.read_bytes() == original


# ── G: generated row has blank Created/Modified/Date Rated/Your Rating ──

def test_g_generated_row_has_blank_dates_and_rating(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])

    sync_watched_csv_from_db(conn, str(csv_path))

    with open(csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    assert row["Const"] == "ttA"
    assert row["Created"] == ""
    assert row["Modified"] == ""
    assert row["Date Rated"] == ""
    assert row["Your Rating"] == ""
    # real DB metadata IS populated
    assert row["Title"] == "Title ttA"
    assert row["IMDb Rating"] == "7.0"


# ── H: existing historical row values remain untouched ──────────────

def test_h_existing_historical_row_untouched(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    historical_row = (
        '1,ttA,2015-03-01,2015-03-01,,"Old Title","Old Title",'
        "https://www.imdb.com/title/ttA/,Movie,9.9,999,1999,\"Old Genre\","
        '5000,1999-01-01,"Old Director",8,2015-03-01\n'
    )
    _write_csv(csv_path, HEADER, [historical_row])

    sync_watched_csv_from_db(conn, str(csv_path))

    content = csv_path.read_text(encoding="utf-8")
    assert historical_row.strip() in content, (
        "a still-watched title's existing historical row must be preserved "
        "exactly, not regenerated from current DB metadata"
    )


# ── I: reconciliation final Const set exactly equals DB watched set ──

def test_i_final_const_set_exactly_equals_db_watched(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", False), ("ttC", True), ("ttD", False)])
    _write_csv(csv_path, HEADER, [
        "1,ttA,,,,,,,,,,,,,,,,\n",
        "2,ttB,,,,,,,,,,,,,,,,\n",  # ttB not watched -> must be removed
        "3,ttX,,,,,,,,,,,,,,,,\n",  # unknown to DB at all, not watched -> removed
    ])

    sync_watched_csv_from_db(conn, str(csv_path))

    db_watched = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    assert _watched_from_csv(csv_path) == db_watched == {"ttA", "ttC"}


# ── J: duplicate CSV Const converges to one row ──────────────────────

def test_j_duplicate_const_converges_to_one_row(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, HEADER, [
        '1,ttA,,,,"First",,,,,,,,,,,,\n',
        '2,ttA,,,,"Second (duplicate)",,,,,,,,,,,,\n',
    ])

    result = sync_watched_csv_from_db(conn, str(csv_path))

    with open(csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["Title"] == "First", "first-seen historical row wins over a later duplicate"
    assert result["duplicatesRemoved"] == 1


# ── Section 10: header-compatibility tests A-D ───────────────────────

def test_header_compat_a_reduced_two_column_header_preserved(tmp_path):
    """A valid CSV whose header is just Position,Const must keep that
    exact two-column header — a generated row must not be written in the
    fixed 18-column canonical schema against it."""
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True)])
    _write_csv(csv_path, "Position,Const\n", ["1,ttA\n"])

    sync_watched_csv_from_db(conn, str(csv_path))

    with open(csv_path, encoding="utf-8") as fh:
        lines = fh.readlines()
    assert lines[0] == "Position,Const\n"
    with open(csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["Const"] for r in rows} == {"ttA", "ttB"}
    for row in rows:
        assert list(row.keys()) == ["Position", "Const"]
        assert None not in row  # no ragged/extra fields from a schema mismatch


def test_header_compat_b_reordered_header_followed_exactly(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True)])
    _write_csv(csv_path, "Const,Position,Title\n", ["ttA,1,Existing Title\n"])

    sync_watched_csv_from_db(conn, str(csv_path))

    with open(csv_path, encoding="utf-8") as fh:
        lines = fh.readlines()
    assert lines[0] == "Const,Position,Title\n"
    new_row_line = next(line for line in lines if line.startswith("ttB"))
    assert new_row_line.split(",")[0] == "ttB", "Const must be the first field, matching the header"


def test_header_compat_c_unknown_extra_column_stays_parseable(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttB", True)])
    _write_csv(csv_path, "Const,My Custom Field\n", [])

    sync_watched_csv_from_db(conn, str(csv_path))

    with open(csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["Const"] == "ttB"
    assert rows[0]["My Custom Field"] == ""  # blank, not fabricated, not omitted


def test_header_compat_d_fallback_regeneration_uses_existing_fieldnames(tmp_path):
    """A row that can't be byte-preserved (line<->row count mismatch,
    e.g. a quoted multiline field elsewhere in the file) must still be
    regenerated using the CSV's actual header, not the canonical
    18-column schema."""
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True)])
    # A quoted field spanning two physical lines breaks the 1:1
    # line<->row mapping for the WHOLE file (byte_preserving=False).
    _write_csv(csv_path, "Const,Title\n", [
        'ttA,"Multi\nLine Title"\n',
        "ttB,Simple\n",
    ])

    sync_watched_csv_from_db(conn, str(csv_path))

    with open(csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    consts = {r["Const"] for r in rows}
    assert consts == {"ttA", "ttB"}
    for row in rows:
        assert set(row.keys()) == {"Const", "Title"}


# ── L: atomic rewrite preserves original on pre-replace failure ──────

def test_l_atomic_write_preserves_original_on_failure(tmp_path, monkeypatch):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n"])
    original = csv_path.read_bytes()

    import watched_csv as wc
    monkeypatch.setattr(wc.os, "replace", lambda *a, **kw: (_ for _ in ()).throw(OSError("simulated failure")))

    with pytest.raises(OSError):
        sync_watched_csv_from_db(conn, str(csv_path))

    assert csv_path.read_bytes() == original
    leftover_tmp = [p for p in tmp_path.iterdir() if p.name.startswith(".user_ratings.")]
    assert leftover_tmp == [], "temp file must be cleaned up after a failed install"


def test_l_atomic_write_preserves_original_on_write_failure(tmp_path, monkeypatch):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n"])
    original = csv_path.read_bytes()

    import watched_csv as wc

    real_fsync = wc.os.fsync

    def failing_fsync(fd):
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(wc.os, "fsync", failing_fsync)

    with pytest.raises(OSError):
        sync_watched_csv_from_db(conn, str(csv_path))

    assert csv_path.read_bytes() == original
    monkeypatch.setattr(wc.os, "fsync", real_fsync)


# ── M/N/O/P: csv-status ──────────────────────────────────────────────

def test_m_status_in_sync(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    sync_watched_csv_from_db(conn, str(csv_path))

    status = get_csv_status(conn, str(csv_path))
    assert status["status"] == "in_sync"
    assert status["inSync"] is True
    assert status["dbOnlyCount"] == 0
    assert status["csvOnlyCount"] == 0


def test_n_status_out_of_sync(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True)])
    sync_watched_csv_from_db(conn, str(csv_path))
    conn.execute("UPDATE titles SET isWatched=0 WHERE tconst='ttB'")
    conn.commit()  # DB changed, CSV mirror not resynced yet

    status = get_csv_status(conn, str(csv_path))
    assert status["status"] == "out_of_sync"
    assert status["inSync"] is False
    assert status["dbOnlyCount"] == 0
    assert status["csvOnlyCount"] == 1


def test_status_distinguishes_csv_only_from_unknown_tconst(tmp_path):
    """A csv_only title (real canonical title, DB just says unwatched) is
    a different concept from an unknown tconst (no canonical title at
    all) — status must report both, not collapse them."""
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", False)])
    _write_csv(csv_path, HEADER, [
        "1,ttB,,,,,,,,,,,,,,,,\n",       # real title, just not DB-watched
        "2,ttNOTREAL,,,,,,,,,,,,,,,,\n",  # not a canonical title at all
        "3,,,,,,,,,,,,,,,,,\n",           # blank Const
    ])

    status = get_csv_status(conn, str(csv_path))
    assert status["csvOnlyCount"] == 2  # ttB and ttNOTREAL both "in CSV, not DB-watched"
    assert status["unknownTconstCount"] == 1  # only ttNOTREAL
    assert "ttNOTREAL" in status["unknownTconstSample"]
    assert status["blankConstCount"] == 1


def test_o_status_missing(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])

    status = get_csv_status(conn, str(csv_path))
    assert status["status"] == "missing"
    assert status["inSync"] is False


def test_p_status_malformed(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, "NoConstColumn,X\n", ["a,b\n"])

    status = get_csv_status(conn, str(csv_path))
    assert status["status"] == "malformed"
    assert status["inSync"] is False


# ── Section 11: strict-parser semantics ──────────────────────────────

def test_parser_duplicate_header_names_is_malformed(tmp_path):
    """csv.DictReader silently keeps only the LAST column's value for a
    repeated header name — genuinely ambiguous which column the file's
    author meant, so this is MALFORMED, not guessed at."""
    csv_path = tmp_path / "user_ratings.csv"
    _write_csv(csv_path, "Const,Const\n", ["ttA,ttB\n"])

    result = parse_csv_strict(str(csv_path))
    assert result.malformed is True
    assert "duplicate" in result.malformed_reason.lower()


def test_parser_header_only_csv_is_valid_not_malformed(tmp_path):
    """A header-only CSV is a legitimate empty watched set, not a parse
    failure — confirmed explicitly rather than left to accidental
    DictReader behavior."""
    csv_path = tmp_path / "user_ratings.csv"
    _write_csv(csv_path, HEADER, [])

    result = parse_csv_strict(str(csv_path))
    assert result.malformed is False
    assert result.watched_tconsts == set()


def test_parser_row_with_too_few_fields_is_diagnostic_not_malformed(tmp_path):
    csv_path = tmp_path / "user_ratings.csv"
    _write_csv(csv_path, "Const,Title,Year\n", ["ttA,OnlyTitle\n"])

    result = parse_csv_strict(str(csv_path))
    assert result.malformed is False, "a short row must not invalidate the whole file"
    assert result.watched_tconsts == {"ttA"}
    assert result.ragged_row_count == 1


def test_parser_row_with_too_many_fields_is_diagnostic_not_malformed(tmp_path):
    csv_path = tmp_path / "user_ratings.csv"
    _write_csv(csv_path, "Const,Title\n", ["ttA,Title,Extra1,Extra2\n"])

    result = parse_csv_strict(str(csv_path))
    assert result.malformed is False, "a long row must not invalidate the whole file"
    assert result.watched_tconsts == {"ttA"}
    assert result.ragged_row_count == 1


def test_parser_blank_const_is_diagnostic_not_malformed(tmp_path):
    csv_path = tmp_path / "user_ratings.csv"
    _write_csv(csv_path, HEADER, ["1,,,,,,,,,,,,,,,,,\n", "2,ttA,,,,,,,,,,,,,,,,\n"])

    result = parse_csv_strict(str(csv_path))
    assert result.malformed is False
    assert result.blank_consts == 1
    assert result.watched_tconsts == {"ttA"}


# ── Q/R/S/T/U/V/W/X: import preview/apply ────────────────────────────

def test_q_preview_makes_no_db_or_csv_change(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", False)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n", "2,ttB,,,,,,,,,,,,,,,,\n"])
    csv_before = csv_path.read_bytes()

    preview = preview_import(conn, str(csv_path))

    assert csv_path.read_bytes() == csv_before
    db_watched_after = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    assert db_watched_after == {"ttA"}  # unchanged
    assert preview["wouldAddCount"] == 1  # ttB
    assert preview["wouldRemoveCount"] == 0
    assert "ttB" in preview["wouldAddSample"]


def test_r_empty_valid_csv_previews_mass_removal_without_applying(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", True)])
    _write_csv(csv_path, HEADER, [])  # header-only, legitimately empty

    preview = preview_import(conn, str(csv_path))

    assert preview["wouldRemoveCount"] == 2
    assert preview["csvCount"] == 0
    db_watched_after = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    assert db_watched_after == {"ttA", "ttB"}, "preview must never mutate the DB"


def test_s_malformed_csv_cannot_be_previewed_or_imported(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, "NoConst\n", ["x\n"])

    with pytest.raises(MalformedCsvError):
        preview_import(conn, str(csv_path))

    with pytest.raises(MalformedCsvError):
        apply_import(
            conn, str(csv_path), confirm=True,
            csv_fingerprint="doesnt-matter", db_watched_fingerprint="doesnt-matter",
        )


def test_missing_csv_cannot_be_previewed_or_imported(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])

    with pytest.raises(MissingCsvError):
        preview_import(conn, str(csv_path))


def test_t_unknown_tconst_blocks_apply(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n", "2,ttNOTREAL,,,,,,,,,,,,,,,,\n"])

    preview = preview_import(conn, str(csv_path))
    assert preview["unknownTconstCount"] == 1
    assert preview["canApply"] is False

    with pytest.raises(UnknownTconstsError):
        apply_import(
            conn, str(csv_path), confirm=True,
            csv_fingerprint=preview["csvFingerprint"],
            db_watched_fingerprint=preview["dbWatchedFingerprint"],
        )
    # DB must be unchanged after a blocked apply
    db_watched_after = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    assert db_watched_after == {"ttA"}


def test_u_apply_requires_confirm_true(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n"])
    preview = preview_import(conn, str(csv_path))

    with pytest.raises(ValueError):
        apply_import(
            conn, str(csv_path), confirm=False,
            csv_fingerprint=preview["csvFingerprint"],
            db_watched_fingerprint=preview["dbWatchedFingerprint"],
        )


def test_v_apply_rejects_changed_csv_fingerprint(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n"])
    preview = preview_import(conn, str(csv_path))

    # CSV changes after preview but before apply
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n", "2,ttZ,,,,,,,,,,,,,,,,\n"])
    conn.execute("INSERT INTO titles VALUES ('ttZ','Z','Z','movie',2000,100,'Drama',0)")
    conn.commit()

    with pytest.raises(ImportConflictError):
        apply_import(
            conn, str(csv_path), confirm=True,
            csv_fingerprint=preview["csvFingerprint"],
            db_watched_fingerprint=preview["dbWatchedFingerprint"],
        )


def test_w_apply_rejects_changed_db_fingerprint(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", False)])
    _write_csv(csv_path, HEADER, ["1,ttA,,,,,,,,,,,,,,,,\n"])
    preview = preview_import(conn, str(csv_path))

    # DB watched state changes after preview but before apply
    conn.execute("UPDATE titles SET isWatched=1 WHERE tconst='ttB'")
    conn.commit()

    with pytest.raises(ImportConflictError):
        apply_import(
            conn, str(csv_path), confirm=True,
            csv_fingerprint=preview["csvFingerprint"],
            db_watched_fingerprint=preview["dbWatchedFingerprint"],
        )


def test_x_successful_apply_updates_db_atomically_to_exact_csv_set(tmp_path):
    db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
    conn = _make_db(db_path, [("ttA", True), ("ttB", False), ("ttC", True)])
    _write_csv(csv_path, HEADER, ["1,ttB,,,,,,,,,,,,,,,,\n", "2,ttC,,,,,,,,,,,,,,,,\n"])
    preview = preview_import(conn, str(csv_path))
    assert preview["canApply"] is True

    result = apply_import(
        conn, str(csv_path), confirm=True,
        csv_fingerprint=preview["csvFingerprint"],
        db_watched_fingerprint=preview["dbWatchedFingerprint"],
    )

    db_watched_after = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    assert db_watched_after == {"ttB", "ttC"}
    assert result["added"] == 1  # ttB
    assert result["removed"] == 1  # ttA
    assert result["inSync"] is True


# ── Fingerprints ──────────────────────────────────────────────────────

def test_fingerprint_is_order_independent_and_deterministic():
    assert compute_fingerprint({"ttB", "ttA"}) == compute_fingerprint(["ttA", "ttB"])
    assert compute_fingerprint({"ttA"}) != compute_fingerprint({"ttB"})


# ── K: CSV mirror lock works cross-process ───────────────────────────

def _hold_csv_lock(csv_path, ready, release):
    import csv_lock as cl
    with cl.exclusive_csv_mirror_access(csv_path):
        ready.set()
        release.wait(timeout=10)


def _try_nonblocking(csv_path, result_queue):
    import csv_lock as cl
    try:
        with cl.exclusive_csv_mirror_access(csv_path, blocking=False):
            result_queue.put("acquired")
    except cl.CsvMirrorBusyError as e:
        result_queue.put(f"busy:{e}")


class TestCsvMirrorLockCrossProcess:
    def test_k_second_process_cannot_acquire_while_held(self, tmp_path):
        csv_path = str(tmp_path / "user_ratings.csv")
        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=_hold_csv_lock, args=(csv_path, ready, release))
        holder.start()
        try:
            assert ready.wait(timeout=10)
            q = ctx.Queue()
            attempt = ctx.Process(target=_try_nonblocking, args=(csv_path, q))
            attempt.start()
            attempt.join(timeout=10)
            outcome = q.get(timeout=5)
            assert outcome.startswith("busy:")
        finally:
            release.set()
            holder.join(timeout=10)

        # after release, a fresh attempt succeeds
        q2 = ctx.Queue()
        attempt2 = ctx.Process(target=_try_nonblocking, args=(csv_path, q2))
        attempt2.start()
        attempt2.join(timeout=10)
        assert q2.get(timeout=5) == "acquired"

    def test_killed_holder_releases_the_lock(self, tmp_path):
        """Same crash-release guarantee R1 proved for db_lifecycle.py's
        flock, now for csv_lock.py's separate lock file: killing the
        holder (SIGKILL, no cleanup code ever runs) must not leave a
        stale logical lock — flock is tied to the open file descriptor,
        not any state recorded inside the (harmless, empty) lock file
        itself, so nothing needs to be cleaned up on disk after a crash.
        """
        csv_path = str(tmp_path / "user_ratings.csv")
        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=_hold_csv_lock, args=(csv_path, ready, release))
        holder.start()
        assert ready.wait(timeout=10)

        holder.kill()
        holder.join(timeout=10)
        assert not holder.is_alive()

        q = ctx.Queue()
        attempt = ctx.Process(target=_try_nonblocking, args=(csv_path, q))
        attempt.start()
        attempt.join(timeout=10)
        assert q.get(timeout=5) == "acquired"

    def test_k_lock_is_isolated_per_csv_path(self, tmp_path):
        path_a = str(tmp_path / "a.csv")
        path_b = str(tmp_path / "b.csv")
        with cl.exclusive_csv_mirror_access(path_a):
            with cl.exclusive_csv_mirror_access(path_b):
                pass  # unrelated paths never contend


class TestStaleReadRaceFixed:
    """R2 controller review gate, section 1/2: sync_watched_csv_from_db()
    originally read the authoritative DB watched set BEFORE acquiring the
    CSV mirror lock. A reconciliation that had to wait behind another
    writer could therefore install DB state that a commit made stale
    while it was waiting.

    This test makes that ordering deterministic via the CSV lock's own
    mutual exclusion, not timing: the main thread holds the CSV lock
    first, starts a second thread that calls sync_watched_csv_from_db
    (which must therefore block trying to acquire the same lock), THEN
    mutates and commits the DB, THEN releases the lock. The child cannot
    proceed past its lock acquisition until release — so with the DB
    read correctly placed after lock acquisition, it is *impossible* for
    the child to observe anything but the post-mutation state, regardless
    of scheduling. flock is per-open-file-description, not per-process,
    so real threads correctly exercise the same lock semantics as real
    separate processes (confirmed separately before writing this test) —
    threads are used here only so the test can share one DB connection
    for the deterministic mutation step.

    A short sleep is used only as a scheduling buffer to let the child
    thread start and reach its (blocking) lock-acquisition attempt before
    the main thread proceeds to mutate — it does not determine
    correctness of the assertion, which is guaranteed by the lock itself
    once the fix is in place. Confirmed separately (via `git stash`) that
    this test fails against the pre-fix code, where the child's DB read
    happens immediately, before it ever touches the CSV lock.
    """

    def test_reconciliation_reflects_state_as_of_lock_acquisition_not_call_time(self, tmp_path):
        db_path = str(tmp_path / "t.db")
        csv_path = str(tmp_path / "user_ratings.csv")
        main_conn = _make_db(db_path, [("ttA", True)])

        child_started = threading.Event()
        child_done = threading.Event()

        def child():
            child_started.set()
            child_conn = sqlite3.connect(db_path)
            sync_watched_csv_from_db(child_conn, csv_path)
            child_conn.close()
            child_done.set()

        with cl.exclusive_csv_mirror_access(csv_path):
            t = threading.Thread(target=child)
            t.start()
            assert child_started.wait(timeout=5)
            # Scheduling buffer only — see class docstring.
            time.sleep(0.1)

            # Still holding the CSV lock: mutate DB state out from under
            # whatever the child may or may not have already read.
            main_conn.execute("UPDATE titles SET isWatched = 0 WHERE tconst = 'ttA'")
            main_conn.commit()

        assert child_done.wait(timeout=5)
        t.join(timeout=5)

        assert _watched_from_csv(csv_path) == set(), (
            "reconciliation must reflect DB state as of when it actually "
            "acquired the CSV lock, not state read before it started "
            "waiting for the lock"
        )


class TestImportApplyConcurrencySafety:
    """R2 controller review gate, sections 4-7: apply_import()'s DB
    comparison and mutation now run inside one BEGIN IMMEDIATE
    transaction, with final-state verification BEFORE commit, and the
    whole operation holds the CSV mirror lock throughout."""

    def test_b_concurrent_writer_blocked_during_apply_transaction(self, tmp_path, monkeypatch):
        """A competing watched-state write attempted while apply_import's
        BEGIN IMMEDIATE transaction is open must not interleave with it —
        it must block/fail with SQLITE_BUSY, never partially apply."""
        db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
        conn = _make_db(db_path, [("ttA", True), ("ttB", False)])
        _write_csv(csv_path, HEADER, ["1,ttB,,,,,,,,,,,,,,,,\n"])
        preview = preview_import(conn, str(csv_path))

        import watched_csv as wc
        real_unknown = wc._unknown_tconsts
        inside_txn = threading.Event()
        may_proceed = threading.Event()

        def paused_unknown(conn_, tconsts):
            # Runs after BEGIN IMMEDIATE (already acquired the write
            # lock) and after the DB fingerprint check, before the
            # UPDATE loop -- a safe, deterministic window to attempt a
            # concurrent write against the same file.
            inside_txn.set()
            may_proceed.wait(timeout=5)
            return real_unknown(conn_, tconsts)

        monkeypatch.setattr(wc, "_unknown_tconsts", paused_unknown)

        apply_result = {}

        def run_apply():
            # A fresh connection created IN this thread — sqlite3
            # connections are thread-affine by default.
            apply_conn = sqlite3.connect(str(db_path))
            apply_result["value"] = apply_import(
                apply_conn, str(csv_path), confirm=True,
                csv_fingerprint=preview["csvFingerprint"],
                db_watched_fingerprint=preview["dbWatchedFingerprint"],
            )
            apply_conn.close()

        t = threading.Thread(target=run_apply)
        t.start()
        assert inside_txn.wait(timeout=5), "apply_import never reached its transaction"

        # Separate connection, short busy timeout so a blocked write
        # raises deterministically within a bounded time instead of
        # hanging for the test's duration.
        other_conn = sqlite3.connect(str(db_path), timeout=0.5)
        blocked = False
        try:
            other_conn.execute("UPDATE titles SET isWatched=1 WHERE tconst='ttA'")
            other_conn.commit()
        except sqlite3.OperationalError:
            blocked = True
        finally:
            other_conn.close()

        may_proceed.set()
        t.join(timeout=5)

        assert blocked, (
            "a concurrent writer must be blocked while apply_import's "
            "transaction is open, not free to interleave with it"
        )
        assert apply_result["value"]["inSync"] is True

    def test_c_verification_failure_before_commit_rolls_back(self, tmp_path, monkeypatch):
        """If the pre-commit final-state check ever finds a mismatch
        (the class of bug it exists to catch), the whole transaction must
        roll back to the exact pre-apply state — not commit a partial or
        sabotaged result first and merely report the problem."""
        db_path, csv_path = tmp_path / "t.db", tmp_path / "user_ratings.csv"
        conn = _make_db(db_path, [("ttA", True), ("ttB", False), ("ttC", False)])
        _write_csv(csv_path, HEADER, ["1,ttB,,,,,,,,,,,,,,,,\n"])
        preview = preview_import(conn, str(csv_path))
        before_watched = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}

        import watched_csv as wc
        real_unknown = wc._unknown_tconsts

        def sabotaged_unknown(conn_, tconsts):
            # Simulate an unaccounted-for watched-state change inside the
            # transaction — exactly the class of bug the pre-commit
            # verification step exists to catch.
            conn_.execute("UPDATE titles SET isWatched=1 WHERE tconst='ttC'")
            return real_unknown(conn_, tconsts)

        monkeypatch.setattr(wc, "_unknown_tconsts", sabotaged_unknown)

        with pytest.raises(RuntimeError, match="verification failed"):
            apply_import(
                conn, str(csv_path), confirm=True,
                csv_fingerprint=preview["csvFingerprint"],
                db_watched_fingerprint=preview["dbWatchedFingerprint"],
            )

        after_watched = {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
        assert after_watched == before_watched, (
            "a pre-commit verification failure must roll back to the exact "
            "pre-apply state"
        )

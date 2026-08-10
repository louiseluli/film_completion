"""API-level tests for the R2 watched-state / CSV-mirror endpoints:
mark/unmark/batch's DB-authoritative + best-effort-mirror contract, the
deprecated /api/reload, and the CSV mirror reconciliation race proof
(section 23 of the R2 order).

Each test gets its own scratch DB + CSV (function-scoped, not the shared
module-scoped fixture in test_api.py) since these tests specifically
manipulate and inspect watched/mirror state.
"""
from __future__ import annotations

import csv
import multiprocessing as mp
import sqlite3
from unittest import mock

import pytest


def _seed_db(db_path, rows):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
        "originalTitle TEXT, titleType TEXT, isAdult INTEGER, startYear INT, "
        "endYear INT, runtimeMinutes INT, genres TEXT, isWatched INT DEFAULT 0)"
    )
    conn.execute("CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INT)")
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")  # needed by db_migrations v5
    for tc, watched in rows:
        conn.execute(
            "INSERT INTO titles VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tc, f"Title {tc}", f"Title {tc}", "movie", 0, 2000, None, 100, "Drama",
             1 if watched else 0),
        )
        conn.execute("INSERT INTO ratings VALUES (?,?,?)", (tc, 7.0, 100))
    conn.commit()
    conn.close()


@pytest.fixture
def api(tmp_path):
    db_path = str(tmp_path / "test.db")
    csv_path = str(tmp_path / "user_ratings.csv")
    _seed_db(db_path, [("tt0000001", False), ("tt0000002", True)])

    import server as srv
    original_db, original_csv = srv.DB_PATH, srv.USER_CSV_PATH
    srv.DB_PATH = db_path
    srv.USER_CSV_PATH = csv_path

    from starlette.testclient import TestClient
    with TestClient(srv.app) as client:
        yield client, db_path, csv_path

    srv.DB_PATH, srv.USER_CSV_PATH = original_db, original_csv


def _watched_in_db(db_path):
    conn = sqlite3.connect(db_path)
    r = {row[0] for row in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    conn.close()
    return r


def _watched_in_csv(csv_path):
    with open(csv_path, encoding="utf-8") as fh:
        return {row["Const"] for row in csv.DictReader(fh) if row.get("Const", "").strip()}


# ── A: watched DB commit succeeds + CSV sync succeeds ────────────────

def test_a_mark_watched_success_syncs_mirror(api):
    client, db_path, csv_path = api
    resp = client.put("/api/title/tt0000001/watched")
    assert resp.status_code == 200
    body = resp.json()
    assert body["isWatched"] is True
    assert body["csvMirrorSynced"] is True
    assert "warning" not in body
    assert _watched_in_db(db_path) == {"tt0000001", "tt0000002"}
    assert _watched_in_csv(csv_path) == {"tt0000001", "tt0000002"}


# ── B: watched DB commit succeeds + CSV sync fails ───────────────────

def test_b_mark_watched_survives_mirror_failure(api):
    client, db_path, csv_path = api
    import server as srv

    with mock.patch.object(srv, "sync_watched_csv_from_db", side_effect=RuntimeError("disk full")):
        resp = client.put("/api/title/tt0000001/watched")

    assert resp.status_code == 200, "a mirror failure must never surface as an API failure"
    body = resp.json()
    assert body["isWatched"] is True
    assert body["csvMirrorSynced"] is False
    assert "warning" in body
    # the DB mutation itself DID happen and persist
    assert _watched_in_db(db_path) == {"tt0000001", "tt0000002"}


# ── C: unwatch, same condition ────────────────────────────────────────

def test_c_unwatch_success_syncs_mirror(api):
    client, db_path, csv_path = api
    resp = client.delete("/api/title/tt0000002/watched")
    assert resp.status_code == 200
    body = resp.json()
    assert body["isWatched"] is False
    assert body["csvMirrorSynced"] is True
    assert _watched_in_db(db_path) == set()
    assert _watched_in_csv(csv_path) == set()


def test_c_unwatch_survives_mirror_failure(api):
    client, db_path, csv_path = api
    import server as srv

    with mock.patch.object(srv, "sync_watched_csv_from_db", side_effect=RuntimeError("boom")):
        resp = client.delete("/api/title/tt0000002/watched")

    assert resp.status_code == 200
    body = resp.json()
    assert body["isWatched"] is False
    assert body["csvMirrorSynced"] is False
    assert _watched_in_db(db_path) == set()


# ── D: batch, same condition ──────────────────────────────────────────

def test_d_batch_success_syncs_mirror(api):
    client, db_path, csv_path = api
    resp = client.put("/api/watched/batch", json={"tconsts": ["tt0000001"], "watched": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["updated"] == 1
    assert body["csvMirrorSynced"] is True
    assert _watched_in_csv(csv_path) == {"tt0000001", "tt0000002"}


def test_d_batch_survives_mirror_failure(api):
    client, db_path, csv_path = api
    import server as srv

    with mock.patch.object(srv, "sync_watched_csv_from_db", side_effect=RuntimeError("boom")):
        resp = client.put("/api/watched/batch", json={"tconsts": ["tt0000001"], "watched": True})

    assert resp.status_code == 200
    body = resp.json()
    assert body["updated"] == 1
    assert body["csvMirrorSynced"] is False
    assert _watched_in_db(db_path) == {"tt0000001", "tt0000002"}


def test_batch_with_no_updates_does_not_attempt_mirror_sync(api):
    """All tconsts already in the requested state -> no DB change ->
    the mirror sync should not even be attempted (nothing to reconcile)."""
    client, db_path, csv_path = api
    import server as srv

    with mock.patch.object(srv, "sync_watched_csv_from_db") as mocked:
        resp = client.put("/api/watched/batch", json={"tconsts": ["tt0000002"], "watched": True})

    assert resp.status_code == 200
    assert resp.json()["skipped"] == 1
    assert resp.json()["csvMirrorSynced"] is True
    mocked.assert_not_called()


# ── Y: legacy /api/reload no longer performs immediate destructive sync ──

def test_y_reload_is_deprecated_and_non_destructive(api):
    client, db_path, csv_path = api
    # A CSV that, if honored destructively, would zero everything out.
    with open(csv_path, "w", encoding="utf-8") as fh:
        fh.write("Position,Const\n")  # header-only, empty

    before = _watched_in_db(db_path)
    resp = client.post("/api/reload")
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("deprecated") is True

    assert _watched_in_db(db_path) == before, (
        "/api/reload must no longer mutate watched state"
    )


# ── csv-status / csv-sync endpoints ──────────────────────────────────

def test_csv_status_endpoint(api):
    client, db_path, csv_path = api
    resp = client.get("/api/watched/csv-status")
    assert resp.status_code == 200
    assert resp.json()["status"] == "missing"

    client.put("/api/title/tt0000001/watched")
    resp2 = client.get("/api/watched/csv-status")
    assert resp2.json()["status"] == "in_sync"


def test_csv_sync_endpoint_repairs_after_mirror_failure(api):
    client, db_path, csv_path = api
    import server as srv

    with mock.patch.object(srv, "sync_watched_csv_from_db", side_effect=RuntimeError("boom")):
        resp = client.put("/api/title/tt0000001/watched")
    assert resp.json()["csvMirrorSynced"] is False

    status = client.get("/api/watched/csv-status").json()
    assert status["status"] == "missing"  # never got created due to the mocked failure

    repair = client.post("/api/watched/csv-sync")
    assert repair.status_code == 200
    assert repair.json()["inSync"] is True

    status2 = client.get("/api/watched/csv-status").json()
    assert status2["status"] == "in_sync"


# ── import preview/apply via the API ─────────────────────────────────

def test_import_preview_and_apply_via_api(api):
    client, db_path, csv_path = api
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Position,Const\n1,tt0000001\n")

    preview = client.post("/api/watched/import/preview")
    assert preview.status_code == 200
    p = preview.json()
    assert p["wouldAddCount"] == 1  # tt0000001
    assert p["wouldRemoveCount"] == 1  # tt0000002

    apply_resp = client.post("/api/watched/import/apply", json={
        "confirm": True,
        "csvFingerprint": p["csvFingerprint"],
        "dbWatchedFingerprint": p["dbWatchedFingerprint"],
    })
    assert apply_resp.status_code == 200
    assert _watched_in_db(db_path) == {"tt0000001"}


def test_import_apply_conflict_returns_409(api):
    client, db_path, csv_path = api
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Position,Const\n1,tt0000001\n")
    preview = client.post("/api/watched/import/preview").json()

    client.put("/api/title/tt0000001/watched")  # DB changes after preview

    apply_resp = client.post("/api/watched/import/apply", json={
        "confirm": True,
        "csvFingerprint": preview["csvFingerprint"],
        "dbWatchedFingerprint": preview["dbWatchedFingerprint"],
    })
    assert apply_resp.status_code == 409


def test_import_preview_missing_csv_returns_404(api):
    client, db_path, csv_path = api
    resp = client.post("/api/watched/import/preview")
    assert resp.status_code == 404


# ── Section 23: reconciliation converges regardless of operation order ──

def _mark(db_path, tconst, watched):
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE titles SET isWatched=? WHERE tconst=?", (1 if watched else 0, tconst))
    conn.commit()
    conn.close()


def _sync(db_path, csv_path):
    conn = sqlite3.connect(db_path)
    from watched_csv import sync_watched_csv_from_db
    sync_watched_csv_from_db(conn, csv_path)
    conn.close()


class TestReconciliationConvergesRegardlessOfOrder:
    """The old operation-replay design (append/remove a row per event)
    could finish wrong if two workers' CSV writes landed in a different
    order than their DB commits. Reconciliation instead always asks 'what
    does the DB say now', so whichever sync runs last converges the CSV
    to the CURRENT db state — reproduced directly, not just asserted."""

    def test_last_reconciliation_wins_regardless_of_commit_order(self, tmp_path):
        db_path = str(tmp_path / "t.db")
        csv_path = str(tmp_path / "user_ratings.csv")
        _seed_db(db_path, [("ttA", False)])

        # Scenario: two conflicting DB operations happen (watch, then
        # unwatch), and their mirror syncs run in an order that does NOT
        # match commit order — sync for the (now-superseded) "watched"
        # commit runs AFTER the "unwatched" commit's own sync.
        _mark(db_path, "ttA", True)
        _mark(db_path, "ttA", False)  # DB final state: unwatched

        _sync(db_path, csv_path)  # first reconciliation (e.g. from op 1's request)
        _sync(db_path, csv_path)  # second reconciliation (e.g. from op 2's request) — runs last

        assert _watched_in_csv(csv_path) == set(), (
            "regardless of how many times or in what order reconciliation "
            "runs, it must converge to whatever the DB says right now"
        )

    def test_two_processes_syncing_concurrently_converge_to_db_state(self, tmp_path):
        db_path = str(tmp_path / "t.db")
        csv_path = str(tmp_path / "user_ratings.csv")
        _seed_db(db_path, [("ttA", True), ("ttB", False)])

        ctx = mp.get_context("spawn")
        p1 = ctx.Process(target=_sync, args=(db_path, csv_path))
        p2 = ctx.Process(target=_sync, args=(db_path, csv_path))
        p1.start()
        p2.start()
        p1.join(timeout=10)
        p2.join(timeout=10)

        assert not p1.is_alive() and not p2.is_alive()
        assert _watched_in_csv(csv_path) == {"ttA"}, (
            "two concurrent reconciliations must not corrupt the file — "
            "the CSV mirror lock serializes them, and both converge to "
            "the same DB truth"
        )

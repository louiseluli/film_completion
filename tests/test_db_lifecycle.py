"""Tests for db_lifecycle.py's inter-process DB lifecycle coordination.

Regression coverage for: pipeline/build_database.py used to take a raw
filesystem copy of the live database and later swap it back in with no
coordination with the running server or any other DB-writing process. A
write committed to the live database after the copy was taken — even a
fully committed, checkpointed one — was silently discarded once the
rebuilt workspace replaced it (reproduced directly during the Part 2C-2
audit). These tests prove the new shared/exclusive lock makes that race
structurally impossible: a rebuild cannot begin while an ordinary DB user
is active, and an ordinary DB user cannot begin while a rebuild is
in-flight.

flock(2) locks are associated with the open file description, not simply
the owning process, but ``LOCK_NB`` blocking behavior between two lock
holders is still most meaningfully proven across real process boundaries
(matching how the server and pipeline/build_database.py actually run in
production) rather than via threads in one interpreter, so tests B, C,
and I below use multiprocessing.
"""

from __future__ import annotations

import multiprocessing as mp
import sqlite3

import pytest

import db_lifecycle as dl


# ── Worker functions for cross-process tests (must be module-level and
#    self-contained so they can be pickled by the 'spawn' start method) ──

def _hold_shared_until_released(db_path: str, ready: "mp.Event", release: "mp.Event") -> None:
    import db_lifecycle as dl  # re-import in the child interpreter

    with dl.shared_database_access(db_path):
        ready.set()
        release.wait(timeout=10)


def _hold_exclusive_until_released(db_path: str, ready: "mp.Event", release: "mp.Event") -> None:
    import db_lifecycle as dl

    with dl.exclusive_database_rebuild(db_path):
        ready.set()
        release.wait(timeout=10)


def _try_exclusive_nonblocking(db_path: str, result_queue: "mp.Queue") -> None:
    import db_lifecycle as dl

    try:
        with dl.exclusive_database_rebuild(db_path):
            result_queue.put("acquired")
    except dl.DatabaseBusyError as e:
        result_queue.put(f"busy:{e}")


def _try_shared_nonblocking(db_path: str, result_queue: "mp.Queue") -> None:
    import db_lifecycle as dl

    try:
        with dl.shared_database_access(db_path):
            result_queue.put("acquired")
    except dl.DatabaseBusyError as e:
        result_queue.put(f"busy:{e}")


def _hold_shared_and_signal(db_path: str, ready: "mp.Event", release: "mp.Event") -> None:
    import db_lifecycle as dl

    with dl.shared_database_access(db_path):
        ready.set()
        release.wait(timeout=10)


def _try_shared_and_write(db_path: str, target_db_path: str, result_queue: "mp.Queue") -> None:
    """Simulate an application writer: acquire shared access, then make a
    real SQLite write, proving the write only happens if (and after) the
    lock was actually obtainable."""
    import db_lifecycle as dl

    try:
        with dl.shared_database_access(db_path):
            conn = sqlite3.connect(target_db_path)
            conn.execute("UPDATE titles SET isWatched = 1 WHERE tconst = 'tt_race'")
            conn.commit()
            conn.close()
            result_queue.put("wrote")
    except dl.DatabaseBusyError as e:
        result_queue.put(f"busy:{e}")


@pytest.fixture
def lock_target(tmp_path):
    """A stable scratch path for the lock file — never a real database,
    just an on-disk anchor distinct per test."""
    return str(tmp_path / "scratch.db")


class TestInProcessSemantics:
    def test_two_shared_locks_coexist(self, lock_target):
        with dl.shared_database_access(lock_target):
            with dl.shared_database_access(lock_target):
                pass  # no exception — multiple ordinary DB users may coexist

    def test_exclusive_fails_fast_while_shared_held(self, lock_target):
        with dl.shared_database_access(lock_target):
            with pytest.raises(dl.DatabaseBusyError):
                with dl.exclusive_database_rebuild(lock_target):
                    pass

    def test_shared_fails_fast_while_exclusive_held(self, lock_target):
        with dl.exclusive_database_rebuild(lock_target):
            with pytest.raises(dl.DatabaseBusyError):
                with dl.shared_database_access(lock_target):
                    pass

    def test_lock_path_is_isolated_per_db_path(self, tmp_path):
        """A test/scratch DB_PATH must never contend with a different
        DB_PATH's lock — otherwise unrelated tests (or a real server) could
        spuriously block each other."""
        path_a = str(tmp_path / "a.db")
        path_b = str(tmp_path / "b.db")
        with dl.exclusive_database_rebuild(path_a):
            # A completely different db_path's lock is unaffected.
            with dl.shared_database_access(path_b):
                pass


class TestCrossProcessSemantics:
    """Tests B, C, and I from the Part 2 Repair R1 order."""

    def test_b_exclusive_blocked_by_shared_then_succeeds_after_release(self, lock_target):
        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        release = ctx.Event()
        holder = ctx.Process(
            target=_hold_shared_until_released, args=(lock_target, ready, release)
        )
        holder.start()
        try:
            assert ready.wait(timeout=10), "child never acquired the shared lock"

            # Exclusive acquisition must fail fast while shared is held.
            with pytest.raises(dl.DatabaseBusyError):
                with dl.exclusive_database_rebuild(lock_target):
                    pass
        finally:
            release.set()
            holder.join(timeout=10)

        # Now that the shared holder released, exclusive must succeed.
        with dl.exclusive_database_rebuild(lock_target):
            pass

    def test_c_shared_blocked_by_exclusive(self, lock_target):
        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        release = ctx.Event()
        holder = ctx.Process(
            target=_hold_exclusive_until_released, args=(lock_target, ready, release)
        )
        holder.start()
        try:
            assert ready.wait(timeout=10), "child never acquired the exclusive lock"

            with pytest.raises(dl.DatabaseBusyError):
                with dl.shared_database_access(lock_target):
                    pass
        finally:
            release.set()
            holder.join(timeout=10)

    def test_i_old_t0_t3_failure_becomes_impossible(self, lock_target, tmp_path):
        """The old failure mode: a write committed to the live DB during a
        rebuild silently disappears. Proves the new invariant instead: a
        simulated application writer literally cannot make its write while
        the exclusive rebuild lock is held, and can once it is released —
        coordination, not merely observing that a write would be lost.
        """
        target_db = str(tmp_path / "app.db")
        conn = sqlite3.connect(target_db)
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, isWatched INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO titles VALUES ('tt_race', 0)")
        conn.commit()
        conn.close()

        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        release = ctx.Event()
        rebuild = ctx.Process(
            target=_hold_exclusive_until_released, args=(lock_target, ready, release)
        )
        rebuild.start()
        assert ready.wait(timeout=10), "rebuild process never acquired the exclusive lock"

        try:
            result_queue = ctx.Queue()
            writer = ctx.Process(
                target=_try_shared_and_write, args=(lock_target, target_db, result_queue)
            )
            writer.start()
            writer.join(timeout=10)
            outcome = result_queue.get(timeout=5)
            assert outcome.startswith("busy:"), (
                f"writer should have been blocked by the in-progress rebuild, got: {outcome}"
            )
        finally:
            release.set()
            rebuild.join(timeout=10)

        # T1's write did NOT happen while the lock was held.
        conn = sqlite3.connect(target_db)
        assert conn.execute(
            "SELECT isWatched FROM titles WHERE tconst='tt_race'"
        ).fetchone()[0] == 0
        conn.close()

        # Now that the rebuild has released the lock, the writer succeeds
        # and its write genuinely persists.
        result_queue = ctx.Queue()
        writer = ctx.Process(
            target=_try_shared_and_write, args=(lock_target, target_db, result_queue)
        )
        writer.start()
        writer.join(timeout=10)
        assert result_queue.get(timeout=5) == "wrote"

        conn = sqlite3.connect(target_db)
        assert conn.execute(
            "SELECT isWatched FROM titles WHERE tconst='tt_race'"
        ).fetchone()[0] == 1
        conn.close()

    def test_two_separate_processes_hold_shared_simultaneously(self, lock_target):
        """Multiple ordinary DB users (e.g. the server plus a concurrent
        CLI pipeline run, or multiple server workers) must be able to hold
        the shared lock at the same time — the lifecycle lock only ever
        blocks the shared/exclusive combination, never shared/shared."""
        ctx = mp.get_context("spawn")
        ready_a, release_a = ctx.Event(), ctx.Event()
        ready_b, release_b = ctx.Event(), ctx.Event()
        proc_a = ctx.Process(
            target=_hold_shared_and_signal, args=(lock_target, ready_a, release_a)
        )
        proc_b = ctx.Process(
            target=_hold_shared_and_signal, args=(lock_target, ready_b, release_b)
        )
        proc_a.start()
        proc_b.start()
        try:
            assert ready_a.wait(timeout=10) and ready_b.wait(timeout=10), (
                "both processes should be able to hold the shared lock at once"
            )
        finally:
            release_a.set()
            release_b.set()
            proc_a.join(timeout=10)
            proc_b.join(timeout=10)


class TestCrashSemantics:
    """Section 11 of the R1 review gate: a lock holder that crashes
    (rather than exiting cleanly) must still release the lock — flock is
    tied to the open file descriptor, so the OS reclaims it on process
    death regardless of cause, with nothing left to "clean up" on disk."""

    def test_killed_shared_holder_releases_the_lock(self, lock_target):
        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        release = ctx.Event()  # never set — this process will be killed, not released
        holder = ctx.Process(
            target=_hold_shared_until_released, args=(lock_target, ready, release)
        )
        holder.start()
        assert ready.wait(timeout=10), "child never acquired the shared lock"

        holder.kill()  # SIGKILL — no cleanup code in the child ever runs
        holder.join(timeout=10)
        assert not holder.is_alive()

        # A brand-new exclusive acquisition must succeed immediately —
        # nothing about the lock file itself blocks it, and no stale
        # process-registry state exists anywhere to clear first.
        with dl.exclusive_database_rebuild(lock_target):
            pass

    def test_killed_exclusive_holder_releases_the_lock(self, lock_target):
        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        release = ctx.Event()
        holder = ctx.Process(
            target=_hold_exclusive_until_released, args=(lock_target, ready, release)
        )
        holder.start()
        assert ready.wait(timeout=10), "child never acquired the exclusive lock"

        holder.kill()
        holder.join(timeout=10)
        assert not holder.is_alive()

        with dl.shared_database_access(lock_target):
            pass


class TestServerLifespanBusyRebuild:
    """Section 7 of the R1 review gate: a rebuild active at server startup
    must cause a clear, typed startup failure — not open the database
    anyway and not surface as an unrelated/obscure exception."""

    def test_server_startup_fails_clearly_when_rebuild_in_progress(self, tmp_path):
        import server as srv

        scratch_db = str(tmp_path / "app.db")
        original_db_path = srv.DB_PATH
        srv.DB_PATH = scratch_db
        try:
            with dl.exclusive_database_rebuild(scratch_db):
                from starlette.testclient import TestClient

                with pytest.raises(dl.DatabaseBusyError):
                    with TestClient(srv.app):
                        pass  # should never get here — startup must fail first
        finally:
            srv.DB_PATH = original_db_path

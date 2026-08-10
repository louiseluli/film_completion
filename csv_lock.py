"""
Inter-process coordination for the watched-state CSV mirror.

This is deliberately a SEPARATE lock from db_lifecycle.py. The two answer
different questions:

- db_lifecycle.py: "Can the canonical SQLite database be replaced right
  now?" (rebuild vs. everyone else)
- csv_lock.py: "Who may rewrite the CSV mirror file right now?" (mutual
  exclusion among concurrent mirror reconciliations/imports)

Reusing one lock for both would conflate two unrelated resources — the
CSV mirror can legitimately be reconciled while the DB lifecycle lock is
merely held shared (normal server operation), and rebuilding the
canonical DB has nothing to do with who is currently rewriting the CSV.

Built on flock(2) via the stdlib `fcntl` module, exclusive-only (there is
no "shared" mode for CSV mirror writers — only one reconciliation may run
at a time). Released automatically on process exit, including a crash,
since flock is tied to the lifetime of the open file descriptor.
"""
from __future__ import annotations

import contextlib
import fcntl
import os


class CsvMirrorBusyError(RuntimeError):
    """Raised when the CSV mirror lock cannot be acquired immediately
    because another process is currently reconciling/importing it."""


def _lock_path(csv_path: str) -> str:
    return csv_path + ".mirror.lock"


@contextlib.contextmanager
def exclusive_csv_mirror_access(csv_path: str, *, blocking: bool = True):
    """Acquire exclusive access to the CSV mirror for *csv_path*.

    Blocks by default (unlike the DB lifecycle lock) — CSV mirror
    reconciliation is fast (a small file write, not a multi-gigabyte
    rebuild), so a brief wait for a concurrent reconciliation to finish is
    preferable to failing a watched-state mutation's mirror sync outright.
    Pass blocking=False for callers that need a fail-fast, non-blocking
    check instead (e.g. read-only status callers that must never wait).
    """
    lock_path = _lock_path(csv_path)
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    fh = open(lock_path, "a")
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
        fcntl.flock(fh.fileno(), flags)
    except BlockingIOError:
        fh.close()
        raise CsvMirrorBusyError(
            f"CSV mirror at {csv_path} is currently being written by "
            "another process. Try again shortly."
        ) from None
    try:
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()

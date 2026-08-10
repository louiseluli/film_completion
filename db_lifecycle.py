"""
Inter-process lifecycle coordination for the Film Completion SQLite database.

Two participant classes share one advisory lock file:

- Ordinary DB users (the running API server, and standalone enrichment/
  feature/Cinemorgue CLI pipelines) hold a SHARED lock for as long as they
  may read/write the live database.
- A canonical rebuild (pipeline/build_database.py) holds an EXCLUSIVE lock
  for its entire snapshot -> workspace work -> validation -> cutover
  sequence.

Built on flock(2) via the stdlib `fcntl` module: any number of processes
may hold the shared lock concurrently; the exclusive lock can only be
acquired once nothing holds the shared lock, and the shared lock cannot be
acquired while the exclusive lock is held. A lock is released automatically
if its holding process exits for any reason (including a crash), since
flock is tied to the lifetime of the open file descriptor — there is
nothing to "clean up" after an unclean shutdown.

This exists because a raw filesystem copy of the live database (the
previous rebuild strategy) can race an application write: a write
committed after the copy is taken, but before the rebuilt database is
swapped into place, is silently discarded when the swap completes. The
lock makes that race structurally impossible rather than merely unlikely.

This lock coordinates exactly one thing: a canonical rebuild versus
everyone else. It is NOT a general write-serialization mechanism between
ordinary DB users — two shared holders (e.g. the running server and a
concurrent enrichment CLI run) may both hold the lock and both write to
the database at the same time; SQLite's own locking (busy_timeout, WAL)
is what arbitrates between them, exactly as it always has.
"""
from __future__ import annotations

import contextlib
import fcntl
import os

_BUSY_FOR_ACCESS = (
    "Cannot access the Film Completion database: a canonical rebuild is "
    "currently in progress. Wait for it to finish and retry."
)
_BUSY_FOR_REBUILD = (
    "Cannot rebuild Film Completion while the API or another database "
    "writer is running. Stop the server/database-writing pipeline and "
    "retry."
)


class DatabaseBusyError(RuntimeError):
    """Raised when a lifecycle lock cannot be acquired immediately because
    another participant currently holds an incompatible lock."""


def _lock_path(db_path: str | None) -> str:
    """Resolve the lock file path for *db_path*.

    *db_path* is deliberately a parameter, not a module-level constant
    resolved once at import time: callers (server.py, build_database.py,
    tests) each hold their own possibly-monkeypatched DB_PATH, and the
    lock file must track whichever database is actually in play — a test
    pointed at a scratch DB must never contend for, or be blocked by,
    the real production lock file.
    """
    if db_path is None:
        from config import DB_PATH as _configured_db_path

        db_path = _configured_db_path
    return db_path + ".lifecycle.lock"


def _open_lock_file(db_path: str | None):
    path = _lock_path(db_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # 'a' so the file is created if missing without truncating a lock file
    # some other process might (in principle) already have open.
    return open(path, "a")


@contextlib.contextmanager
def shared_database_access(db_path: str | None = None):
    """Acquire the DB lifecycle lock in SHARED mode.

    Any number of ordinary DB users may hold this simultaneously. Fails
    fast with DatabaseBusyError — rather than blocking indefinitely — if a
    canonical rebuild currently holds the exclusive lock, so a caller
    (server startup, a pipeline CLI) can report a clear reason instead of
    hanging.
    """
    fh = _open_lock_file(db_path)
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise DatabaseBusyError(_BUSY_FOR_ACCESS) from None
    try:
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


@contextlib.contextmanager
def exclusive_database_rebuild(db_path: str | None = None):
    """Acquire the DB lifecycle lock in EXCLUSIVE mode, for a canonical
    rebuild. Fails fast with DatabaseBusyError if any ordinary DB user
    currently holds the shared lock, rather than waiting indefinitely for
    the server (or a pipeline job) to stop.
    """
    fh = _open_lock_file(db_path)
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise DatabaseBusyError(_BUSY_FOR_REBUILD) from None
    try:
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()

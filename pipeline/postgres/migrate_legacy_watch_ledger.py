"""One-time (but safely rerunnable) conversion of the legacy watched
collection (personal.user_watch_events, migration 004 -- the simple
"isWatched" boolean-equivalent import) into the new watch ledger
(migration 013) as completed-watch evidence.

Honesty constraints, per the executor order:
  - We do NOT know the real date any of these 2,357 titles were
    watched. `started_at`/`completed_at` are NEVER invented as if they
    were real viewing dates -- they're set to the September watch-list
    snapshot's registration time, explicitly marked
    started_at_precision='unknown_estimated', completed_at=NULL.
  - IMDb's "Date Rated" (already stored as user_watch_events.rated_at)
    is a RATING date, not a watch date -- it populates watch_sessions.
    rated_at (kept structurally separate from completed_at), never
    completed_at.
  - Idempotent: keyed by a per-title idempotency_key on the completed
    event, so rerunning skips titles already migrated rather than
    creating duplicate sessions/events.
"""
from __future__ import annotations

import psycopg2.extras


def migrate_legacy_watched_titles(conn, user_id: int, csv_snapshot_id: str) -> dict:
    cur = conn.cursor()

    cur.execute(
        "SELECT registered_at FROM provenance.source_snapshots WHERE snapshot_id = %s", (csv_snapshot_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"Unknown source snapshot {csv_snapshot_id!r} -- register it first.")
    snapshot_registered_at = row[0]

    cur.execute("SELECT tconst, rating, rated_at FROM personal.user_watch_events WHERE user_id = %s", (user_id,))
    legacy_rows = cur.fetchall()

    idempotency_keys = [f"legacy_migration:{user_id}:{t}" for t, _r, _ra in legacy_rows]
    cur.execute(
        "SELECT idempotency_key FROM personal.watch_events WHERE idempotency_key = ANY(%s)", (idempotency_keys,),
    )
    prefix = f"legacy_migration:{user_id}:"
    already_migrated = {k.removeprefix(prefix) for (k,) in cur.fetchall()}

    to_migrate = [(t, r, ra) for t, r, ra in legacy_rows if t not in already_migrated]

    session_rows = []
    for tconst, rating, rated_at in to_migrate:
        session_rows.append((
            user_id, tconst, snapshot_registered_at, "unknown_estimated",
            "watched", "legacy_csv_import", rating, rated_at,
        ))

    new_sessions = {}
    if session_rows:
        for row_data in session_rows:
            cur.execute(
                "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, started_at_precision, "
                "current_status, source_platform, rating, rated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING session_id, tconst", row_data,
            )
            session_id, tconst = cur.fetchone()
            new_sessions[tconst] = session_id

        event_rows = [
            (new_sessions[t], user_id, t, "completed", snapshot_registered_at, "unknown_estimated",
             "legacy_migration", csv_snapshot_id, f"legacy_migration:{user_id}:{t}")
            for t, _r, _ra in to_migrate
        ]
        psycopg2.extras.execute_values(
            cur, "INSERT INTO personal.watch_events (session_id, user_id, tconst, event_type, occurred_at, "
            "occurred_at_precision, source, source_reference, idempotency_key) VALUES %s "
            "ON CONFLICT (idempotency_key) DO NOTHING", event_rows,
        )
    conn.commit()

    return {
        "total_legacy_titles": len(legacy_rows),
        "newly_migrated": len(to_migrate),
        "already_migrated_skipped": len(already_migrated),
        "ratings_carried_over": sum(1 for _t, r, _ra in to_migrate if r is not None),
    }

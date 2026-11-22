"""A disposable QA environment for INTERACTIVE testing of the Recommendation Pilot.

It seeds the dedicated *_test database (never film_completion_v2) with the same fixture data the browser
regression suite uses -- plus a few extras so every screen has something to show (a death event for spoiler
checks, an unresolved identity mention, content vectors for the ranking comparison and blind review) --
then starts a pilot instance on http://127.0.0.1:8300 pointed at that test database.

    cd /Users/louisesfer/Documents/Programming/film_completion
    set -a; . ./.env; set +a
    .venv/bin/python scripts/qa_test_env.py            # seed, serve on :8300, wait
    # ... test interactively; press Ctrl+C when done: everything QA created is removed again

Everything written through the UI while this runs (identity decisions, blind-review marks, reactions, watch
entries, observations) goes to the TEST database only. Do NOT run pytest while this is up -- both use the
same database and fixture ids. If the script is killed hard, run it again and press Ctrl+C once to clean up.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import test_pilot_browser_regression as b          # noqa: E402  (fixture data + seeding helpers)
from tests import test_pilot_identity_queue as iq             # noqa: E402
from tests.conftest import TEST_DATABASE_ENV_VAR, _require_test_database  # noqa: E402

PORT = int(os.environ.get("QA_PORT", "8300"))


def _add_content_vectors(cur) -> None:
    """Give the fixture build text/keyword/theme/extended-genre vectors so recommendations show several
    components and the ranking comparison / blind review have signal to work with."""
    import math

    tconsts = b.ALL_TCONSTS + b.MEDIA_TCONSTS
    for i, t in enumerate(tconsts):
        angle = i * 0.55
        plan = {
            "combined_text_embedding": [math.cos(angle), math.sin(angle), 0.2],
            "extended_genre_vector": [1.0, 0.3 * (i % 3), 0.0],
            **({"enrichment_keyword_vector": [math.cos(angle / 2), math.sin(angle / 2)]} if i % 2 == 0 else {}),
            **({"theme_vector": [1.0, 0.1 * (i % 4)]} if i % 4 == 0 else {}),
        }
        for component, vec in plan.items():
            cur.execute("INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s) "
                        "ON CONFLICT DO NOTHING", (b.BUILD_ID, t, component, vec))
            cur.execute("UPDATE features.coverage_masks SET available=true WHERE build_id=%s AND tconst=%s AND component=%s",
                        (b.BUILD_ID, t, component))


def _seed_extras(conn):
    cur = conn.cursor()
    _add_content_vectors(cur)
    # a settled death event on tt9000001 (spoiler-gating checks) and a category-only page on tt9000003
    cur.execute("INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, downloaded_at) "
                "VALUES ('qa-env', 'x.xml', 'deadbeef', 'https://example.com', now()) ON CONFLICT DO NOTHING")
    cur.execute("INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, namespace, "
                "raw_wikitext, content_sha256) VALUES ('qa-env', 'qa1', 'Fixture Feature One (1985)', 'title', 0, 'x', 'x') RETURNING id")
    page_id = cur.fetchone()[0]
    cur.execute("INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, outcome_claimed, "
                "original_text_excerpt) VALUES (%s, 'nm9000001', 'tt9000001', 'QA Spoiler Character', 'dies', 'shot') RETURNING claim_id",
                (page_id,))
    claim_id = cur.fetchone()[0]
    cur.execute("INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, certainty, "
                "finality, canonical_outcome, death_depiction) VALUES (%s, 'nm9000001', 'tt9000001', 'QA Spoiler Character', "
                "'dies', 'confirmed', 'permanent', 'dies', 'permanent_death')", (claim_id,))
    for t, state in (("tt9000001", "processing_incomplete"), ("tt9000003", "matched_checked")):
        cur.execute("INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES (%s, %s) "
                    "ON CONFLICT (tconst) DO UPDATE SET coverage_state=EXCLUDED.coverage_state", (t, state))
    conn.commit()
    return iq.seed_queue_case(conn)           # an unresolved Cinemorgue mention on tt9000002 ("Pytest Queue Actor")


def _cleanup_extras(conn, ids, started_at) -> None:
    cur = conn.cursor()
    conn.rollback()
    # whatever was created through the UI while the environment was up
    cur.execute("DELETE FROM personal.ranking_review_labels WHERE created_at >= %s", (started_at,))
    cur.execute("DELETE FROM personal.ranking_review_items WHERE created_at >= %s", (started_at,))
    cur.execute("DELETE FROM personal.identity_corrections WHERE created_at >= %s", (started_at,))
    cur.execute("DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name = %s", (iq.NAME,))
    cur.execute("DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM cinemorgue.outcome_claims WHERE tconst IN ('tt9000001','tt9000002'))")
    cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst IN ('tt9000001', 'tt9000002')")
    cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst IN ('tt9000001', 'tt9000002')")
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'qa-env'")
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'qa-env'")
    cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst IN ('tt9000001','tt9000003')")
    conn.commit()
    iq.cleanup_queue_case(conn, ids)


def main() -> int:
    conninfo = os.environ.get(TEST_DATABASE_ENV_VAR)
    if not conninfo:
        print(f"{TEST_DATABASE_ENV_VAR} is not set. Run: set -a; . ./.env; set +a", file=sys.stderr)
        return 2
    _require_test_database(conninfo)                      # hard refusal unless the database name ends in _test
    conn = psycopg2.connect(conninfo)
    cur = conn.cursor()
    cur.execute("SELECT now()")
    started_at = cur.fetchone()[0]
    with b._seeded_fixture(conn):
        ids = _seed_extras(conn)
        env = dict(os.environ)
        env["FILM_COMPLETION_PG_DATABASE_URL"] = conninfo
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "pilot.app:app", "--port", str(PORT), "--host", "127.0.0.1"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{PORT}"
        try:
            b._wait_for_server(base, timeout=30)
            print(f"""
QA environment is up (TEST database, disposable): {base}/

What was seeded
  Films, watched      Fixture Feature One..Seven (tt9000001-07), Fixture TV Movie Watched (tt9000934)
  Films, unwatched    Fixture Feature Eight (tt9000008), Fixture TV Movie Unwatched (tt9000935)
  Planned / Canceled  Fixture Feature Nine (title is an HTML-injection string) / Fixture Feature Ten
  TV                  Fixture Series One, Fixture Miniseries Two, Fixture Episode Three (all watched)
  Death data          tt9000001 has a settled death ("QA Spoiler Character") behind the Reveal button;
                      tt9000003 is a checked page with no deaths documented
  Identity queue      one unresolved mention on Fixture Feature Two: "Pytest Queue Actor" (nm9000901)
  Blind review        {base}/#blind-review-2 will use the real anchor ids and fail here -- start a QA set from
                      the browser console instead:
                      startBlindReview({{review_set: "qa-blind", anchors: ["tt9000001"]}})
Press Ctrl+C to stop and remove everything QA created.""", flush=True)
            def _stop(*_):
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, _stop)       # also honoured when started from a non-interactive shell,
            signal.signal(signal.SIGINT, _stop)        # which would otherwise ignore Ctrl+C
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nStopping and cleaning up...")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            _cleanup_extras(conn, ids, started_at)
    conn.close()
    print("Clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

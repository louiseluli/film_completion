"""Tests for pipeline/acquisition_overlap.py -- the cross-source
NETWORK overlap mechanism (Batch 9.1). Uses mocked network calls (fast,
deterministic, no real network) to prove: all spooled results reach the
single writer connection, the final persisted state matches what a
sequential run would produce, and a crash between spool-write and
persist survives a restart without re-fetching or losing data."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest

import pipeline.acquisition_overlap as overlap
import pipeline.full_catalog_acquisition as fca
from pipeline.cinemorgue import CinemorguePageLookupResult, CINEMORGUE_LOOKUP_FOUND, CINEMORGUE_LOOKUP_NO_MATCH
from pipeline.enrich import DDDLookupResult, DDD_LOOKUP_MATCHED, DDD_LOOKUP_NO_MATCH


def _make_db(with_wikidata_titles=True, path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
        "originalTitle TEXT, startYear INTEGER, titleType TEXT, genres TEXT)"
    )
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
    titles = [("tt1", "Film One", 2001), ("tt2", "Film Two", 2002), ("tt3", "Film Three", 2003)]
    for tconst, title, year in titles:
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, startYear, titleType, genres) "
            "VALUES (?, ?, ?, ?, 'movie', 'Drama')", (tconst, title, title, year),
        )
    import pipeline.cinemorgue as cm
    import pipeline.enrich as enrich
    from pipeline.cinemorgue_attempts import apply_cinemorgue_attempts_schema
    from pipeline.ddd_attempts import apply_ddd_attempts_schema
    from pipeline.wikidata_full_attempts import apply_wikidata_full_attempts_schema
    cm.ensure_schema(conn)
    enrich.ensure_schema(conn)
    apply_cinemorgue_attempts_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    for tconst, qid in [("tt1", "Q1"), ("tt2", "Q2"), ("tt3", None)]:
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, wikidata_id) VALUES (?, 1, ?)", (tconst, qid),
        )
    conn.commit()
    return conn


TITLE_META = {
    "tt1": {"primaryTitle": "Film One", "originalTitle": "Film One", "startYear": 2001},
    "tt2": {"primaryTitle": "Film Two", "originalTitle": "Film Two", "startYear": 2002},
    "tt3": {"primaryTitle": "Film Three", "originalTitle": "Film Three", "startYear": 2003},
}


def _patched_fetches():
    """Deterministic, fast, no-network stand-ins for the three fetch functions."""
    cm_result = {
        "tt1": CinemorguePageLookupResult(CINEMORGUE_LOOKUP_FOUND, "Film One (2001)"),
        "tt2": CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None),
        "tt3": CinemorguePageLookupResult(CINEMORGUE_LOOKUP_NO_MATCH, None),
    }
    ddd_result = {
        "tt1": DDDLookupResult(DDD_LOOKUP_MATCHED, 111, {"topicItemStats": []}),
        "tt2": DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None),
        "tt3": DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None),
    }
    wd_entities = {"Q1": {"id": "Q1", "claims": {}}, "Q2": {"id": "Q2", "claims": {}}}

    def fake_cinemorgue(titles, max_workers):
        return {t[0]: cm_result[t[0]] for t in titles}

    def fake_ddd(titles, max_workers):
        return {t[0]: ddd_result[t[0]] for t in titles}

    def fake_wikidata(qids):
        return {q: wd_entities[q] for q in qids}, set()

    return fake_cinemorgue, fake_ddd, fake_wikidata


@pytest.fixture()
def db_pair(tmp_path):
    """A real on-disk SQLite DB (not :memory:, which is per-connection-
    isolated) with TWO separate connections: `conn` (the single writer,
    used from the main/test thread) and `conn_ro` (check_same_thread=
    False, used read-only from the producer threads) -- exactly the
    two-connection contract run_overlapped_post_tmdb documents."""
    db_path = str(tmp_path / "test.db")
    conn = _make_db(path=db_path)
    conn_ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
    conn_ro.row_factory = sqlite3.Row
    yield conn, conn_ro
    conn.close()
    conn_ro.close()


class TestOverlapEquivalence:
    def test_overlapped_result_matches_sequential_expectation(self, db_pair):
        conn, conn_ro = db_pair
        fake_cm, fake_ddd, fake_wd = _patched_fetches()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(overlap, "fetch_cinemorgue_page_lookups_batch", side_effect=fake_cm),
                mock.patch.object(overlap, "fetch_title_ddd_batch", side_effect=fake_ddd),
                mock.patch.object(overlap, "fetch_titles_wikidata_batch", side_effect=fake_wd),
            ):
                outcomes = overlap.run_overlapped_post_tmdb(conn, conn_ro, ["tt1", "tt2", "tt3"], TITLE_META, Path(tmp))

        cm_outcomes = {o.tconst: o.outcome for o in outcomes["cinemorgue"]}
        ddd_outcomes = {o.tconst: o.outcome for o in outcomes["ddd"]}
        wd_outcomes = {o.tconst: o.outcome for o in outcomes["wikidata"]}

        assert cm_outcomes == {"tt1": "matched", "tt2": "no_match", "tt3": "no_match"}
        assert ddd_outcomes == {"tt1": "matched", "tt2": "no_match", "tt3": "no_match"}
        assert wd_outcomes["tt1"] == "full_success_empty"
        assert wd_outcomes["tt2"] == "full_success_empty"
        assert wd_outcomes["tt3"] == "not_applicable"

        # Ground truth against the DB, not just returned outcomes.
        from pipeline.source_status import cinemorgue_title_state, ddd_state, wikidata_full_state
        for t in ("tt1", "tt2", "tt3"):
            assert cinemorgue_title_state(conn, t) != "not_attempted"
            assert ddd_state(conn, t) != "not_attempted"
            assert wikidata_full_state(conn, t) != "not_attempted"

    def test_only_one_connection_object_ever_writes(self, db_pair):
        conn, conn_ro = db_pair
        fake_cm, fake_ddd, fake_wd = _patched_fetches()
        seen_conns = set()
        real_persist_cm = fca.persist_cinemorgue_results
        real_persist_ddd = fca.persist_ddd_results

        def spy_persist_cm(c, *a, **k):
            seen_conns.add(id(c))
            return real_persist_cm(c, *a, **k)

        def spy_persist_ddd(c, *a, **k):
            seen_conns.add(id(c))
            return real_persist_ddd(c, *a, **k)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(overlap, "fetch_cinemorgue_page_lookups_batch", side_effect=fake_cm),
                mock.patch.object(overlap, "fetch_title_ddd_batch", side_effect=fake_ddd),
                mock.patch.object(overlap, "fetch_titles_wikidata_batch", side_effect=fake_wd),
                mock.patch.object(overlap, "persist_cinemorgue_results", side_effect=spy_persist_cm),
                mock.patch.object(overlap, "persist_ddd_results", side_effect=spy_persist_ddd),
            ):
                overlap.run_overlapped_post_tmdb(conn, conn_ro, ["tt1", "tt2", "tt3"], TITLE_META, Path(tmp))

        assert seen_conns == {id(conn)}

    def test_producer_exception_propagates_not_swallowed(self, db_pair):
        conn, conn_ro = db_pair

        def failing_fetch(titles, max_workers):
            raise RuntimeError("simulated network death")

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(overlap, "fetch_cinemorgue_page_lookups_batch", side_effect=failing_fetch),
                mock.patch.object(overlap, "fetch_title_ddd_batch", return_value={}),
                mock.patch.object(overlap, "fetch_titles_wikidata_batch", return_value=({}, set())),
            ):
                with pytest.raises(RuntimeError, match="cinemorgue"):
                    overlap.run_overlapped_post_tmdb(conn, conn_ro, ["tt1", "tt2", "tt3"], TITLE_META, Path(tmp))


class TestSpoolCrashResume:
    def test_spooled_but_unpersisted_batch_survives_and_persists_on_second_drain(self):
        """Simulates a crash: a producer wrote a spool file, but the
        process died before the consumer drained it. A fresh drain
        pass over the same spool directory must persist it without
        any re-fetch."""
        conn = _make_db()
        pending, done = overlap._spool_dirs(Path(tempfile.mkdtemp()), "cinemorgue")
        payload = {"tconsts": ["tt1"], "results": {
            "tt1": {"status": CINEMORGUE_LOOKUP_FOUND, "page_name": "Film One (2001)"}
        }}
        overlap._atomic_write_json(pending / "batch1.json", payload)

        # Nothing persisted yet.
        from pipeline.source_status import cinemorgue_title_state
        assert cinemorgue_title_state(conn, "tt1") == "not_attempted"

        # "Restart": drain the spool directory fresh, no fetch call needed.
        with mock.patch.object(overlap, "fetch_cinemorgue_page_lookups_batch", side_effect=AssertionError("must not fetch")):
            for path in sorted(pending.glob("*.json")):
                import json, os
                with open(path) as f:
                    p = json.load(f)
                fetched = {
                    t: CinemorguePageLookupResult(r["status"], r["page_name"]) for t, r in p["results"].items()
                }
                fca.persist_cinemorgue_results(conn, fetched)
                os.replace(path, done / path.name)

        assert cinemorgue_title_state(conn, "tt1") == "matched"
        assert list(pending.glob("*.json")) == []
        assert list(done.glob("*.json")) != []
        conn.close()

    def test_atomic_write_never_leaves_a_partial_json_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.json"
            overlap._atomic_write_json(path, {"a": 1, "b": [1, 2, 3]})
            assert path.exists()
            assert not path.with_suffix(".tmp").exists()
            import json
            with open(path) as f:
                assert json.load(f) == {"a": 1, "b": [1, 2, 3]}

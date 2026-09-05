"""Tests for pipeline/enrich.py::ddd_lookup_by_imdb / enrich_title_ddd —
the standalone, bulk-safe DDD path (Batch 2). ddd_find_by_imdb and
enrich_title()'s inline DDD block are deliberately left completely
unchanged (still used by the manual "🔄 Fetch metadata" UX) and are not
retested here."""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.enrich as enrich
from pipeline.ddd_attempts import DDD_MATCHED, DDD_NO_MATCH, apply_ddd_attempts_schema, attempt_state
from pipeline.enrich import (
    DDD_LOOKUP_MATCHED,
    DDD_LOOKUP_NO_MATCH,
    DDD_LOOKUP_SOURCE_FAILURE,
    DDD_SIGNAL_SQL_PREDICATE,
    DDDLookupResult,
    ddd_lookup_by_imdb,
    ddd_topic_has_signal,
    enrich_title_ddd,
    fetch_title_ddd,
    fetch_title_ddd_batch,
    persist_title_ddd_result,
)


def _ddd_media(topics: list[dict]) -> dict:
    return {"topicItemStats": topics}


def _topic(topic_id, yes=1, no=0, category="Violence", name="Someone dies", slug="someone-dies", comment=""):
    return {
        "TopicId": topic_id, "yesSum": yes, "noSum": no,
        "TopicCategory": {"name": category}, "doesName": name, "slug": slug, "comment": comment,
    }


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, startYear INTEGER, genres TEXT);")
    conn.execute("INSERT INTO titles (tconst, primaryTitle, startYear) VALUES ('tt0000001', 'Alpha Movie', 2000)")
    conn.commit()
    enrich.ensure_schema(conn)
    yield conn
    conn.close()


class TestDDDLookupByImdbStructuredResult:
    def test_search_failure_is_source_failure(self):
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_SOURCE_FAILURE

    def test_genuine_no_match_after_full_search(self):
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_NO_MATCH

    def test_exact_imdb_match(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_MATCHED
        assert result.media_id == 42
        assert result.data["topicItemStats"] == [_topic(1)]

    def test_media_fetch_failure_after_match_is_source_failure_not_no_match(self):
        """The exact ambiguity this fixes: the old code's bare None
        return could not tell a genuine media-fetch failure apart from
        no match at all."""
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=None),
        ):
            result = ddd_lookup_by_imdb("tt0000001", "Alpha Movie", 2000)
        assert result.status == DDD_LOOKUP_SOURCE_FAILURE
        assert result.status != DDD_LOOKUP_NO_MATCH


class TestEnrichTitleDDDDataPreservation:
    """The real defect: enrich_title() unconditionally deletes
    title_triggers before knowing DDD's outcome. This must never happen
    here — a delete only ever follows a confirmed non-failure result."""

    def test_source_failure_preserves_existing_triggers_exactly(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 1, 'Violence', 'Someone dies', 'yes')"
        )
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_SOURCE_FAILURE
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["topic_id"] == 1

    def test_confirmed_match_replaces_triggers(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 999, 'Stale', 'stale topic', 'yes')"
        )
        db.commit()
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1, yes=5, no=1)])),
        ):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED
        assert result.topic_count == 1
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["topic_id"] == 1
        assert rows[0]["result"] == "yes"

    def test_confirmed_no_match_legitimately_clears_stale_triggers(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 999, 'Stale', 'stale topic', 'yes')"
        )
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_NO_MATCH
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0

    def test_no_no_yes_result_classification(self, db):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([
                _topic(1, yes=5, no=1), _topic(2, yes=1, no=5), _topic(3, yes=2, no=2),
            ])),
        ):
            enrich_title_ddd(db, "tt0000001")
        rows = {r["topic_id"]: r["result"] for r in db.execute("SELECT topic_id, result FROM title_triggers WHERE tconst='tt0000001'")}
        assert rows[1] == "yes"
        assert rows[2] == "no"
        assert rows[3] == "unknown"


class TestDDDDurableCache:
    def test_matched_cached_zero_http_on_resume(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            enrich_title_ddd(db, "tt0000001")
        assert attempt_state(db, "tt0000001") == DDD_MATCHED
        with mock.patch.object(enrich, "ddd_search", side_effect=AssertionError("must not be called")):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED

    def test_no_match_cached_zero_http_on_resume(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            enrich_title_ddd(db, "tt0000001")
        assert attempt_state(db, "tt0000001") == DDD_NO_MATCH
        with mock.patch.object(enrich, "ddd_search", side_effect=AssertionError("must not be called")):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_NO_MATCH

    def test_source_failure_not_cached_stays_retryable(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value=None):
            enrich_title_ddd(db, "tt0000001")
        from pipeline.ddd_attempts import DDD_NOT_ATTEMPTED
        assert attempt_state(db, "tt0000001") == DDD_NOT_ATTEMPTED
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}) as m:
            result = enrich_title_ddd(db, "tt0000001")
        m.assert_called_once()
        assert result.outcome == DDD_LOOKUP_NO_MATCH

    def test_force_bypasses_cache(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            enrich_title_ddd(db, "tt0000001")
        with mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}) as m, \
             mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])):
            result = enrich_title_ddd(db, "tt0000001", force=True)
        m.assert_called_once()
        assert result.outcome == DDD_LOOKUP_MATCHED

    def test_works_correctly_without_cache_table_installed(self, db):
        with mock.patch.object(enrich, "ddd_search", return_value={"items": []}):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_NO_MATCH


class TestDDDIndependentOfOtherSources:
    def test_runs_without_tmdb_or_wikidata_data(self, db):
        """No title_enrichment row exists at all — DDD must not require it."""
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED

    def test_title_enrichment_untouched(self, db):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            enrich_title_ddd(db, "tt0000001")
        assert db.execute("SELECT COUNT(*) FROM title_enrichment").fetchone()[0] == 0


# ── Batch 4.1A: DDD sparse-storage contract + fetch/persist split ──────


class TestSparseWriterSignalPredicate:
    """Zero-signal predicate proven against real production data
    (scratchpad/full_catalog_enrichment/batch_4_1a/distribution_analysis.py):
    a row is safe to prune ONLY if yes_votes=0 AND no_votes=0 AND no
    comment. 230,219 of 562,573 production rows are yes=0/no>0
    (explicit negative evidence) and MUST NOT be pruned by a naive
    yes_votes==0 rule."""

    def test_zero_signal_topic_not_stored(self, db):
        topics = [_topic(1, yes=0, no=0, comment="")]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 0
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0

    def test_explicit_yes_signal_is_stored(self, db):
        topics = [_topic(1, yes=3, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 1
        row = db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["result"] == "yes"
        assert row["yes_votes"] == 3

    def test_explicit_no_signal_is_stored(self, db):
        """MANDATORY: a negative/no vote is real evidence and must not
        disappear merely because it is not a positive warning."""
        topics = [_topic(1, yes=0, no=4)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 1
        row = db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["result"] == "no"
        assert row["no_votes"] == 4

    def test_comment_only_zero_vote_topic_is_stored(self, db):
        """Votes==0 but a real comment attached is still information."""
        topics = [_topic(1, yes=0, no=0, comment="a genuine editorial note")]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 1

    def test_mixed_signal_only_signal_bearing_rows_persist(self, db):
        """Also proves ties (yes==no>0) are kept, not pruned as
        zero-signal — result='unknown' alone is NOT a safe proxy for
        zero-signal (production has 4,532 tie rows sharing the
        'unknown' label with true zero rows)."""
        topics = [
            _topic(1, yes=0, no=0),  # zero-signal -- pruned
            _topic(2, yes=0, no=2),  # explicit no -- kept
            _topic(3, yes=2, no=2),  # tie -- kept
            _topic(4, yes=1, no=0),  # yes -- kept
        ]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 3
        ids = {r[0] for r in db.execute("SELECT topic_id FROM title_triggers WHERE tconst='tt0000001'")}
        assert ids == {2, 3, 4}


class TestSparseWriterAttemptStateDistinguishability:
    def test_matched_zero_stored_rows_distinguishable_from_no_match(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        topics = [_topic(1, yes=0, no=0), _topic(2, yes=0, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 0
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 0
        # Row count alone cannot distinguish MATCHED-zero-signal from
        # NO_MATCH -- attempt_state (or DDDEnrichResult.outcome) must.
        assert attempt_state(db, "tt0000001") == DDD_MATCHED

    def test_no_match_zero_rows_distinct_attempt_state(self, db):
        apply_ddd_attempts_schema(db)
        db.commit()
        result = DDDLookupResult(DDD_LOOKUP_NO_MATCH, None, None)
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 0
        assert attempt_state(db, "tt0000001") == DDD_NO_MATCH


class TestPersistRejectsSourceFailure:
    """SOURCE_FAILURE's 'preserve existing rows, stay retryable'
    contract is enforced by never persisting it at all."""

    def test_source_failure_raises_and_never_touches_db(self, db):
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, result) "
            "VALUES ('tt0000001', 1, 'Violence', 'x', 'yes')"
        )
        db.commit()
        result = DDDLookupResult(DDD_LOOKUP_SOURCE_FAILURE, None, None)
        with pytest.raises(ValueError):
            persist_title_ddd_result(db, "tt0000001", result)
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 1


class TestFetchPersistBoundaries:
    """§11/§14: fetch is network-only with zero DB writes; persist is
    DB-only with zero HTTP. Proven directly, not just by inspection."""

    def test_fetch_title_ddd_never_writes_to_db(self, db):
        """Authorizer proof: fetch_title_ddd takes no connection at all,
        so it cannot issue a SQLite write under any code path. We still
        set an authorizer on `db` for the duration of the call as a
        belt-and-suspenders check that nothing in this module reaches
        for a module-level/global connection either."""
        def deny_writes(action, *args):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(deny_writes)
        try:
            with (
                mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
                mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
            ):
                result = fetch_title_ddd("tt0000001", "Alpha Movie", 2000)
        finally:
            db.set_authorizer(None)
        assert result.status == DDD_LOOKUP_MATCHED

    def test_persist_title_ddd_result_never_calls_http(self, db):
        """Patch the DDD HTTP functions to fail if invoked at all; call
        persistence with a prepared typed result; require success with
        zero HTTP calls."""
        topics = [_topic(1, yes=2, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        with (
            mock.patch.object(enrich, "ddd_search", side_effect=AssertionError("persist must not call ddd_search")),
            mock.patch.object(enrich, "ddd_media", side_effect=AssertionError("persist must not call ddd_media")),
            mock.patch.object(enrich, "_ddd_get", side_effect=AssertionError("persist must not call _ddd_get")),
        ):
            stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 1


class TestPersistAtomicity:
    def test_write_failure_rolls_back_and_reraises_preserving_prior_state(self, db):
        apply_ddd_attempts_schema(db)
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, "
            "yes_votes, no_votes, result) VALUES ('tt0000001', 999, 'Stale', 'stale', 5, 0, 'yes')"
        )
        db.commit()
        from pipeline.ddd_attempts import record_attempt
        record_attempt(db, "tt0000001", DDD_MATCHED)
        db.commit()

        topics = [_topic(1, yes=3, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))

        # A real SQLite constraint failure, not a mock: a trigger that
        # aborts the specific INSERT this persist call will attempt.
        db.execute("""
            CREATE TRIGGER trg_fail_topic_1 BEFORE INSERT ON title_triggers
            WHEN NEW.topic_id = 1
            BEGIN
                SELECT RAISE(ABORT, 'simulated write failure');
            END
        """)
        db.commit()

        with pytest.raises(sqlite3.IntegrityError):
            persist_title_ddd_result(db, "tt0000001", result)

        # Prior state fully preserved -- neither the stale row nor the
        # attempt state was partially advanced.
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["topic_id"] == 999
        assert attempt_state(db, "tt0000001") == DDD_MATCHED


class TestFetchTitleDDDBatch:
    """Concurrency FOUNDATION only -- not itself an authorization to run
    concurrently in production."""

    def test_rejects_max_workers_outside_1_to_2(self):
        with pytest.raises(ValueError):
            fetch_title_ddd_batch([], max_workers=3)
        with pytest.raises(ValueError):
            fetch_title_ddd_batch([], max_workers=0)

    def test_results_keyed_by_tconst_default_serial(self):
        def fake_search(name):
            return {"items": [{"id": 1, "imdbId": {"Alpha": "tt0000001", "Beta": "tt0000002"}[name]}]}

        with (
            mock.patch.object(enrich, "ddd_search", side_effect=fake_search),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media([_topic(1)])),
        ):
            results = fetch_title_ddd_batch(
                [("tt0000001", "Alpha", 2000), ("tt0000002", "Beta", 2001)],
            )
        assert set(results) == {"tt0000001", "tt0000002"}
        assert all(r.status == DDD_LOOKUP_MATCHED for r in results.values())

    def test_bounded_at_two_workers(self):
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": []}),
        ):
            results = fetch_title_ddd_batch(
                [("tt0000001", "Alpha", 2000), ("tt0000002", "Beta", 2001)],
                max_workers=2,
            )
        assert set(results) == {"tt0000001", "tt0000002"}
        assert all(r.status == DDD_LOOKUP_NO_MATCH for r in results.values())


class TestEnrichTitleDDDContractCompatibility:
    """Existing enrich_title_ddd public contract (successful match,
    no-match, source-failure, cache-skip, force) must remain unchanged
    end-to-end after the fetch/persist decomposition -- except that
    successful writes now use sparse rows, so topic_count for a fresh
    match reflects rows actually stored, not the raw API item count."""

    def test_fresh_match_topic_count_reflects_stored_rows_not_raw_api_count(self, db):
        topics = [
            _topic(1, yes=0, no=0),  # pruned
            _topic(2, yes=1, no=0),  # kept
        ]
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media(topics)),
        ):
            result = enrich_title_ddd(db, "tt0000001")
        assert result.outcome == DDD_LOOKUP_MATCHED
        assert result.topic_count == 1
        n = db.execute("SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'").fetchone()[0]
        assert n == 1

    def test_cache_hit_topic_count_matches_fresh_match_semantics(self, db):
        """Cache-hit branch already counted stored rows -- this proves
        it stays consistent with the fresh-match branch above rather
        than diverging (fresh=raw API count, cached=stored count would
        have been a real, silent inconsistency)."""
        apply_ddd_attempts_schema(db)
        db.commit()
        topics = [_topic(1, yes=0, no=0), _topic(2, yes=1, no=0)]
        with (
            mock.patch.object(enrich, "ddd_search", return_value={"items": [{"id": 42, "imdbId": "tt0000001"}]}),
            mock.patch.object(enrich, "ddd_media", return_value=_ddd_media(topics)),
        ):
            fresh_result = enrich_title_ddd(db, "tt0000001")
        with mock.patch.object(enrich, "ddd_search", side_effect=AssertionError("must be cached")):
            cached_result = enrich_title_ddd(db, "tt0000001")
        assert fresh_result.topic_count == cached_result.topic_count == 1


class TestLegacyDenseSparseCompatibility:
    """§10/§14: legacy dense rows (written before this batch, including
    explicit zero rows) may coexist with new sparse rows for other
    titles; the read layer must tolerate both without behavioral
    change. Proven via the real production mood row-universe function
    (pipeline.source_snapshot._mood_row_universe_tconsts), which is the
    one title_triggers reader whose Python-side filtering logic is non-
    trivial (build_features.py and the /api/browse/trigger endpoint
    both filter to result='yes' the same simple way)."""

    def test_dense_and_sparse_titles_with_equal_signal_agree_in_mood_universe(self, db):
        from pipeline.source_snapshot import _mood_row_universe_tconsts

        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, startYear) VALUES ('tt0000002', 'Beta Movie', 2001)"
        )
        db.commit()

        # Legacy dense write for tt0000001: simulates the pre-Batch-4.1A
        # writer, which stored every topic including explicit zero rows.
        legacy_topics = [
            _topic(1, yes=0, no=0, category="Death", name="ghost dies", slug="ghost-dies"),
            _topic(2, yes=3, no=0, category="Death", name="ghost dies", slug="ghost-dies-2"),
        ]
        for item in legacy_topics:
            yes, no = item["yesSum"], item["noSum"]
            outcome = "yes" if yes > no else ("no" if no > yes else "unknown")
            db.execute(
                """INSERT INTO title_triggers
                   (tconst, topic_id, category, topic_name, slug, yes_votes, no_votes, result, top_comment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("tt0000001", item["TopicId"], item["TopicCategory"]["name"], item["doesName"],
                 item["slug"], yes, no, outcome, None),
            )
        db.commit()

        # Sparse write for tt0000002: the exact same signal content,
        # via the new persist_title_ddd_result writer.
        sparse_topics = [
            _topic(1, yes=0, no=0, category="Death", name="ghost dies", slug="ghost-dies"),
            _topic(2, yes=3, no=0, category="Death", name="ghost dies", slug="ghost-dies-2"),
        ]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 99, _ddd_media(sparse_topics))
        persist_title_ddd_result(db, "tt0000002", result)

        # Dense title kept its zero-signal row; sparse title pruned it.
        assert db.execute(
            "SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'"
        ).fetchone()[0] == 2
        assert db.execute(
            "SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000002'"
        ).fetchone()[0] == 1

        # But the real production mood-universe reader -- which only
        # ever looks at result='yes' rows -- treats both identically:
        # same signal in, same membership out, regardless of how many
        # zero-signal rows happen to sit alongside it.
        universe = _mood_row_universe_tconsts(db)
        assert ("tt0000001" in universe) == ("tt0000002" in universe)


# ── Batch 4.1A.1: user-visible dense/sparse compatibility close-out ────


class TestSharedSignalPredicateNoSemanticDrift:
    """The Python-side (`ddd_topic_has_signal`, used by the writer) and
    SQL-side (`DDD_SIGNAL_SQL_PREDICATE`, used by the title-detail
    reader) forms of the exact same rule must agree for every
    (yes, no, comment) combination — proven directly against SQLite,
    not just by inspection."""

    def test_predicate_forms_agree_across_combinations(self, db):
        combos = [
            (0, 0, None), (0, 0, ""), (0, 0, "a note"),
            (1, 0, None), (0, 1, None), (2, 2, None),
            (3, 0, ""), (0, 3, "note"), (5, 5, "tie note"),
        ]
        for topic_id, (yes, no, comment) in enumerate(combos, start=1):
            db.execute(
                """INSERT INTO title_triggers
                   (tconst, topic_id, category, topic_name, yes_votes, no_votes, top_comment)
                   VALUES ('tt0000001', ?, 'Cat', 'Topic', ?, ?, ?)""",
                (topic_id, yes, no, comment),
            )
        db.commit()
        for topic_id, (yes, no, comment) in enumerate(combos, start=1):
            python_result = ddd_topic_has_signal(yes, no, comment)
            sql_result = bool(
                db.execute(
                    f"SELECT {DDD_SIGNAL_SQL_PREDICATE} FROM title_triggers "
                    f"WHERE tconst='tt0000001' AND topic_id=?",
                    (topic_id,),
                ).fetchone()[0]
            )
            assert python_result == sql_result, (yes, no, comment)

    def test_zero_signal_case_is_false_in_both_forms(self, db):
        assert ddd_topic_has_signal(0, 0, None) is False
        assert ddd_topic_has_signal(0, 0, "") is False


class TestTitleDetailReaderDenseSparseEquivalence:
    """§6 of Batch 4.1A.1 — the missing proof: the REAL
    server.py::_get_title_triggers, not just the mood-universe
    function, must return identical payloads for a legacy dense title
    and a sparse title carrying the same logical DDD signal."""

    @staticmethod
    def _get_title_triggers():
        from server import _get_title_triggers
        return _get_title_triggers

    def test_legacy_dense_and_sparse_payloads_are_exactly_equal(self, db):
        get_title_triggers = self._get_title_triggers()

        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, startYear) VALUES ('tt0000002', 'Beta Movie', 2001)"
        )
        db.commit()

        # Same underlying DDD evidence for both titles: (A) zero-signal
        # default, (B) yes evidence, (C) explicit no evidence, (D) tie,
        # (E) comment-bearing zero-vote row.
        shared_topics = [
            _topic(1, yes=0, no=0, category="Misc", name="Not assessed", slug="not-assessed", comment=""),
            _topic(2, yes=5, no=1, category="Violence", name="Someone dies", slug="someone-dies"),
            _topic(3, yes=0, no=4, category="Abuse", name="Animal harmed", slug="animal-harmed"),
            _topic(4, yes=2, no=2, category="Misc", name="Ambiguous topic", slug="ambiguous-topic"),
            _topic(5, yes=0, no=0, category="Misc", name="Editorial note", slug="editorial-note", comment="worth noting"),
        ]

        # Legacy dense write for tt0000001: every topic stored,
        # including the zero-signal default (A) -- simulates
        # pre-Batch-4.1A production data.
        for item in shared_topics:
            yes, no = item["yesSum"], item["noSum"]
            outcome = "yes" if yes > no else ("no" if no > yes else "unknown")
            db.execute(
                """INSERT INTO title_triggers
                   (tconst, topic_id, category, topic_name, slug, yes_votes, no_votes, result, top_comment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("tt0000001", item["TopicId"], item["TopicCategory"]["name"], item["doesName"],
                 item["slug"], yes, no, outcome, item.get("comment") or None),
            )
        db.commit()

        # Sparse write for tt0000002: identical evidence via the real
        # sparse writer.
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 99, _ddd_media(shared_topics))
        persist_title_ddd_result(db, "tt0000002", result)

        # Storage representation genuinely differs...
        dense_row_count = db.execute(
            "SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000001'"
        ).fetchone()[0]
        sparse_row_count = db.execute(
            "SELECT COUNT(*) FROM title_triggers WHERE tconst='tt0000002'"
        ).fetchone()[0]
        assert dense_row_count == 5   # dense stores every topic, including zero-signal (A)
        assert sparse_row_count == 4  # sparse prunes only (A); (E) is kept for its comment

        # ...but the REAL title-detail reader normalizes both to the
        # same signal-bearing payload.
        dense_payload = get_title_triggers(db, "tt0000001")
        sparse_payload = get_title_triggers(db, "tt0000002")

        def _normalized(payload):
            return sorted(
                ({k: v for k, v in row.items() if k != "slug"} for row in payload),
                key=lambda r: r["topicName"],
            )

        assert _normalized(dense_payload) == _normalized(sparse_payload)
        assert len(dense_payload) == 4
        # The zero-signal default (topic 1, "Not assessed") is absent
        # from BOTH payloads despite being physically stored for the
        # dense title.
        assert "Not assessed" not in {r["topicName"] for r in dense_payload}
        assert "Not assessed" not in {r["topicName"] for r in sparse_payload}

    def test_matched_zero_signal_title_returns_empty_list_not_error(self, db):
        get_title_triggers = self._get_title_triggers()
        apply_ddd_attempts_schema(db)
        db.commit()
        topics = [_topic(1, yes=0, no=0), _topic(2, yes=0, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        persist_title_ddd_result(db, "tt0000001", result)
        assert get_title_triggers(db, "tt0000001") == []
        # Internally still distinguishable from NO_MATCH via attempt state.
        assert attempt_state(db, "tt0000001") == DDD_MATCHED


class TestBrowseTriggerQuerySparseCompatible:
    """§7 — the /api/browse/trigger/{slug} query is deliberately left
    unchanged (already filters result='yes', already sparse-compatible
    by construction). This proves that against a REAL sparse-written
    table, not just by re-reading the source."""

    _BROWSE_TRIGGER_SQL = (
        "SELECT tconst, topic_name, category FROM title_triggers "
        "WHERE slug = ? AND result = 'yes'"
    )

    def test_yes_rows_remain_browsable_no_rows_do_not_appear(self, db):
        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, startYear) VALUES ('tt0000002', 'Beta Movie', 2001)"
        )
        db.commit()
        topics = [
            _topic(1, yes=3, no=0, category="Violence", name="Someone dies", slug="someone-dies"),
            _topic(2, yes=0, no=5, category="Violence", name="Someone dies", slug="someone-dies"),
        ]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        persist_title_ddd_result(db, "tt0000001", result)

        rows = db.execute(self._BROWSE_TRIGGER_SQL, ("someone-dies",)).fetchall()
        assert len(rows) == 1
        assert rows[0]["tconst"] == "tt0000001"

    def test_sparse_storage_does_not_change_browse_behavior(self, db):
        """A zero-signal topic sharing the same slug is pruned entirely
        under sparse storage, so it was never eligible to appear in the
        YES browse endpoint either way -- behavior is unchanged."""
        topics = [_topic(1, yes=0, no=0, category="Misc", name="Not assessed", slug="not-assessed")]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        persist_title_ddd_result(db, "tt0000001", result)
        rows = db.execute(self._BROWSE_TRIGGER_SQL, ("not-assessed",)).fetchall()
        assert rows == []


def _null_category_topic(topic_id, *, yes=1, no=0, comment=""):
    """A topic item shaped exactly like the live payloads found during
    Batch 11's DDD crash: TopicCategory is explicitly present but null,
    not merely absent (14/33 sampled interrupted titles had this shape
    -- a real, current DDD API response pattern, not a rare fluke)."""
    return {
        "TopicId": topic_id, "yesSum": yes, "noSum": no,
        "TopicCategory": None, "doesName": "Someone dies", "slug": "someone-dies", "comment": comment,
    }


class TestNullTopicCategory:
    """Regression coverage for the Batch 11 production crash:
    persist_title_ddd_result raised AttributeError on
    item.get('TopicCategory', {}).get('name', '') whenever TopicCategory
    was explicitly None rather than absent -- .get(key, default) only
    falls back to default when the KEY is missing, not when its value
    is None."""

    def test_normal_object_stores_category_name(self, db):
        # Test A
        topics = [_topic(1, yes=3, no=0, category="Animals")]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        persist_title_ddd_result(db, "tt0000001", result)
        row = db.execute("SELECT category FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["category"] == "Animals"

    def test_topiccategory_key_absent_no_crash_empty_category(self, db):
        # Test B
        item = {"TopicId": 1, "yesSum": 3, "noSum": 0, "doesName": "Someone dies", "slug": "someone-dies", "comment": ""}
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media([item]))
        persist_title_ddd_result(db, "tt0000001", result)  # must not raise
        row = db.execute("SELECT category FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["category"] == ""

    def test_topiccategory_explicit_null_no_crash_empty_category(self, db):
        # Test C -- the exact live crash shape
        topics = [_null_category_topic(1, yes=3, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        persist_title_ddd_result(db, "tt0000001", result)  # must not raise
        row = db.execute("SELECT category FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["category"] == ""

    def test_signal_bearing_null_category_topic_is_persisted(self, db):
        # Test D -- the topic itself must not be discarded merely
        # because its category metadata is absent
        apply_ddd_attempts_schema(db)
        topics = [_null_category_topic(1, yes=5, no=1)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 1
        row = db.execute("SELECT category, result FROM title_triggers WHERE tconst='tt0000001'").fetchone()
        assert row["category"] == ""
        assert row["result"] == "yes"
        assert attempt_state(db, "tt0000001") == DDD_MATCHED

    def test_zero_signal_null_category_topic_still_pruned(self, db):
        # Test E -- the fix must not bypass the existing sparse-storage predicate
        topics = [_null_category_topic(1, yes=0, no=0, comment="")]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 0
        rows = db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'").fetchall()
        assert rows == []

    def test_mixed_batch_null_and_normal_categories(self, db):
        topics = [
            _topic(1, yes=3, no=0, category="Violence"),
            _null_category_topic(2, yes=2, no=0),
        ]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))
        stored = persist_title_ddd_result(db, "tt0000001", result)
        assert stored == 2
        rows = {r["topic_id"]: r["category"] for r in db.execute("SELECT topic_id, category FROM title_triggers WHERE tconst='tt0000001'")}
        assert rows == {1: "Violence", 2: ""}

    def test_atomicity_preserved_on_unrelated_later_error(self, db):
        # Test F -- rollback semantics must remain intact when a null-
        # category topic is processed successfully but a LATER,
        # genuinely unrelated topic in the same batch fails. Uses a
        # real SQLite trigger (same technique as TestPersistAtomicity
        # above), not a mock, so the failure is indistinguishable from
        # a real constraint/IO error to persist_title_ddd_result.
        apply_ddd_attempts_schema(db)
        db.execute(
            "INSERT INTO title_triggers (tconst, topic_id, category, topic_name, "
            "yes_votes, no_votes, result) VALUES ('tt0000001', 999, 'Stale', 'stale', 5, 0, 'yes')"
        )
        db.commit()
        from pipeline.ddd_attempts import record_attempt
        record_attempt(db, "tt0000001", DDD_MATCHED)
        db.commit()

        topics = [_null_category_topic(1, yes=3, no=0), _topic(2, yes=2, no=0)]
        result = DDDLookupResult(DDD_LOOKUP_MATCHED, 42, _ddd_media(topics))

        db.execute("""
            CREATE TRIGGER trg_fail_topic_2 BEFORE INSERT ON title_triggers
            WHEN NEW.topic_id = 2
            BEGIN
                SELECT RAISE(ABORT, 'simulated unrelated write failure');
            END
        """)
        db.commit()

        with pytest.raises(sqlite3.IntegrityError):
            persist_title_ddd_result(db, "tt0000001", result)

        # Prior state fully preserved -- the null-category topic's own
        # successful insert (topic_id=1) never leaks out despite
        # happening before the later, unrelated failure.
        rows = list(db.execute("SELECT * FROM title_triggers WHERE tconst='tt0000001'"))
        assert len(rows) == 1
        assert rows[0]["topic_id"] == 999
        assert attempt_state(db, "tt0000001") == DDD_MATCHED

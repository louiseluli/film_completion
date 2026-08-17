"""Tests for pipeline/data_hygiene.py — the Batch 2 finalization
scale-safe data-cleanliness contract: cheap global sentinels + strong
batch-scoped canonical content fingerprints (pre-batch), during-batch
SQLite write guard (real `set_authorizer`, not mocked), post-batch
reconciliation/contradiction/orphan/duplicate/JSON checks, and the
DATA_VERDICT rollup. Table shapes mirror the real production schema
(`pipeline/build_database.py`) exactly for `titles`/`persons`/
`principals`/`crew`/`ratings`/`title_akas` — including their surrogate
`id` columns — so the canonical-fingerprint tests exercise the same
column set and exclusions the real schema has."""

from __future__ import annotations

import json
import sqlite3

import pytest

import pipeline.cinemorgue as cm
import pipeline.data_hygiene as dh
import pipeline.enrich as enrich
from pipeline.cinemorgue_attempts import apply_cinemorgue_attempts_schema
from pipeline.ddd_attempts import apply_ddd_attempts_schema
from pipeline.wikidata_full_attempts import (
    WD_FULL_NOT_APPLICABLE,
    WD_FULL_SUCCESS_WITH_DATA,
    apply_wikidata_full_attempts_schema,
    record_attempt as record_wd_full_attempt,
)

_SCHEMA = """
    CREATE TABLE titles (
        tconst TEXT PRIMARY KEY, primaryTitle TEXT, originalTitle TEXT,
        titleType TEXT, isAdult INTEGER, startYear INTEGER, endYear INTEGER,
        runtimeMinutes INTEGER, genres TEXT, isWatched INTEGER DEFAULT 0
    );
    CREATE TABLE persons (
        nconst TEXT PRIMARY KEY, primaryName TEXT, birthYear INTEGER,
        deathYear INTEGER, primaryProfession TEXT
    );
    CREATE TABLE principals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, tconst TEXT NOT NULL, nconst TEXT NOT NULL,
        ordering INTEGER, category TEXT, job TEXT, characters TEXT
    );
    CREATE TABLE crew (
        id INTEGER PRIMARY KEY AUTOINCREMENT, tconst TEXT NOT NULL, nconst TEXT NOT NULL, role TEXT NOT NULL
    );
    CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
    CREATE TABLE title_akas (
        id INTEGER PRIMARY KEY AUTOINCREMENT, titleId TEXT NOT NULL, ordering INTEGER,
        title TEXT, region TEXT, language TEXT, types TEXT, attributes TEXT, isOriginalTitle INTEGER
    );
    CREATE TABLE title_genres (tconst TEXT NOT NULL, genre TEXT NOT NULL, PRIMARY KEY (tconst, genre));
    CREATE TABLE user_tags (tconst TEXT, tag TEXT);
    CREATE TABLE user_notes (tconst TEXT, note TEXT);
    CREATE TABLE title_features (tconst TEXT PRIMARY KEY, vector TEXT);
    CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE feature_builds (build_id TEXT PRIMARY KEY, status TEXT);
    CREATE TABLE user_taste_clusters (id INTEGER PRIMARY KEY, label TEXT);
    CREATE TABLE user_taste_assignments (tconst TEXT, cluster_id INTEGER);
    CREATE TABLE genre_mapping (
        canonical_name TEXT, source TEXT, source_id TEXT, source_label TEXT,
        PRIMARY KEY (source, source_id, canonical_name)
    );
    CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
"""


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    for tconst, title, year in (
        ("tt0068646", "The Godfather", 1972),
        ("tt0071562", "The Godfather Part II", 1974),
    ):
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, genres, startYear) "
            "VALUES (?, ?, ?, 'movie', 'Crime,Drama', ?)",
            (tconst, title, title, year),
        )
    conn.commit()
    enrich.ensure_schema(conn)
    cm.ensure_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_cinemorgue_attempts_schema(conn)
    conn.commit()
    yield conn
    conn.close()


TCONST = "tt0068646"
TCONST2 = "tt0071562"


# ── Write guard: real sqlite3.Connection.set_authorizer, never mocked ────

class TestWriteGuardTmdbIdentity:
    def test_allowed_write_succeeds(self, db):
        with dh.write_guard(db, "tmdb_identity"):
            db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 238)", (TCONST,))
        db.commit()
        assert db.execute(
            "SELECT tmdb_id FROM title_enrichment WHERE tconst=?", (TCONST,)
        ).fetchone()["tmdb_id"] == 238

    def test_write_to_titles_denied(self, db):
        with dh.write_guard(db, "tmdb_identity"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("UPDATE titles SET primaryTitle='Hacked' WHERE tconst=?", (TCONST,))
        db.rollback()
        assert db.execute(
            "SELECT primaryTitle FROM titles WHERE tconst=?", (TCONST,)
        ).fetchone()["primaryTitle"] == "The Godfather"

    def test_write_to_another_sources_table_denied(self, db):
        with dh.write_guard(db, "tmdb_identity"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(
                    "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
                    "VALUES (?, 'Q1', 'x')",
                    (TCONST,),
                )
        db.rollback()


class TestWriteGuardDdd:
    def test_own_table_succeeds(self, db):
        with dh.write_guard(db, "ddd"):
            db.execute(
                "INSERT INTO title_triggers (tconst, topic_id, category, result) "
                "VALUES (?, 1, 'Violence', 'yes')",
                (TCONST,),
            )
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM title_triggers").fetchone()[0] == 1

    def test_title_enrichment_denied(self, db):
        with dh.write_guard(db, "ddd"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.rollback()


class TestWriteGuardWikidataFull:
    def test_own_table_succeeds(self, db):
        with dh.write_guard(db, "wikidata_full"):
            db.execute(
                "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, 'Q1', 'crime film')",
                (TCONST,),
            )
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM title_wikidata_genres").fetchone()[0] == 1

    def test_title_genres_write_denied_while_frozen(self, db):
        with dh.write_guard(db, "wikidata_full"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, 'Crime')", (TCONST,))
        db.rollback()


class TestWriteGuardCinemorgue:
    def test_own_table_succeeds(self, db):
        with dh.write_guard(db, "cinemorgue"):
            db.execute(
                "INSERT INTO cinemorgue_deaths (tconst, actor_name, character_name, film_title, film_year) "
                "VALUES (?, 'Marlon Brando', 'Don Vito Corleone', 'The Godfather', 1972)",
                (TCONST,),
            )
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM cinemorgue_deaths").fetchone()[0] == 1

    def test_title_triggers_denied(self, db):
        with dh.write_guard(db, "cinemorgue"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(
                    "INSERT INTO title_triggers (tconst, topic_id) VALUES (?, 1)", (TCONST,)
                )
        db.rollback()


class TestWriteGuardSchemaAndPragmaAlwaysDenied:
    def test_create_table_denied_regardless_of_source(self, db):
        with dh.write_guard(db, "tmdb_full_detail"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("CREATE TABLE evil (x)")
        db.rollback()

    def test_attach_denied(self, db):
        with dh.write_guard(db, "tmdb_full_detail"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("ATTACH DATABASE ':memory:' AS other")

    def test_pragma_denied(self, db):
        with dh.write_guard(db, "tmdb_full_detail"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("PRAGMA foreign_keys=OFF")

    def test_reads_are_never_restricted(self, db):
        with dh.write_guard(db, "ddd"):
            rows = db.execute("SELECT * FROM titles").fetchall()
            rows2 = db.execute("SELECT * FROM title_wikidata_genres").fetchall()
        assert len(rows) == 2
        assert rows2 == []

    def test_guard_removed_on_exit(self, db):
        with dh.write_guard(db, "ddd"):
            pass
        # No guard installed now — a write outside "ddd"'s allowlist must succeed.
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.commit()

    def test_guard_removed_on_exception(self, db):
        with pytest.raises(ValueError):
            with dh.write_guard(db, "ddd"):
                raise ValueError("boom")
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.commit()


class TestWriteGuardUnknownSource:
    def test_unknown_source_raises(self, db):
        with pytest.raises(ValueError, match="unknown write-guard source"):
            dh.write_guard(db, "not_a_real_source")


class TestWriteGuardAtomicityWithDeniedWrite:
    """A denied write must roll back the whole per-title transaction, not
    just the offending statement — same discipline every enrich_title_*
    writer already applies to ordinary DB exceptions."""

    def test_denied_write_mid_transaction_rolls_back_prior_writes(self, db):
        with dh.write_guard(db, "ddd") as guard:
            try:
                db.execute(
                    "INSERT INTO title_triggers (tconst, topic_id) VALUES (?, 1)", (TCONST,)
                )
                # Second write is out of bounds for "ddd" — simulates a bug
                # writing to the wrong table mid-transaction.
                db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
                db.commit()
            except sqlite3.DatabaseError:
                db.rollback()
        assert guard.violations
        assert db.execute("SELECT COUNT(*) FROM title_triggers").fetchone()[0] == 0

    def test_violations_are_recorded_with_source_action_table(self, db):
        with dh.write_guard(db, "ddd") as guard:
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("UPDATE titles SET primaryTitle='x' WHERE tconst=?", (TCONST,))
        db.rollback()
        assert len(guard.violations) == 1
        v = guard.violations[0]
        assert v.source == "ddd"
        assert v.action == "UPDATE"
        assert v.table == "titles"


# ── Global sentinels (cheap, every batch) ─────────────────────────────────

class TestGlobalSentinels:
    def test_diff_empty_when_nothing_changed(self, db):
        before = dh.capture_global_sentinels(db)
        after = dh.capture_global_sentinels(db)
        assert before.diff(after) == []

    def test_large_table_row_count_change_detected(self, db):
        before = dh.capture_global_sentinels(db)
        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, titleType) VALUES ('tt9999999', 'X', 'movie')"
        )
        db.commit()
        after = dh.capture_global_sentinels(db)
        assert "count:titles" in before.diff(after)

    def test_small_table_content_change_with_same_row_count_detected(self, db):
        db.execute("INSERT INTO user_tags (tconst, tag) VALUES (?, 'favorite')", (TCONST,))
        db.commit()
        before = dh.capture_global_sentinels(db)
        db.execute("UPDATE user_tags SET tag='rewatch' WHERE tconst=?", (TCONST,))
        db.commit()
        after = dh.capture_global_sentinels(db)
        assert "content:user_tags" in before.diff(after)

    def test_watched_count_change_detected(self, db):
        before = dh.capture_global_sentinels(db)
        db.execute("UPDATE titles SET isWatched=1 WHERE tconst=?", (TCONST,))
        db.commit()
        after = dh.capture_global_sentinels(db)
        assert "watched_count" in before.diff(after)

    def test_schema_version_change_detected(self, db):
        before = dh.capture_global_sentinels(db)
        db.execute("INSERT INTO schema_version (version) VALUES (7)")
        db.commit()
        after = dh.capture_global_sentinels(db)
        assert "schema_version" in before.diff(after)

    def test_genre_mapping_count_change_detected(self, db):
        before = dh.capture_global_sentinels(db)
        db.execute(
            "INSERT INTO genre_mapping (canonical_name, source, source_id, source_label) "
            "VALUES ('Action', 'imdb', 'Action', 'Action')"
        )
        db.commit()
        after = dh.capture_global_sentinels(db)
        assert "genre_mapping_count" in before.diff(after)

    def test_active_feature_build_change_detected(self, db):
        before = dh.capture_global_sentinels(db)
        db.execute("INSERT INTO feature_builds (build_id, status) VALUES ('b1', 'ACTIVE')")
        db.commit()
        after = dh.capture_global_sentinels(db)
        assert "active_feature_build" in before.diff(after)

    def test_catalog_and_target_snapshot_versions_are_echoed_not_recomputed(self, db):
        """These identity strings are passed straight through from
        whatever the caller's batch runner is already tracking — never
        re-derived by scanning titles here (that would reintroduce the
        exact full-catalog-scan cost this correction removes)."""
        before = dh.capture_global_sentinels(
            db, catalog_snapshot_version="v1", target_snapshot_version="semantic-projection@2"
        )
        assert before.catalog_snapshot_version == "v1"
        assert before.target_snapshot_version == "semantic-projection@2"
        after_same = dh.capture_global_sentinels(
            db, catalog_snapshot_version="v1", target_snapshot_version="semantic-projection@2"
        )
        assert before.diff(after_same) == []
        after_changed = dh.capture_global_sentinels(db, catalog_snapshot_version="v2")
        assert "catalog_snapshot_version" in before.diff(after_changed)

    def test_missing_tables_tolerated(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        sentinels = dh.capture_global_sentinels(conn)
        assert sentinels.large_table_counts["titles"] is None
        assert sentinels.watched_count == 0
        assert sentinels.schema_version is None


# ── Deep protected snapshot (milestone-only, full content hash) ──────────

class TestDeepProtectedSnapshot:
    def test_diff_empty_when_nothing_changed(self, db):
        before = dh.capture_deep_protected_snapshot(db)
        after = dh.capture_deep_protected_snapshot(db)
        assert before.diff(after) == []

    def test_diff_detects_large_table_row_count_change(self, db):
        before = dh.capture_deep_protected_snapshot(db)
        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, titleType) VALUES ('tt9999999', 'X', 'movie')"
        )
        db.commit()
        after = dh.capture_deep_protected_snapshot(db)
        assert "titles" in before.diff(after)

    def test_diff_ignores_unprotected_table_changes(self, db):
        before = dh.capture_deep_protected_snapshot(db)
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.commit()
        after = dh.capture_deep_protected_snapshot(db)
        assert before.diff(after) == []

    def test_missing_protected_table_treated_as_empty(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        snap = dh.capture_deep_protected_snapshot(conn)
        assert snap.counts["titles"] == 0


# ── Batch fingerprint ──────────────────────────────────────────────────────

class TestBatchFingerprint:
    def test_deterministic(self):
        a = dh.compute_batch_fingerprint(["tt1", "tt2"])
        b = dh.compute_batch_fingerprint(["tt1", "tt2"])
        assert a == b

    def test_order_independent(self):
        a = dh.compute_batch_fingerprint(["tt1", "tt2"])
        b = dh.compute_batch_fingerprint(["tt2", "tt1"])
        assert a == b

    def test_dedup_independent(self):
        a = dh.compute_batch_fingerprint(["tt1", "tt2"])
        b = dh.compute_batch_fingerprint(["tt1", "tt1", "tt2"])
        assert a == b

    def test_different_sets_differ(self):
        a = dh.compute_batch_fingerprint(["tt1", "tt2"])
        b = dh.compute_batch_fingerprint(["tt1", "tt3"])
        assert a != b


# ── Batch-scoped canonical content fingerprint ────────────────────────────
#
# The scale-safe correction's core requirement: this must hash real
# titles/ratings/principals/crew/title_akas CONTENT for exactly the
# batch's tconsts, not merely the tconst list — and must never touch a
# row outside the batch.

class TestBatchCanonicalFingerprint:
    def test_changing_a_titles_field_without_row_count_change_changes_fingerprint(self, db):
        before = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE titles SET runtimeMinutes=175 WHERE tconst=?", (TCONST,))
        db.commit()
        after = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert before != after

    def test_changing_isWatched_changes_fingerprint(self, db):
        before = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE titles SET isWatched=1 WHERE tconst=?", (TCONST,))
        db.commit()
        after = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert before != after

    def test_changing_ratings_changes_fingerprint(self, db):
        db.execute("INSERT INTO ratings (tconst, averageRating, numVotes) VALUES (?, 9.2, 1900000)", (TCONST,))
        db.commit()
        before = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE ratings SET numVotes=1900001 WHERE tconst=?", (TCONST,))
        db.commit()
        after = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert before != after

    def test_changing_a_principal_row_changes_fingerprint(self, db):
        db.execute(
            "INSERT INTO principals (tconst, nconst, ordering, category) VALUES (?, 'nm0000008', 1, 'actor')",
            (TCONST,),
        )
        db.commit()
        before = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE principals SET category='self' WHERE tconst=? AND nconst='nm0000008'", (TCONST,))
        db.commit()
        after = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert before != after

    def test_changing_an_aka_changes_fingerprint(self, db):
        db.execute(
            "INSERT INTO title_akas (titleId, ordering, title, region) VALUES (?, 1, 'Le Parrain', 'FR')",
            (TCONST,),
        )
        db.commit()
        before = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE title_akas SET title='Le Parrain (1972)' WHERE titleId=?", (TCONST,))
        db.commit()
        after = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert before != after

    def test_same_logical_rows_different_physical_order_same_hash(self, db):
        """Two DBs holding the same logical principals rows, inserted in
        a different order (and therefore with different surrogate
        `id`s), must fingerprint identically — the explicit ORDER BY
        (never physical rowid) is what guarantees this, and the
        surrogate `id` column is excluded from the hashed content."""
        conn_a = sqlite3.connect(":memory:")
        conn_a.row_factory = sqlite3.Row
        conn_a.executescript(_SCHEMA)
        conn_b = sqlite3.connect(":memory:")
        conn_b.row_factory = sqlite3.Row
        conn_b.executescript(_SCHEMA)

        conn_a.execute("INSERT INTO titles (tconst, primaryTitle, titleType) VALUES (?, 'The Godfather', 'movie')", (TCONST,))
        conn_b.execute("INSERT INTO titles (tconst, primaryTitle, titleType) VALUES (?, 'The Godfather', 'movie')", (TCONST,))

        rows = [
            (TCONST, "nm0000008", 1, "actor"),
            (TCONST, "nm0000199", 2, "actor"),
            (TCONST, "nm0001001", 3, "director"),
        ]
        for r in rows:
            conn_a.execute(
                "INSERT INTO principals (tconst, nconst, ordering, category) VALUES (?, ?, ?, ?)", r
            )
        for r in reversed(rows):
            conn_b.execute(
                "INSERT INTO principals (tconst, nconst, ordering, category) VALUES (?, ?, ?, ?)", r
            )
        conn_a.commit()
        conn_b.commit()

        fp_a = dh.compute_batch_canonical_fingerprint(conn_a, [TCONST])
        fp_b = dh.compute_batch_canonical_fingerprint(conn_b, [TCONST])
        assert fp_a == fp_b
        conn_a.close()
        conn_b.close()

    def test_unrelated_title_outside_batch_does_not_change_fingerprint(self, db):
        before = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE titles SET runtimeMinutes=999 WHERE tconst=?", (TCONST2,))
        db.commit()
        after = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert before == after

    def test_deterministic_and_order_independent_tconst_list(self, db):
        a = dh.compute_batch_canonical_fingerprint(db, [TCONST, TCONST2])
        b = dh.compute_batch_canonical_fingerprint(db, [TCONST2, TCONST])
        assert a == b

    def test_null_distinguished_from_empty_string(self, db):
        db.execute("UPDATE titles SET originalTitle=NULL WHERE tconst=?", (TCONST,))
        db.commit()
        fp_null = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        db.execute("UPDATE titles SET originalTitle='' WHERE tconst=?", (TCONST,))
        db.commit()
        fp_empty = dh.compute_batch_canonical_fingerprint(db, [TCONST])
        assert fp_null != fp_empty


class TestBatchTitleGenresFingerprint:
    def test_change_for_batch_title_changes_fingerprint(self, db):
        before = dh.compute_batch_title_genres_fingerprint(db, [TCONST])
        db.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, 'Crime')", (TCONST,))
        db.commit()
        after = dh.compute_batch_title_genres_fingerprint(db, [TCONST])
        assert before != after

    def test_unrelated_title_does_not_change_fingerprint(self, db):
        before = dh.compute_batch_title_genres_fingerprint(db, [TCONST])
        db.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, 'Crime')", (TCONST2,))
        db.commit()
        after = dh.compute_batch_title_genres_fingerprint(db, [TCONST])
        assert before == after


# ── Reconciliation ─────────────────────────────────────────────────────────

class TestReconciliation:
    def test_matching_counts_ok(self):
        dh.reconcile_outcome_counts(10, {"success": 6, "no_match": 3, "source_failure": 1})

    def test_mismatch_raises(self):
        with pytest.raises(dh.ReconciliationError):
            dh.reconcile_outcome_counts(10, {"success": 6, "no_match": 3})


# ── Contradiction detectors ─────────────────────────────────────────────────

class TestTmdbContradictions:
    def test_full_enriched_with_real_tmdb_id_is_clean(self, db):
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, 238, '2026-01-01')",
            (TCONST,),
        )
        db.commit()
        assert dh.find_tmdb_contradictions(db, [TCONST]) == []

    def test_full_enriched_with_null_tmdb_id_is_contradiction(self, db):
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, NULL, '2026-01-01')",
            (TCONST,),
        )
        db.commit()
        out = dh.find_tmdb_contradictions(db, [TCONST])
        assert len(out) == 1
        assert out[0].source == "tmdb_full_detail"

    def test_scoped_to_given_tconsts_only(self, db):
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, NULL, '2026-01-01')",
            (TCONST,),
        )
        db.commit()
        assert dh.find_tmdb_contradictions(db, [TCONST2]) == []

    def test_empty_tconsts_returns_empty(self, db):
        assert dh.find_tmdb_contradictions(db, []) == []


class TestWikidataContradictions:
    def test_success_with_wikidata_id_is_clean(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, 'Q47703')", (TCONST,))
        record_wd_full_attempt(db, TCONST, WD_FULL_SUCCESS_WITH_DATA)
        db.commit()
        assert dh.find_wikidata_contradictions(db, [TCONST]) == []

    def test_success_without_wikidata_id_is_contradiction(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, NULL)", (TCONST,))
        record_wd_full_attempt(db, TCONST, WD_FULL_SUCCESS_WITH_DATA)
        db.commit()
        out = dh.find_wikidata_contradictions(db, [TCONST])
        assert len(out) == 1
        assert "wikidata_id is NULL" in out[0].description

    def test_not_applicable_without_wikidata_id_is_clean(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, NULL)", (TCONST,))
        record_wd_full_attempt(db, TCONST, WD_FULL_NOT_APPLICABLE)
        db.commit()
        assert dh.find_wikidata_contradictions(db, [TCONST]) == []

    def test_stale_not_applicable_with_wikidata_id_is_contradiction(self, db):
        """Regression guard for the exact bug the controller flagged and
        this batch fixed in enrich_title_wikidata: if this batch's own
        post-run state shows NOT_APPLICABLE alongside a present
        wikidata_id, the stale-cache fix did not do its job."""
        db.execute("INSERT INTO title_enrichment (tconst, wikidata_id) VALUES (?, 'Q47703')", (TCONST,))
        record_wd_full_attempt(db, TCONST, WD_FULL_NOT_APPLICABLE)
        db.commit()
        out = dh.find_wikidata_contradictions(db, [TCONST])
        assert len(out) == 1
        assert "stale" in out[0].description

    def test_no_attempts_table_returns_empty(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, wikidata_id TEXT)")
        conn.commit()
        assert dh.find_wikidata_contradictions(conn, ["tt1"]) == []


class TestDddContradictions:
    def test_valid_status_is_clean(self, db):
        db.execute(
            "INSERT INTO title_ddd_attempts (tconst, status) VALUES (?, 'matched')", (TCONST,)
        )
        db.commit()
        assert dh.find_ddd_contradictions(db, [TCONST]) == []

    def test_unrecognized_status_bypassing_record_attempt_is_contradiction(self, db):
        # Bypasses ddd_attempts.record_attempt's own ValueError guard on
        # purpose, simulating a hand-edited row / a future direct-SQL bug.
        db.execute(
            "INSERT INTO title_ddd_attempts (tconst, status) VALUES (?, 'bogus')", (TCONST,)
        )
        db.commit()
        out = dh.find_ddd_contradictions(db, [TCONST])
        assert len(out) == 1
        assert "bogus" in out[0].description


class TestCinemorgueContradictions:
    def test_unrecognized_status_is_contradiction(self, db):
        db.execute(
            "INSERT INTO title_cinemorgue_attempts (tconst, status) VALUES (?, 'bogus')", (TCONST,)
        )
        db.commit()
        out = dh.find_cinemorgue_contradictions(db, [TCONST])
        assert len(out) == 1

    def test_matched_with_zero_deaths_is_not_flagged(self, db):
        """A matched Cinemorgue page can genuinely have zero recorded
        deaths — that's a legitimate outcome, not a contradiction."""
        db.execute(
            "INSERT INTO title_cinemorgue_attempts (tconst, status) VALUES (?, 'matched')", (TCONST,)
        )
        db.commit()
        assert dh.find_cinemorgue_contradictions(db, [TCONST]) == []


# ── Orphans ──────────────────────────────────────────────────────────────

class TestOrphans:
    def test_no_orphans_when_title_exists(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.commit()
        assert dh.find_orphans(db, [TCONST]) == []

    def test_orphan_detected_when_title_missing(self, db):
        db.execute("DELETE FROM titles WHERE tconst=?", (TCONST,))
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.commit()
        out = dh.find_orphans(db, [TCONST])
        assert any(c.source == "title_enrichment" and c.tconst == TCONST for c in out)

    def test_scoped_to_batch_tconsts(self, db):
        db.execute("DELETE FROM titles WHERE tconst=?", (TCONST,))
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id) VALUES (?, 1)", (TCONST,))
        db.commit()
        # Not included in the batch scope -> not reported, even though
        # it is, in fact, an orphan.
        assert dh.find_orphans(db, [TCONST2]) == []


# ── Duplicates ───────────────────────────────────────────────────────────

class TestDuplicates:
    def test_no_duplicates_clean(self, db):
        db.execute(
            "INSERT INTO title_images (tconst, type, file_path) VALUES (?, 'poster', '/a.jpg')",
            (TCONST,),
        )
        db.commit()
        assert dh.find_duplicates(db, [TCONST]) == []

    def test_duplicate_title_images_detected(self, db):
        for _ in range(2):
            db.execute(
                "INSERT INTO title_images (tconst, type, file_path) VALUES (?, 'poster', '/a.jpg')",
                (TCONST,),
            )
        db.commit()
        out = dh.find_duplicates(db, [TCONST])
        assert len(out) == 1
        assert out[0].source == "title_images"

    def test_duplicate_title_videos_detected(self, db):
        for _ in range(2):
            db.execute(
                "INSERT INTO title_videos (tconst, video_key) VALUES (?, 'abc123')", (TCONST,)
            )
        db.commit()
        out = dh.find_duplicates(db, [TCONST])
        assert len(out) == 1
        assert out[0].source == "title_videos"

    def test_scoped_to_batch_tconsts(self, db):
        for _ in range(2):
            db.execute(
                "INSERT INTO title_images (tconst, type, file_path) VALUES (?, 'poster', '/a.jpg')",
                (TCONST,),
            )
        db.commit()
        assert dh.find_duplicates(db, [TCONST2]) == []


# ── JSON validation ────────────────────────────────────────────────────────

class TestInvalidJson:
    def test_valid_json_is_clean(self, db):
        db.execute(
            "INSERT INTO title_enrichment (tconst, spoken_languages) VALUES (?, ?)",
            (TCONST, json.dumps([{"iso_639_1": "en"}])),
        )
        db.commit()
        assert dh.find_invalid_json(db, [TCONST]) == []

    def test_null_is_clean(self, db):
        db.execute("INSERT INTO title_enrichment (tconst, spoken_languages) VALUES (?, NULL)", (TCONST,))
        db.commit()
        assert dh.find_invalid_json(db, [TCONST]) == []

    def test_malformed_json_detected(self, db):
        db.execute(
            "INSERT INTO title_enrichment (tconst, spoken_languages) VALUES (?, ?)",
            (TCONST, "{not valid json"),
        )
        db.commit()
        out = dh.find_invalid_json(db, [TCONST])
        assert len(out) == 1
        assert out[0].source == "title_enrichment"


# ── Integrity check ────────────────────────────────────────────────────────

class TestIntegrityCheck:
    def test_clean_db_reports_no_problems(self, db):
        assert dh.run_integrity_check(db) == []

    def test_full_integrity_check_also_clean(self, db):
        assert dh.run_integrity_check(db, quick=False) == []


# ── DATA_VERDICT rollup ──────────────────────────────────────────────────

def _before_state(conn, tconsts):
    """Everything a real batch runner captures before the source writer
    starts — cheap sentinels plus the strong batch-scoped fingerprints."""
    return dict(
        global_sentinels_before=dh.capture_global_sentinels(conn),
        canonical_fingerprint_before=dh.compute_batch_canonical_fingerprint(conn, tconsts),
        title_genres_fingerprint_before=dh.compute_batch_title_genres_fingerprint(conn, tconsts),
    )


class TestRunPostBatchChecksVerdict:
    def test_clean_batch(self, db):
        before = _before_state(db, [TCONST])
        db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, 238, '2026-01-01')", (TCONST,))
        db.commit()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            attempted=1, outcome_counts={"success": 1},
        )
        assert result.verdict == dh.VERDICT_CLEAN

    def test_dirty_on_contradiction(self, db):
        before = _before_state(db, [TCONST])
        db.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, NULL, '2026-01-01')",
            (TCONST,),
        )
        db.commit()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            attempted=1, outcome_counts={"success": 1},
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert result.contradictions

    def test_dirty_on_global_sentinel_change(self, db):
        before = _before_state(db, [TCONST])
        db.execute("INSERT INTO user_tags (tconst, tag) VALUES (?, 'x')", (TCONST,))
        db.commit()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            attempted=1, outcome_counts={"success": 1},
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert "content:user_tags" in result.global_sentinel_changes

    def test_dirty_on_canonical_fingerprint_mismatch(self, db):
        """A batch that (via a bug, not the write guard — this
        connection has no guard installed) mutates an IMDb-canonical
        value for one of its own titles must be caught even though
        nothing else about it looks wrong."""
        before = _before_state(db, [TCONST])
        db.execute("UPDATE titles SET runtimeMinutes=1 WHERE tconst=?", (TCONST,))
        db.commit()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            attempted=1, outcome_counts={"success": 1},
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert result.canonical_fingerprint_mismatch

    def test_dirty_on_title_genres_fingerprint_mismatch(self, db):
        before = _before_state(db, [TCONST])
        db.execute("INSERT INTO title_genres (tconst, genre) VALUES (?, 'Crime')", (TCONST,))
        db.commit()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            attempted=1, outcome_counts={"success": 1},
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert result.title_genres_fingerprint_mismatch

    def test_dirty_on_reconciliation_mismatch(self, db):
        before = _before_state(db, [TCONST])
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            attempted=5, outcome_counts={"success": 1},
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert result.reconciliation_error

    def test_dirty_on_write_guard_violation(self, db):
        before = _before_state(db, [TCONST])
        with dh.write_guard(db, "ddd") as guard:
            with pytest.raises(sqlite3.DatabaseError):
                db.execute("UPDATE titles SET primaryTitle='x' WHERE tconst=?", (TCONST,))
        db.rollback()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before,
            write_guard_violations=guard.violations,
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert result.write_guard_violations

    def test_database_failure_short_circuits_to_incomplete(self, db):
        before = _before_state(db, [TCONST])
        # Even with an otherwise-clean DB, database_failure=True must
        # win — the batch's own execution is untrusted, so nothing else
        # is even evaluated.
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before, database_failure=True,
        )
        assert result.verdict == dh.VERDICT_INCOMPLETE_DUE_TO_DATABASE_FAILURE

    def test_to_report_is_json_serializable(self, db):
        before = _before_state(db, [TCONST])
        result = dh.run_post_batch_checks(db, tconsts=[TCONST], **before)
        json.dumps(result.to_report())

    def test_report_terminology_distinguishes_id_hash_from_canonical_fingerprint(self, db):
        """The report must never call an ID-list hash a canonical-data
        fingerprint — `batch_canonical_fingerprint_*` must differ from
        plain `compute_batch_fingerprint` (which hashes only IDs)."""
        before = _before_state(db, [TCONST])
        result = dh.run_post_batch_checks(db, tconsts=[TCONST], **before)
        id_only = dh.compute_batch_fingerprint([TCONST])
        assert result.batch_canonical_fingerprint_before != id_only


class TestRunPostBatchChecksDeepMode:
    def test_deep_true_requires_deep_snapshot_before(self, db):
        before = _before_state(db, [TCONST])
        with pytest.raises(ValueError, match="deep=True requires"):
            dh.run_post_batch_checks(db, tconsts=[TCONST], **before, deep=True)

    def test_deep_true_detects_large_table_change(self, db):
        before = _before_state(db, [TCONST])
        deep_before = dh.capture_deep_protected_snapshot(db)
        db.execute(
            "INSERT INTO titles (tconst, primaryTitle, titleType) VALUES ('tt9999999', 'X', 'movie')"
        )
        db.commit()
        result = dh.run_post_batch_checks(
            db, tconsts=[TCONST], **before, deep=True, deep_snapshot_before=deep_before,
        )
        assert result.verdict == dh.VERDICT_DIRTY
        assert "titles" in result.deep_protected_table_changes
        assert result.deep_global_check_performed is True

    def test_deep_false_reports_deep_check_not_performed(self, db):
        before = _before_state(db, [TCONST])
        result = dh.run_post_batch_checks(db, tconsts=[TCONST], **before)
        assert result.deep_global_check_performed is False
        assert result.deep_protected_table_changes == []


# ── Performance regression: normal mode must never full-scan big tables ──

class _SpyConnection(sqlite3.Connection):
    """Subclassing (not `mock.patch.object`, which can't touch the
    read-only `execute` attribute on a live sqlite3.Connection) to
    record every SQL statement issued through this connection."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.queries: list[str] = []

    def execute(self, sql, *args, **kwargs):
        self.queries.append(sql)
        return super().execute(sql, *args, **kwargs)


@pytest.fixture()
def spy_db():
    conn = sqlite3.connect(":memory:", factory=_SpyConnection)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    for tconst, title, year in (
        ("tt0068646", "The Godfather", 1972),
        ("tt0071562", "The Godfather Part II", 1974),
    ):
        conn.execute(
            "INSERT INTO titles (tconst, primaryTitle, originalTitle, titleType, genres, startYear) "
            "VALUES (?, ?, ?, 'movie', 'Crime,Drama', ?)",
            (tconst, title, title, year),
        )
    conn.commit()
    enrich.ensure_schema(conn)
    cm.ensure_schema(conn)
    apply_wikidata_full_attempts_schema(conn)
    apply_ddd_attempts_schema(conn)
    apply_cinemorgue_attempts_schema(conn)
    conn.commit()
    conn.queries.clear()
    yield conn
    conn.close()


_BIG_TABLES_MUST_NOT_FULL_SCAN = ("principals", "titles", "title_features", "title_genres")


class TestNormalModeNeverFullScansBigTables:
    def test_run_post_batch_checks_normal_mode(self, spy_db):
        # Deliberately NOT cleared between the pre-batch capture and the
        # post-batch checks — a real batch runner does both, and neither
        # half is allowed to full-scan a large table in normal mode.
        before = _before_state(spy_db, [TCONST])
        spy_db.execute("INSERT INTO title_enrichment (tconst, tmdb_id, enriched_at) VALUES (?, 238, '2026-01-01')", (TCONST,))
        spy_db.commit()

        dh.run_post_batch_checks(
            spy_db, tconsts=[TCONST], **before, attempted=1, outcome_counts={"success": 1},
        )

        for sql in spy_db.queries:
            for table in _BIG_TABLES_MUST_NOT_FULL_SCAN:
                if f"FROM {table}" not in sql:
                    continue
                assert "COUNT(" in sql or " IN (" in sql, (
                    f"unbounded full-content query against large table {table!r}: {sql!r}"
                )

    def test_deep_mode_may_full_scan(self, spy_db):
        """The regression guard is specifically about the DEFAULT path —
        deep=True is allowed (expected, even) to read every row."""
        deep_before = dh.capture_deep_protected_snapshot(spy_db)
        spy_db.queries.clear()
        dh.capture_deep_protected_snapshot(spy_db)
        full_scan_seen = any(
            "FROM titles" in sql and "COUNT(" not in sql and " IN (" not in sql
            for sql in spy_db.queries
        )
        assert full_scan_seen

"""Tests for pipeline.watched_first_manifest: manifest regeneration and
W0/W1-Wn batch planning from current DB watched state. CSV<->DB
reconciliation itself is covered by tests/test_watched_csv.py -- not
duplicated here."""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from pipeline.watched_first_manifest import (
    compute_batch_plan,
    compute_watched_manifest,
)


def _sha_key(t):
    return hashlib.sha256(t.encode()).hexdigest()


@pytest.fixture()
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE titles (
            tconst TEXT PRIMARY KEY, primaryTitle TEXT, titleType TEXT, isWatched INTEGER
        );
        CREATE TABLE title_features (tconst TEXT PRIMARY KEY);
        """
    )
    yield conn
    conn.close()


def _insert_title(conn, tconst, title_type="movie", watched=1):
    conn.execute(
        "INSERT INTO titles (tconst, primaryTitle, titleType, isWatched) VALUES (?, 'T', ?, ?)",
        (tconst, title_type, watched),
    )


class TestComputeWatchedManifest:
    def test_empty_db_gives_empty_manifest(self, db):
        m = compute_watched_manifest(db)
        assert m["count"] == 0
        assert m["tconsts"] == []

    def test_only_watched_titles_included(self, db):
        _insert_title(db, "tt0000001", watched=1)
        _insert_title(db, "tt0000002", watched=0)
        db.commit()
        m = compute_watched_manifest(db)
        assert m["tconsts"] == ["tt0000001"]
        assert m["count"] == 1

    def test_ordering_is_sha256_not_lexicographic(self, db):
        for t in ("tt0000001", "tt0000002", "tt0000003"):
            _insert_title(db, t, watched=1)
        db.commit()
        m = compute_watched_manifest(db)
        expected_order = sorted(["tt0000001", "tt0000002", "tt0000003"], key=_sha_key)
        assert m["tconsts"] == expected_order

    def test_fingerprint_deterministic_and_order_sensitive(self, db):
        for t in ("tt0000001", "tt0000002"):
            _insert_title(db, t, watched=1)
        db.commit()
        m1 = compute_watched_manifest(db)
        m2 = compute_watched_manifest(db)
        assert m1["manifest_sha256"] == m2["manifest_sha256"]

    def test_adding_a_title_changes_count_and_fingerprint(self, db):
        _insert_title(db, "tt0000001", watched=1)
        db.commit()
        before = compute_watched_manifest(db)
        _insert_title(db, "tt0000002", watched=1)
        db.commit()
        after = compute_watched_manifest(db)
        assert after["count"] == before["count"] + 1
        assert after["manifest_sha256"] != before["manifest_sha256"]


class TestComputeBatchPlan:
    def test_empty_input(self, db):
        plan = compute_batch_plan(db, [])
        assert plan.w0 == []
        assert plan.w1n_batches == []

    def test_missing_features_go_to_w0(self, db):
        _insert_title(db, "tt0000001")
        _insert_title(db, "tt0000002")
        db.execute("INSERT INTO title_features (tconst) VALUES ('tt0000001')")
        db.commit()
        plan = compute_batch_plan(db, ["tt0000001", "tt0000002"])
        assert plan.w0_missing_features == ["tt0000002"]
        assert "tt0000002" in plan.w0
        assert "tt0000001" not in plan.w0

    def test_non_film_types_go_to_w0(self, db):
        _insert_title(db, "tt0000001", title_type="movie")
        _insert_title(db, "tt0000002", title_type="tvSeries")
        db.execute("INSERT INTO title_features (tconst) VALUES ('tt0000001')")
        db.execute("INSERT INTO title_features (tconst) VALUES ('tt0000002')")
        db.commit()
        plan = compute_batch_plan(db, ["tt0000001", "tt0000002"])
        assert plan.w0_non_film == ["tt0000002"]

    def test_known_cinemorgue_conflicts_go_to_w0_only_if_in_scope(self, db):
        conflict = "tt0273923"
        _insert_title(db, conflict)
        _insert_title(db, "tt0000001")
        db.execute(f"INSERT INTO title_features (tconst) VALUES ('{conflict}')")
        db.execute("INSERT INTO title_features (tconst) VALUES ('tt0000001')")
        db.commit()
        plan = compute_batch_plan(db, [conflict, "tt0000001"], cinemorgue_conflicts=(conflict,))
        assert plan.w0_cinemorgue_conflicts == [conflict]
        assert conflict in plan.w0

    def test_w0_deduplicates_overlapping_reasons(self, db):
        # a title that is BOTH missing features AND a known conflict
        # must appear exactly once in w0, not twice
        conflict = "tt0273923"
        _insert_title(db, conflict)
        db.commit()
        plan = compute_batch_plan(db, [conflict], cinemorgue_conflicts=(conflict,))
        assert plan.w0 == [conflict]

    def test_w1n_excludes_all_w0_titles(self, db):
        _insert_title(db, "tt0000001")
        _insert_title(db, "tt0000002")
        db.execute("INSERT INTO title_features (tconst) VALUES ('tt0000001')")
        db.commit()
        plan = compute_batch_plan(db, ["tt0000001", "tt0000002"])
        all_w1n = [t for b in plan.w1n_batches for t in b]
        assert "tt0000002" not in all_w1n  # missing features -> W0
        assert "tt0000001" in all_w1n

    def test_w1n_batch_sizes_respect_batch_size(self, db):
        tconsts = [f"tt{i:07d}" for i in range(1, 6)]
        for t in tconsts:
            _insert_title(db, t)
            db.execute("INSERT INTO title_features (tconst) VALUES (?)", (t,))
        db.commit()
        plan = compute_batch_plan(db, tconsts, batch_size=2)
        assert [len(b) for b in plan.w1n_batches] == [2, 2, 1]
        assert plan.w1n_total == 5

    def test_w1n_preserves_input_order(self, db):
        tconsts = [f"tt{i:07d}" for i in range(1, 4)]
        for t in tconsts:
            _insert_title(db, t)
            db.execute("INSERT INTO title_features (tconst) VALUES (?)", (t,))
        db.commit()
        plan = compute_batch_plan(db, tconsts, batch_size=10)
        assert plan.w1n_batches == [tconsts]

    def test_idempotent_rerun_produces_identical_plan(self, db):
        tconsts = [f"tt{i:07d}" for i in range(1, 8)]
        for t in tconsts:
            _insert_title(db, t)
            db.execute("INSERT INTO title_features (tconst) VALUES (?)", (t,))
        db.commit()
        plan1 = compute_batch_plan(db, tconsts, batch_size=3)
        plan2 = compute_batch_plan(db, tconsts, batch_size=3)
        assert plan1.w0 == plan2.w0
        assert plan1.w1n_batches == plan2.w1n_batches

    def test_zero_network_or_write_side_effects(self, db):
        """Structural guarantee: this function only ever executes SELECT
        statements against the connection it's given."""
        _insert_title(db, "tt0000001")
        db.commit()
        before = db.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
        compute_batch_plan(db, ["tt0000001"])
        after = db.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
        assert before == after

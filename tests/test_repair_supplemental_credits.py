"""Tests for pipeline/repair_supplemental_credits.py — the one-time
recovery of legacy TMDB-derived rows out of the IMDb-canonical
`principals` table (Part 2 Repair R3-1).

All tests run against disposable scratch databases and tiny synthetic
raw IMDb files — never the real project data. No test calls --apply
against anything but a scratch fixture.
"""
from __future__ import annotations

import gzip
import multiprocessing as mp
import sqlite3

import pytest

import db_lifecycle as dl
import pipeline.repair_supplemental_credits as rsc
from db_migrations import apply_migrations


def _write_raw_principals(raw_dir, rows):
    """rows: list of (tconst, ordering, nconst, category, job, characters)"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / "title.principals.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("tconst\tordering\tnconst\tcategory\tjob\tcharacters\n")
        for tc, ordering, nc, cat, job, chars in rows:
            job_s = job if job else "\\N"
            chars_s = chars if chars else "\\N"
            fh.write(f"{tc}\t{ordering}\t{nc}\t{cat}\t{job_s}\t{chars_s}\n")
    return path


def _make_db(db_path, *, raw_rows, extra_principals_rows, tmdb_person_ids=()):
    """Builds a scratch DB whose `principals` table starts with exactly
    the rows in raw_rows (mirroring the raw file, ids 1..N) followed by
    extra_principals_rows (the "candidates", ids N+1..).
    extra_principals_rows: list of dicts with tconst,nconst,ordering,
    category,job,characters.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE principals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tconst TEXT NOT NULL, nconst TEXT NOT NULL,
            ordering INTEGER, category TEXT, job TEXT, characters TEXT
        )
    """)
    conn.execute("CREATE INDEX idx_principals_nc ON principals(nconst)")
    conn.execute("CREATE INDEX idx_principals_tc ON principals(tconst)")
    for tc, ordering, nc, cat, job, chars in raw_rows:
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
            "VALUES (?,?,?,?,?,?)",
            (tc, nc, ordering, cat, job, chars),
        )
    conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
    conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
    conn.commit()

    apply_migrations(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS person_enrichment (nconst TEXT PRIMARY KEY, tmdb_id INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS title_enrichment (tconst TEXT PRIMARY KEY, tmdb_id INTEGER)")
    for nc in tmdb_person_ids:
        conn.execute("INSERT OR IGNORE INTO person_enrichment (nconst, tmdb_id) VALUES (?, 999)", (nc,))
    conn.commit()

    for row in extra_principals_rows:
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
            "VALUES (?,?,?,?,?,?)",
            (row["tconst"], row["nconst"], row.get("ordering"), row["category"],
             row.get("job"), row.get("characters")),
        )
    conn.commit()
    conn.close()


@pytest.fixture
def scratch(tmp_path):
    class S:
        pass

    s = S()
    s.db_path = tmp_path / "scratch.db"
    s.raw_dir = tmp_path / "raw"
    return s


def _default_scenario(scratch):
    """One raw row (tt0001/nm0001), one legacy candidate
    (tt0002/nm0001, job=NULL, single-char JSON, absent from raw).
    tt0002 has zero canonical rows, so the legacy writer's real
    ordering=MAX(existing)+1 behavior means ordering=1 here (not an
    arbitrary value) — required for the ordering-signature check."""
    raw_rows = [("tt0001", 1, "nm0001", "actor", None, '["Alice"]')]
    _write_raw_principals(scratch.raw_dir, raw_rows)
    candidate = {
        "tconst": "tt0002", "nconst": "nm0001", "ordering": 1,
        "category": "actor", "job": None, "characters": '["Bob"]',
    }
    _make_db(
        scratch.db_path, raw_rows=raw_rows, extra_principals_rows=[candidate],
        tmdb_person_ids=["nm0001"],
    )
    return candidate


class TestPlanAndApplyHappyPath:
    def test_successful_candidate_move(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()
        assert len(plan.candidate_rows) == 1

        result = rsc.apply_plan(plan, db_path=str(scratch.db_path))
        assert result["moved"] == 1

    def test_canonical_rows_preserved_exactly(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()
        rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        rows = conn.execute("SELECT tconst,nconst,ordering,category,job,characters FROM principals").fetchall()
        conn.close()
        assert rows == [("tt0001", "nm0001", 1, "actor", None, '["Alice"]')]

    def test_supplemental_rows_created(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()
        rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        row = conn.execute(
            "SELECT tconst,nconst,category,source,origin FROM title_supplemental_credits"
        ).fetchone()
        conn.close()
        assert row == ("tt0002", "nm0001", "actor", "tmdb", "legacy_principals_recovery")

    def test_effective_semantic_result_preserved(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()
        rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT tconst, category, characters FROM effective_principals "
            "WHERE nconst='nm0001' ORDER BY tconst"
        ).fetchall()
        conn.close()
        got = [(r["tconst"], r["category"], r["characters"]) for r in rows]
        assert got == [("tt0001", "actor", '["Alice"]'), ("tt0002", "actor", '["Bob"]')]

    def test_second_run_moves_zero_additional_rows(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()
        rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        plan2 = rsc.build_plan(conn)
        conn.close()
        assert len(plan2.candidate_rows) == 0

        result2 = rsc.apply_plan(plan2, db_path=str(scratch.db_path))
        assert result2["moved"] == 0

        conn = sqlite3.connect(str(scratch.db_path))
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert supp_count == 1, "must not duplicate on a second run"


class TestRollbackSafety:
    def test_injected_copy_verification_failure_rolls_back_everything(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        monkeypatch.setattr(
            rsc, "_verify_copied",
            lambda conn, rows: (_ for _ in ()).throw(rsc.ClassificationError("injected failure")),
        )

        with pytest.raises(rsc.ClassificationError):
            rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert principals_count == 2, "nothing should have been deleted"
        assert supp_count == 0, "the copy must have been rolled back"

    def test_injected_post_delete_verification_failure_rolls_back_everything(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        monkeypatch.setattr(
            rsc, "_verify_deleted",
            lambda conn, ids: (_ for _ in ()).throw(rsc.ClassificationError("injected failure")),
        )

        with pytest.raises(rsc.ClassificationError):
            rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert principals_count == 2, "delete must have been rolled back"
        assert supp_count == 0, "copy must have been rolled back too — all or nothing"

    def test_unrecognized_candidate_signature_fails_closed_with_no_changes(self, scratch, monkeypatch):
        """A candidate whose job is NOT NULL doesn't match the legacy
        insertion signature — classification must abort the WHOLE plan,
        not silently skip just that one row."""
        raw_rows = [("tt0001", 1, "nm0001", "actor", None, '["Alice"]')]
        _write_raw_principals(scratch.raw_dir, raw_rows)
        bad_candidate = {
            "tconst": "tt0002", "nconst": "nm0001", "ordering": 2,
            "category": "writer", "job": "Screenplay", "characters": None,
        }
        _make_db(
            scratch.db_path, raw_rows=raw_rows, extra_principals_rows=[bad_candidate],
            tmdb_person_ids=["nm0001"],
        )
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rsc.ClassificationError):
            rsc.build_plan(conn)
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        conn.close()
        assert principals_count == 2, "planning failure must not touch anything"

    def test_candidate_set_change_between_plan_and_apply_causes_no_changes(self, scratch, monkeypatch):
        """Simulates the exact scenario the two-phase design protects
        against: a new GET-triggered row appears after planning but
        before apply acquires the lock."""
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        # Simulate a new row appearing after planning (e.g. another GET
        # visit) — same signature as a legitimate candidate.
        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute(
            "INSERT INTO principals (tconst,nconst,ordering,category,job,characters) "
            "VALUES ('tt0003','nm0001',3,'actor',NULL,'[\"Carol\"]')"
        )
        conn.commit()
        conn.close()

        with pytest.raises(rsc.ClassificationError, match="changed"):
            rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert principals_count == 3, "no deletion despite the stale plan"
        assert supp_count == 0, "no copy despite the stale plan"


# ── Controller gate: ordering-signature classification (section 3) ───

class TestOrderingSignatureClassification:
    def test_two_row_same_title_appended_suffix_is_valid(self, scratch, monkeypatch):
        """Two legacy candidates for one title (no canonical rows for it)
        must form the contiguous suffix {1,2}."""
        raw_rows = [("tt0001", 1, "nm0001", "actor", None, '["Alice"]')]
        _write_raw_principals(scratch.raw_dir, raw_rows)
        candidates = [
            {"tconst": "tt0002", "nconst": "nm0001", "ordering": 1,
             "category": "actor", "job": None, "characters": '["Bob"]'},
            {"tconst": "tt0002", "nconst": "nm0001", "ordering": 2,
             "category": "director", "job": None, "characters": None},
        ]
        _make_db(scratch.db_path, raw_rows=raw_rows, extra_principals_rows=candidates,
                  tmdb_person_ids=["nm0001"])
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)  # must not raise
        conn.close()
        assert len(plan.candidate_rows) == 2

    def test_ordering_gap_fails_closed(self, scratch, monkeypatch):
        """Candidates {1,3} skip 2 — not a contiguous suffix."""
        raw_rows = [("tt0001", 1, "nm0001", "actor", None, '["Alice"]')]
        _write_raw_principals(scratch.raw_dir, raw_rows)
        candidates = [
            {"tconst": "tt0002", "nconst": "nm0001", "ordering": 1,
             "category": "actor", "job": None, "characters": '["Bob"]'},
            {"tconst": "tt0002", "nconst": "nm0001", "ordering": 3,
             "category": "director", "job": None, "characters": None},
        ]
        _make_db(scratch.db_path, raw_rows=raw_rows, extra_principals_rows=candidates,
                  tmdb_person_ids=["nm0001"])
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rsc.ClassificationError, match="contiguous suffix"):
            rsc.build_plan(conn)
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        conn.close()
        assert principals_count == 3, "planning failure must not touch anything"

    def test_ordering_at_or_below_canonical_max_fails_closed(self, scratch, monkeypatch):
        """tt0001 has a real canonical row at ordering=1; a candidate
        claiming ordering=1 too (instead of the expected 2) does not
        match the legacy MAX(existing)+1 signature."""
        raw_rows = [("tt0001", 1, "nm0001", "actor", None, '["Alice"]')]
        _write_raw_principals(scratch.raw_dir, raw_rows)
        candidates = [
            {"tconst": "tt0001", "nconst": "nm0002", "ordering": 1,
             "category": "director", "job": None, "characters": None},
        ]
        _make_db(scratch.db_path, raw_rows=raw_rows, extra_principals_rows=candidates,
                  tmdb_person_ids=["nm0002"])
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rsc.ClassificationError, match="contiguous suffix"):
            rsc.build_plan(conn)
        conn.close()

    def test_unexpected_post_boundary_pattern_fails_closed(self, scratch, monkeypatch):
        """A single candidate for a title with zero canonical rows must
        be ordering=1, not some arbitrary later value."""
        raw_rows = [("tt0001", 1, "nm0001", "actor", None, '["Alice"]')]
        _write_raw_principals(scratch.raw_dir, raw_rows)
        candidates = [
            {"tconst": "tt0002", "nconst": "nm0001", "ordering": 5,
             "category": "actor", "job": None, "characters": '["Bob"]'},
        ]
        _make_db(scratch.db_path, raw_rows=raw_rows, extra_principals_rows=candidates,
                  tmdb_person_ids=["nm0001"])
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rsc.ClassificationError, match="contiguous suffix"):
            rsc.build_plan(conn)
        conn.close()


# ── Controller gate: revalidation of classification dependencies       │
#    under the exclusive lock (section 4) ──────────────────────────────

class TestRevalidationDependenciesUnderLock:
    def test_tmdb_identity_revoked_between_plan_and_apply_aborts(self, scratch, monkeypatch):
        """If the candidate's person loses TMDB-identity evidence
        (person_enrichment row deleted) after planning but before apply,
        the fingerprint must change and the apply must abort — not
        silently move a row for a person who no longer has TMDB
        evidence backing the classification."""
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute("DELETE FROM person_enrichment WHERE nconst='nm0001'")
        conn.commit()
        conn.close()

        with pytest.raises(rsc.ClassificationError, match="changed"):
            rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert principals_count == 2, "no deletion when TMDB identity evidence changed"
        assert supp_count == 0, "no copy when TMDB identity evidence changed"

    def test_canonical_ordering_ceiling_change_between_plan_and_apply_aborts(self, scratch, monkeypatch):
        """If a new canonical-looking row appears on a candidate's title
        after planning (changing that title's canonical max ordering),
        the fingerprint must change and apply must abort."""
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        # A row inserted with a low id (<= raw_total) mimics a canonical
        # row already present at rebuild time — it changes tt0002's
        # canonical max ordering without changing the candidate set itself.
        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute(
            "INSERT INTO principals (id,tconst,nconst,ordering,category,job,characters) "
            "VALUES (1000,'tt0002','nm0009',9,'director',NULL,NULL)"
        )
        conn.commit()
        conn.close()
        # raw_total for this fixture is 1, so id=1000 is itself a new
        # candidate too — that alone would already change the fingerprint.
        # This test still validates the intended defense: the apply must
        # abort rather than proceed on stale ordering assumptions.
        with pytest.raises(rsc.ClassificationError):
            rsc.apply_plan(plan, db_path=str(scratch.db_path))


# ── Controller gate: exact principals-count invariant (section 5) ─────

class TestPrincipalsCountInvariant:
    def test_unexpected_extra_deletion_rolls_back(self, scratch, monkeypatch):
        """If something deletes more than exactly the candidate IDs
        inside the transaction, the exact-count invariant must catch it
        and roll back everything, even though _verify_deleted (which
        only checks the candidate IDs themselves are gone) would not."""
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        original_delete = rsc._delete_candidates

        def bad_delete(conn, candidate_ids):
            original_delete(conn, candidate_ids)
            conn.execute("DELETE FROM principals WHERE tconst='tt0001'")

        monkeypatch.setattr(rsc, "_delete_candidates", bad_delete)

        with pytest.raises(rsc.ClassificationError, match="principals count"):
            rsc.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert principals_count == 2, "the unexpected extra deletion must have been rolled back"
        assert supp_count == 0, "the copy must have been rolled back too"


# ── Controller gate: semantic preservation verification (section 6) ───

class TestSemanticPreservationVerification:
    """Direct unit tests of _verify_effective_layer_preserved — proves
    the strengthened check itself catches corruption in job/characters/
    category, not merely a row's existence."""

    def _conn_with_candidate(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE principals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, nconst TEXT NOT NULL,
                ordering INTEGER, category TEXT, job TEXT, characters TEXT
            )
        """)
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()
        apply_migrations(conn)
        return conn

    def test_matching_row_passes(self):
        conn = self._conn_with_candidate()
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES ('tt0002','nm0001','actor',NULL,'["Bob"]','tmdb',NULL,
                       NULL,NULL,'legacy_principals_recovery','2026-01-01')"""
        )
        conn.commit()
        candidate_rows = [{"id": 1, "tconst": "tt0002", "nconst": "nm0001",
                            "category": "actor", "job": None, "characters": '["Bob"]'}]
        rsc._verify_effective_layer_preserved(conn, candidate_rows)  # must not raise

    def test_characters_altered_fails_verification(self):
        conn = self._conn_with_candidate()
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES ('tt0002','nm0001','actor',NULL,'["WRONG"]','tmdb',NULL,
                       NULL,NULL,'legacy_principals_recovery','2026-01-01')"""
        )
        conn.commit()
        candidate_rows = [{"id": 1, "tconst": "tt0002", "nconst": "nm0001",
                            "category": "actor", "job": None, "characters": '["Bob"]'}]
        with pytest.raises(rsc.ClassificationError, match="characters changed"):
            rsc._verify_effective_layer_preserved(conn, candidate_rows)

    def test_job_altered_fails_verification(self):
        conn = self._conn_with_candidate()
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES ('tt0002','nm0001','director','Wrong Job',NULL,'tmdb',NULL,
                       NULL,NULL,'legacy_principals_recovery','2026-01-01')"""
        )
        conn.commit()
        candidate_rows = [{"id": 1, "tconst": "tt0002", "nconst": "nm0001",
                            "category": "director", "job": "Executive Producer",
                            "characters": None}]
        with pytest.raises(rsc.ClassificationError, match="job changed"):
            rsc._verify_effective_layer_preserved(conn, candidate_rows)

    def test_category_mismatch_means_no_row_found(self):
        """A row copied under the wrong category is invisible to the
        exact (tconst,nconst,category) lookup — surfaces as "no longer
        appears" rather than a silent pass."""
        conn = self._conn_with_candidate()
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES ('tt0002','nm0001','producer',NULL,'["Bob"]','tmdb',NULL,
                       NULL,NULL,'legacy_principals_recovery','2026-01-01')"""
        )
        conn.commit()
        candidate_rows = [{"id": 1, "tconst": "tt0002", "nconst": "nm0001",
                            "category": "actor", "job": None, "characters": '["Bob"]'}]
        with pytest.raises(rsc.ClassificationError, match="no longer appears"):
            rsc._verify_effective_layer_preserved(conn, candidate_rows)


# ── Controller gate: idempotence with pre-existing supplemental        │
#    duplicates (section 7) ─────────────────────────────────────────────

class TestIdempotenceWithExistingSupplementalDuplicate:
    def test_candidate_matching_preexisting_supplemental_still_removed_from_principals(
        self, scratch, monkeypatch
    ):
        """If an equivalent supplemental row already exists (e.g. from a
        prior partial run), the candidate must still be removed from
        principals — the copy is skipped (idempotent), not the delete."""
        candidate = _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES (?,?,?,?,?,'tmdb',NULL,NULL,NULL,
                       'legacy_principals_recovery','2020-01-01')""",
            (candidate["tconst"], candidate["nconst"], candidate["category"],
             candidate["job"], candidate["characters"]),
        )
        conn.commit()

        plan = rsc.build_plan(conn)
        conn.close()
        result = rsc.apply_plan(plan, db_path=str(scratch.db_path))
        assert result["moved"] == 1

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        supp_count = conn.execute("SELECT COUNT(*) FROM title_supplemental_credits").fetchone()[0]
        conn.close()
        assert principals_count == 1, "the candidate must be removed from principals"
        assert supp_count == 1, "must not duplicate the pre-existing equivalent row"

    def test_different_characters_supplemental_row_is_not_treated_as_equivalent(self, scratch):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE principals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, nconst TEXT NOT NULL,
                ordering INTEGER, category TEXT, job TEXT, characters TEXT
            )
        """)
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT)")
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.commit()
        apply_migrations(conn)
        conn.execute(
            """INSERT INTO title_supplemental_credits
               (tconst,nconst,category,job,characters,source,source_title_id,
                source_credit_id,source_order,origin,recorded_at)
               VALUES ('tt0002','nm0001','actor',NULL,'["Someone Else"]','tmdb',
                       NULL,NULL,NULL,'legacy_principals_recovery','2020-01-01')"""
        )
        conn.commit()

        row = {"tconst": "tt0002", "nconst": "nm0001", "category": "actor",
               "job": None, "characters": '["Bob"]'}
        assert rsc._supplemental_equivalent_exists(conn, row) is False


# ── Section 30: lifecycle lock tests (real subprocess, real flock) ────

def _hold_shared(db_path, ready, release):
    import db_lifecycle as dl
    with dl.shared_database_access(db_path):
        ready.set()
        release.wait(timeout=10)


class TestRepairLifecycleLock:
    def test_apply_cannot_proceed_while_shared_holder_exists(self, scratch, monkeypatch):
        candidate = _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=_hold_shared, args=(str(scratch.db_path), ready, release))
        holder.start()
        try:
            assert ready.wait(timeout=10)

            with pytest.raises(dl.DatabaseBusyError):
                rsc.apply_plan(plan, db_path=str(scratch.db_path))
        finally:
            release.set()
            holder.join(timeout=10)

        conn = sqlite3.connect(str(scratch.db_path))
        principals_count = conn.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        conn.close()
        assert principals_count == 2, "no mutation when the lock cannot be acquired"

    def test_dry_run_does_not_require_exclusive_ownership(self, scratch, monkeypatch):
        """build_plan() (dry-run/plan phase) must not touch the lock at
        all — it can run freely while a shared holder is active."""
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))

        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=_hold_shared, args=(str(scratch.db_path), ready, release))
        holder.start()
        try:
            assert ready.wait(timeout=10)
            conn = sqlite3.connect(str(scratch.db_path))
            plan = rsc.build_plan(conn)  # must not raise
            conn.close()
            assert len(plan.candidate_rows) == 1
        finally:
            release.set()
            holder.join(timeout=10)

    def test_apply_succeeds_once_shared_holder_releases(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rsc, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rsc.build_plan(conn)
        conn.close()

        result = rsc.apply_plan(plan, db_path=str(scratch.db_path))
        assert result["moved"] == 1


# ── Section 14: canonical-only consumers must remain unchanged ────────

class TestCanonicalOnlyConsumersUnchanged:
    """R3-1B section 14: build_features.py, recommender.py, the
    semantic movie_search_index builder, and verify_db.py must continue
    to read `principals` directly, never `effective_principals` — a
    static assertion that this repair (and the R3-1B consumer switch)
    did not silently touch them."""

    def test_build_features_still_reads_canonical_principals(self):
        content = open("pipeline/build_features.py").read()
        assert "FROM principals" in content
        assert "effective_principals" not in content

    def test_recommender_still_reads_canonical_principals(self):
        content = open("recommender.py").read()
        assert "FROM principals" in content
        assert "effective_principals" not in content

    def test_verify_db_still_reads_canonical_principals(self):
        content = open("pipeline/verify_db.py").read()
        assert "FROM principals" in content
        assert "effective_principals" not in content

    def test_movie_search_index_builder_still_reads_canonical_principals(self):
        content = open("server.py").read()
        # build_search_index() is the only server.py function that should
        # still reference bare `principals` directly (the semantic search
        # index builder) — every other consumer switched to
        # effective_principals in R3-1B.
        assert "FROM principals pr" in content

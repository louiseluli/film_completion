"""Tests for pipeline/repair_genre_provenance.py — the one-time recovery
of TMDB-merged genre tokens out of the IMDb-canonical titles.genres
column (Part 2 Repair R3-2).

All tests run against disposable scratch databases and tiny synthetic
raw IMDb files — never the real project data. No test calls --apply
against anything but a scratch fixture.
"""
from __future__ import annotations

import gzip
import json
import multiprocessing as mp
import sqlite3

import pytest

import db_lifecycle as dl
import pipeline.repair_genre_provenance as rgp


def _write_raw_titles(raw_dir, rows):
    """rows: list of (tconst, genres)"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / "title.basics.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres\n")
        for tc, genres in rows:
            g = genres if genres else "\\N"
            fh.write(f"{tc}\tmovie\tTitle {tc}\tTitle {tc}\t0\t2000\t\\N\t100\t{g}\n")
    return path


def _make_db(db_path, *, titles, tmdb_genres=None):
    """titles: list of (tconst, current_genres). tmdb_genres: {tconst: [names]}."""
    tmdb_genres = tmdb_genres or {}
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);
        CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
        CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
        CREATE TABLE genre_mapping (
            canonical_name TEXT NOT NULL, source TEXT NOT NULL,
            source_id TEXT NOT NULL, source_label TEXT NOT NULL,
            PRIMARY KEY (source, source_id, canonical_name)
        );
    """)
    for tc, genres in titles:
        conn.execute("INSERT INTO titles VALUES (?, ?)", (tc, genres))
        conn.execute(
            "INSERT INTO title_enrichment (tconst, tmdb_genres) VALUES (?, ?)",
            (tc, json.dumps(tmdb_genres.get(tc, []))),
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
    """Three titles: exact-raw, alias-only, additive-TMDB — matching the
    three real classes confirmed live in R3-2A."""
    raw_rows = [
        ("tt0001", "Crime,Drama"),
        ("tt0002", "Sci-Fi,Comedy"),
        ("tt0003", "Action,Adventure,Thriller"),
    ]
    _write_raw_titles(scratch.raw_dir, raw_rows)
    _make_db(
        scratch.db_path,
        titles=[
            ("tt0001", "Crime,Drama"),               # EXACT_RAW
            ("tt0002", "Comedy,Science Fiction"),     # ALIAS_ONLY
            ("tt0003", "Action,Adventure,Thriller,War"),  # ADDITIVE_NON_IMDB
        ],
        tmdb_genres={
            "tt0001": ["Crime", "Drama"],
            "tt0002": ["Comedy", "Science Fiction"],
            "tt0003": ["Action", "Adventure", "Thriller", "War"],
        },
    )


class TestClassification:
    def test_exact_raw(self, scratch, monkeypatch):
        raw_rows = [("tt0001", "Crime,Drama")]
        _write_raw_titles(scratch.raw_dir, raw_rows)
        _make_db(scratch.db_path, titles=[("tt0001", "Crime,Drama")],
                  tmdb_genres={"tt0001": ["Crime", "Drama"]})
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        assert plan.class_counts == {"EXACT_RAW": 1}
        assert plan.repairable == []

    def test_alias_only(self, scratch, monkeypatch):
        raw_rows = [("tt0002", "Sci-Fi,Comedy")]
        _write_raw_titles(scratch.raw_dir, raw_rows)
        _make_db(scratch.db_path, titles=[("tt0002", "Comedy,Science Fiction")],
                  tmdb_genres={"tt0002": ["Comedy", "Science Fiction"]})
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        assert plan.class_counts == {"ALIAS_ONLY": 1}
        assert [c.tconst for c in plan.repairable] == ["tt0002"]

    def test_additive_non_imdb_requires_tmdb_evidence(self, scratch, monkeypatch):
        raw_rows = [("tt0003", "Action,Adventure,Thriller")]
        _write_raw_titles(scratch.raw_dir, raw_rows)
        _make_db(scratch.db_path, titles=[("tt0003", "Action,Adventure,Thriller,War")],
                  tmdb_genres={"tt0003": ["Action", "Adventure", "Thriller", "War"]})
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        assert plan.class_counts == {"ADDITIVE_NON_IMDB": 1}

    def test_missing_raw_genre_fails_closed(self, scratch, monkeypatch):
        raw_rows = [("tt0004", "Action,Drama,War")]
        _write_raw_titles(scratch.raw_dir, raw_rows)
        _make_db(scratch.db_path, titles=[("tt0004", "Action,Drama")],  # missing War
                  tmdb_genres={"tt0004": ["Action", "Drama"]})
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rgp.ClassificationError, match="MISSING_RAW_GENRE"):
            rgp.build_plan(conn)
        conn.close()

    def test_unexplained_additive_genre_fails_closed(self, scratch, monkeypatch):
        """An additive genre NOT found in the title's own tmdb_genres
        must not be silently accepted as safe — the whole plan refuses."""
        raw_rows = [("tt0005", "Action,Drama")]
        _write_raw_titles(scratch.raw_dir, raw_rows)
        _make_db(scratch.db_path, titles=[("tt0005", "Action,Drama,Horror")],
                  tmdb_genres={"tt0005": ["Action", "Drama"]})  # Horror NOT here
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rgp.ClassificationError, match="OTHER_DIFFERENCE"):
            rgp.build_plan(conn)
        conn.close()

    def test_tconst_missing_from_raw_snapshot_fails_closed(self, scratch, monkeypatch):
        raw_rows = [("tt0001", "Crime,Drama")]  # tt0999 absent
        _write_raw_titles(scratch.raw_dir, raw_rows)
        _make_db(scratch.db_path, titles=[("tt0999", "Action")],
                  tmdb_genres={"tt0999": ["Action"]})
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        with pytest.raises(rgp.ClassificationError):
            rgp.build_plan(conn)
        conn.close()


class TestApplyHappyPath:
    def test_exact_raw_restoration(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        result = rgp.apply_plan(plan, db_path=str(scratch.db_path))
        assert result["repaired"] == 2  # tt0002 (alias), tt0003 (additive)

        conn = sqlite3.connect(str(scratch.db_path))
        genres = dict(conn.execute("SELECT tconst, genres FROM titles").fetchall())
        conn.close()
        # Exact raw string used directly — never reconstructed via alias reversal.
        assert genres == {
            "tt0001": "Crime,Drama",
            "tt0002": "Sci-Fi,Comedy",
            "tt0003": "Action,Adventure,Thriller",
        }

    def test_effective_output_preserved_after_repair(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        tt3_facets = sorted(
            r[0] for r in conn.execute("SELECT genre FROM title_genres WHERE tconst='tt0003'")
        )
        conn.close()
        # War (TMDB-confirmed) must still appear in the product-facing
        # effective set even though it's gone from canonical titles.genres.
        assert tt3_facets == ["Action", "Adventure", "Thriller", "War"]

    def test_genre_mapping_regenerated(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        count = conn.execute("SELECT COUNT(*) FROM genre_mapping").fetchone()[0]
        conn.close()
        assert count > 0

    def test_idempotent_second_dry_run_finds_nothing(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        plan2 = rgp.build_plan(conn)
        conn.close()
        assert plan2.class_counts == {"EXACT_RAW": 3}
        assert plan2.repairable == []

    def test_exact_tconst_targeting_other_titles_untouched(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        tt1 = conn.execute("SELECT genres FROM titles WHERE tconst='tt0001'").fetchone()[0]
        conn.close()
        assert tt1 == "Crime,Drama", "EXACT_RAW title must be untouched (never UPDATEd)"


class TestRollbackSafety:
    def test_tmdb_json_change_between_plan_and_apply_aborts(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute(
            "UPDATE title_enrichment SET tmdb_genres=? WHERE tconst='tt0003'",
            (json.dumps(["Action", "Adventure", "Thriller", "War", "Extra"]),),
        )
        conn.commit()
        conn.close()

        with pytest.raises(rgp.ClassificationError, match="changed"):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        genres = conn.execute("SELECT genres FROM titles WHERE tconst='tt0003'").fetchone()[0]
        conn.close()
        assert genres == "Action,Adventure,Thriller,War", "no mutation despite the stale plan"

    def test_titles_genres_change_between_plan_and_apply_aborts(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute("UPDATE titles SET genres='Action,Adventure,Thriller,War,Extra' WHERE tconst='tt0003'")
        conn.commit()
        conn.close()

        with pytest.raises(rgp.ClassificationError, match="changed"):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

    def test_raw_file_identity_change_aborts(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        import os, time
        time.sleep(1.1)  # ensure mtime actually differs at 1s resolution
        _write_raw_titles(scratch.raw_dir, [
            ("tt0001", "Crime,Drama"), ("tt0002", "Sci-Fi,Comedy"),
            ("tt0003", "Action,Adventure,Thriller"),
        ])

        with pytest.raises(rgp.ClassificationError, match="changed"):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

    def test_injected_canonical_update_verification_failure_rolls_back(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        monkeypatch.setattr(
            rgp, "_verify_canonical_updates",
            lambda conn, repairable: (_ for _ in ()).throw(rgp.ClassificationError("injected")),
        )

        with pytest.raises(rgp.ClassificationError):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        genres = conn.execute("SELECT genres FROM titles WHERE tconst='tt0003'").fetchone()[0]
        conn.close()
        assert genres == "Action,Adventure,Thriller,War", "rollback must undo the UPDATE"

    def test_injected_effective_preservation_failure_rolls_back_everything(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        monkeypatch.setattr(
            rgp, "_verify_effective_preserved",
            lambda before, after, candidates: (_ for _ in ()).throw(rgp.ClassificationError("injected")),
        )

        with pytest.raises(rgp.ClassificationError):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        genres = dict(conn.execute("SELECT tconst, genres FROM titles").fetchall())
        conn.close()
        assert genres["tt0003"] == "Action,Adventure,Thriller,War", "full rollback, including genre_mapping/title_genres changes"

    def test_injected_genre_mapping_regeneration_failure_rolls_back_everything(self, scratch, monkeypatch):
        """R3-2B controller gate section 18: a failure during
        genre_mapping regeneration must roll back the canonical
        titles.genres UPDATE that already happened earlier in the same
        transaction, and must leave the OLD genre_mapping content
        intact (not partially regenerated)."""
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        old_mapping_count = conn.execute("SELECT COUNT(*) FROM genre_mapping").fetchone()[0]
        conn.close()

        import pipeline.enrich as enrich_module
        monkeypatch.setattr(
            enrich_module, "populate_genre_mapping",
            lambda conn: (_ for _ in ()).throw(RuntimeError("injected genre_mapping failure")),
        )

        with pytest.raises(RuntimeError, match="injected genre_mapping failure"):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        genres = conn.execute("SELECT genres FROM titles WHERE tconst='tt0003'").fetchone()[0]
        mapping_count = conn.execute("SELECT COUNT(*) FROM genre_mapping").fetchone()[0]
        conn.close()
        assert genres == "Action,Adventure,Thriller,War", "canonical UPDATE must roll back too"
        assert mapping_count == old_mapping_count, "genre_mapping must remain in its pre-repair state"

    def test_injected_title_genres_rebuild_failure_rolls_back_everything(self, scratch, monkeypatch):
        """A failure during the title_genres rebuild phase (which itself
        internally does a bulk canonical-facet INSERT followed by a
        provider-backed per-title resync) must roll back the canonical
        titles.genres UPDATE and leave the OLD title_genres content
        intact — not half-deleted, not partially rebuilt."""
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        # Seed a pre-existing title_genres row that must survive rollback.
        conn = sqlite3.connect(str(scratch.db_path))
        conn.execute("CREATE TABLE IF NOT EXISTS title_genres (tconst TEXT, genre TEXT, PRIMARY KEY(tconst,genre))")
        conn.execute("INSERT INTO title_genres VALUES ('tt0001', 'PreexistingMarker')")
        conn.commit()
        conn.close()

        monkeypatch.setattr(
            rgp, "rebuild_title_genres",
            lambda conn: (_ for _ in ()).throw(RuntimeError("injected rebuild failure")),
        )

        with pytest.raises(RuntimeError, match="injected rebuild failure"):
            rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        genres = conn.execute("SELECT genres FROM titles WHERE tconst='tt0003'").fetchone()[0]
        marker = conn.execute(
            "SELECT 1 FROM title_genres WHERE tconst='tt0001' AND genre='PreexistingMarker'"
        ).fetchone()
        conn.close()
        assert genres == "Action,Adventure,Thriller,War", "canonical UPDATE must roll back too"
        assert marker is not None, "pre-existing title_genres content must survive rollback"


class TestLifecycleLock:
    def _hold_shared(self, db_path, ready, release):
        with dl.shared_database_access(db_path):
            ready.set()
            release.wait(timeout=10)

    def test_apply_cannot_proceed_while_shared_holder_exists(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=self._hold_shared, args=(str(scratch.db_path), ready, release))
        holder.start()
        try:
            assert ready.wait(timeout=10)
            with pytest.raises(dl.DatabaseBusyError):
                rgp.apply_plan(plan, db_path=str(scratch.db_path))
        finally:
            release.set()
            holder.join(timeout=10)

        conn = sqlite3.connect(str(scratch.db_path))
        genres = conn.execute("SELECT genres FROM titles WHERE tconst='tt0003'").fetchone()[0]
        conn.close()
        assert genres == "Action,Adventure,Thriller,War", "no mutation when the lock cannot be acquired"

    def test_dry_run_does_not_require_exclusive_ownership(self, scratch, monkeypatch):
        _default_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=self._hold_shared, args=(str(scratch.db_path), ready, release))
        holder.start()
        try:
            assert ready.wait(timeout=10)
            conn = sqlite3.connect(str(scratch.db_path))
            plan = rgp.build_plan(conn)  # must not raise
            conn.close()
            assert len(plan.repairable) == 2
        finally:
            release.set()
            holder.join(timeout=10)


# ── R3-2B.1 hotfix: IMDb "\N" null-genre sentinel (production incident) ──

class TestImdbNullGenreSentinelParsing:
    """R3-2B.1: the R3-2C production apply failed because
    _stream_raw_genres_for_tconsts() preserved IMDb's raw "\\N" null
    sentinel as the literal 2-character string instead of converting it
    to None — unlike pipeline/build_database.py::read_tsv_gz(), which
    already does this conversion for every field. Confirmed live:
    tt31828554's raw genres field is literally "\\N"; the literal
    string then got written verbatim into titles.genres mid-transaction
    and broke rebuild_title_genres()'s json_each() transform ("\\N" is
    not a valid JSON escape)."""

    def test_stream_raw_genres_converts_null_sentinel_to_none(self, scratch):
        _write_raw_titles(scratch.raw_dir, [
            ("ttNull", None),          # writes literal \N per _write_raw_titles
            ("ttGenre", "Drama,Sci-Fi"),
        ])
        path = scratch.raw_dir / "title.basics.tsv.gz"

        result = rgp._stream_raw_genres_for_tconsts(path, {"ttNull", "ttGenre"})

        assert result["ttNull"] is None
        assert result["ttGenre"] == "Drama,Sci-Fi"

    def test_quote_none_tsv_semantics_unaffected(self, scratch):
        """The QUOTE_NONE reader convention itself is untouched by this
        fix — a literal double-quote in a genre-adjacent field must
        still be read as a plain character, not a CSV quote delimiter."""
        raw_dir = scratch.raw_dir
        raw_dir.mkdir(parents=True, exist_ok=True)
        path = raw_dir / "title.basics.tsv.gz"
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write("tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres\n")
            fh.write('ttQuote\tmovie\t"Weird" Title\t"Weird" Title\t0\t2000\t\\N\t100\tDrama\n')

        result = rgp._stream_raw_genres_for_tconsts(path, {"ttQuote"})
        assert result["ttQuote"] == "Drama"


def _offender_scenario(scratch):
    """Reproduces the exact R3-2C production offender: tt31828554 —
    raw IMDb genres literally "\\N" (no genre), current (contaminated)
    titles.genres entirely TMDB-derived, TMDB genres explaining every
    addition."""
    raw_rows = [("ttOffender", None)]  # \N in the raw file
    _write_raw_titles(scratch.raw_dir, raw_rows)
    _make_db(
        scratch.db_path,
        titles=[("ttOffender", "Comedy,Drama,Romance")],
        tmdb_genres={"ttOffender": ["Comedy", "Drama", "Romance"]},
    )


class TestOffenderPlanningRegression:
    def test_raw_genres_is_none_and_classification_correct(self, scratch, monkeypatch):
        _offender_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        assert plan.class_counts == {"ADDITIVE_NON_IMDB": 1}
        candidate = plan.candidates[0]
        assert candidate.tconst == "ttOffender"
        assert candidate.raw_genres is None
        assert candidate.current_genres == "Comedy,Drama,Romance"
        assert candidate.classification == "ADDITIVE_NON_IMDB"
        assert len(plan.repairable) == 1


class TestOffenderCanonicalUpdateRegression:
    def test_canonical_update_writes_sql_null_not_sentinel_string(self, scratch, monkeypatch):
        _offender_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        result = rgp.apply_plan(plan, db_path=str(scratch.db_path))
        assert result["repaired"] == 1

        conn = sqlite3.connect(str(scratch.db_path))
        row = conn.execute("SELECT genres FROM titles WHERE tconst='ttOffender'").fetchone()
        conn.close()
        assert row[0] is None, (
            f"expected SQL NULL, got {row[0]!r} (must not be the literal "
            "string '\\\\N' or empty string '')"
        )


class TestOffenderEndToEndScratchReproduction:
    """R3-2B.1 section 8 (mandatory): full build_plan -> apply_plan
    reproduction of the exact production failure shape, proving the fix
    resolves it end-to-end — canonical update, genre_mapping
    regeneration, full title_genres rebuild, and verification all
    succeed, and TMDB provenance is preserved in the effective layer
    even though canonical IMDb has no genres at all for this title."""

    def test_full_apply_succeeds_and_preserves_tmdb_provenance(self, scratch, monkeypatch):
        _offender_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))

        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()

        result = rgp.apply_plan(plan, db_path=str(scratch.db_path))  # must not raise
        assert result["repaired"] == 1

        conn = sqlite3.connect(str(scratch.db_path))
        conn.row_factory = sqlite3.Row

        genres_row = conn.execute("SELECT genres FROM titles WHERE tconst='ttOffender'").fetchone()
        assert genres_row["genres"] is None

        facets = sorted(
            r["genre"] for r in conn.execute(
                "SELECT genre FROM title_genres WHERE tconst='ttOffender'"
            ).fetchall()
        )
        assert facets == ["Comedy", "Drama", "Romance"], (
            "TMDB-derived effective facets must survive even though "
            "canonical IMDb genres is NULL for this title"
        )

        mapping_count = conn.execute("SELECT COUNT(*) FROM genre_mapping").fetchone()[0]
        assert mapping_count > 0
        conn.close()

    def test_second_dry_run_no_longer_repairable(self, scratch, monkeypatch):
        _offender_scenario(scratch)
        monkeypatch.setattr(rgp, "RAW_DIR", str(scratch.raw_dir))
        conn = sqlite3.connect(str(scratch.db_path))
        plan = rgp.build_plan(conn)
        conn.close()
        rgp.apply_plan(plan, db_path=str(scratch.db_path))

        conn = sqlite3.connect(str(scratch.db_path))
        plan2 = rgp.build_plan(conn)
        conn.close()

        assert plan2.class_counts == {"EXACT_RAW": 1}
        assert plan2.repairable == []

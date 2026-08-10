"""Tests for pipeline/build_database.py's rebuild-safety repair (Part 2
Repair R1): consistent SQLite snapshots, DB-authoritative watched state on
an existing database, pre-cutover validation, and the no-op fast path.

Regression coverage for two confirmed defects (Part 2C-2 audit):

1. A raw ``shutil.copy2`` of a WAL-mode database's main file can omit an
   already-committed, already-durable transaction that hasn't been
   checkpointed yet — reproduced directly in the audit by disabling
   auto-checkpoint, committing a row, and showing a fresh connection
   against the copy could not see it.
2. ``build_database()`` derived the rebuilt database's watched state
   entirely from the CSV, even when a perfectly good existing database
   with its own (possibly more current) watched state was being replaced
   — meaning a stale or malformed CSV could silently overwrite real
   watched history on ``--force``.

These tests exercise the real end-to-end pipeline (tiny raw IMDb TSV
fixtures, real SQLite databases) rather than mocking the loaders, so they
prove the actual code path, not just the helper functions in isolation.
"""

from __future__ import annotations

import gzip
import os
import sqlite3
from unittest import mock

import pytest

import pipeline.build_database as build_database
import db_lifecycle as dl


def _write_tsv_gz(path, header: str, rows: list[str]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(header + "\n")
        for row in rows:
            fh.write(row + "\n")


def _write_minimal_raw_datasets(raw_dir, tconsts: list[str]) -> None:
    """Write tiny, valid raw IMDb TSVs covering *tconsts* — enough for a
    real (if minuscule) build_database() run to succeed end-to-end."""
    raw_dir.mkdir(parents=True, exist_ok=True)

    _write_tsv_gz(
        raw_dir / "title.basics.tsv.gz",
        "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
        [f"{tc}\tmovie\tTitle {tc}\tTitle {tc}\t0\t2020\t\\N\t100\tDrama" for tc in tconsts],
    )
    _write_tsv_gz(
        raw_dir / "name.basics.tsv.gz",
        "nconst\tprimaryName\tbirthYear\tdeathYear\tprimaryProfession\tknownForTitles",
        [f"nm0000001\tTest Person\t1950\t\\N\tactor\t{tconsts[0]}"],
    )
    _write_tsv_gz(
        raw_dir / "title.principals.tsv.gz",
        "tconst\tordering\tnconst\tcategory\tjob\tcharacters",
        [f"{tc}\t1\tnm0000001\tactor\t\\N\t[\"Self\"]" for tc in tconsts],
    )
    _write_tsv_gz(
        raw_dir / "title.crew.tsv.gz",
        "tconst\tdirectors\twriters",
        [f"{tc}\tnm0000001\t\\N" for tc in tconsts],
    )
    _write_tsv_gz(
        raw_dir / "title.ratings.tsv.gz",
        "tconst\taverageRating\tnumVotes",
        [f"{tc}\t7.5\t1000" for tc in tconsts],
    )
    _write_tsv_gz(
        raw_dir / "title.akas.tsv.gz",
        "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle",
        [f"{tc}\t1\tTitle {tc}\tUS\ten\t\\N\t\\N\t1" for tc in tconsts],
    )


def _write_csv(path, tconsts: list[str]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Position,Const\n")
        for i, tc in enumerate(tconsts, 1):
            fh.write(f"{i},{tc}\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fully isolated build_database.py environment: its own DB_PATH,
    RAW_DIR, and CSV path, none of which touch the real project data."""
    db_path = tmp_path / "film_completion.db"
    raw_dir = tmp_path / "raw"
    csv_path = tmp_path / "user_ratings.csv"

    monkeypatch.setattr(build_database, "DB_PATH", str(db_path))
    monkeypatch.setattr(build_database, "RAW_DIR", str(raw_dir))

    class Env:
        pass

    e = Env()
    e.db_path = str(db_path)
    e.raw_dir = raw_dir
    e.csv_path = str(csv_path)
    return e


def _watched_set(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT tconst FROM titles WHERE isWatched=1")}
    finally:
        conn.close()


class TestConsistentSnapshot:
    def test_a_snapshot_includes_wal_resident_commit(self, env, tmp_path):
        """This is the WAL-copy-consistency reproduction from the audit,
        now as a regression test: it must fail against the old
        shutil.copy2 behavior and pass against the new backup-API one."""
        conn = sqlite3.connect(env.db_path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, isWatched INTEGER DEFAULT 0)")
        conn.execute("PRAGMA wal_autocheckpoint = 0")  # keep the write WAL-resident, deterministically
        conn.execute("INSERT INTO titles VALUES ('tt0001', 1)")
        conn.commit()

        dest_path = str(tmp_path / "snapshot.db")
        build_database._sqlite_backup(env.db_path, dest_path)
        conn.close()

        check = sqlite3.connect(dest_path)
        row = check.execute("SELECT isWatched FROM titles WHERE tconst='tt0001'").fetchone()
        check.close()
        assert row is not None, (
            "committed WAL-resident row is missing from the snapshot — "
            "this is exactly the shutil.copy2 defect the backup API replaces"
        )
        assert row[0] == 1


class TestExactStateEquality:
    """The validation gate must catch BOTH a lost watched/tagged/noted
    title AND an unexpected extra one — pure existence-checking (does the
    referenced tconst still exist in titles) misses the second direction
    entirely. These call _validate_user_state_preserved directly with a
    crafted workspace, since no normal build_database() code path can
    itself produce an "extra" entry (isWatched is only ever set from
    membership in the exact captured watched set) — the point is to prove
    the *guard* would catch it if something ever did, not to reproduce a
    bug that exists today.
    """

    def test_extra_watched_title_is_caught(self, tmp_path):
        conn = sqlite3.connect(str(tmp_path / "workspace.db"))
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, isWatched INTEGER)")
        conn.executemany(
            "INSERT INTO titles VALUES (?, ?)",
            [("ttA", 1), ("ttB", 1), ("ttC", 1)],  # ttC is NOT in pre_watched below
        )
        pre_watched = {"ttA", "ttB"}

        with pytest.raises(build_database.CanonicalRebuildAborted) as excinfo:
            build_database._validate_user_state_preserved(conn, pre_watched, [], [])
        conn.close()

        assert "ttC" in str(excinfo.value) or "unexpected" in str(excinfo.value)

    def test_extra_tag_is_caught(self, tmp_path):
        conn = sqlite3.connect(str(tmp_path / "workspace.db"))
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, isWatched INTEGER)")
        conn.execute("CREATE TABLE user_tags (tconst TEXT, tag TEXT)")
        conn.execute("INSERT INTO user_tags VALUES ('ttA', 'favorite')")
        conn.execute("INSERT INTO user_tags VALUES ('ttA', 'unexpected-tag')")
        pre_tags = [("ttA", "favorite")]

        with pytest.raises(build_database.CanonicalRebuildAborted):
            build_database._validate_user_state_preserved(conn, set(), pre_tags, [])
        conn.close()

    def test_existence_only_check_would_have_missed_this(self, tmp_path):
        """Documents exactly why the stricter check matters: an
        existence-only guard (is every pre_watched tconst still present in
        titles?) passes on this exact fixture, even though an unexpected
        extra watched title exists — proving the two invariants really
        are different, not just a stylistic preference."""
        conn = sqlite3.connect(str(tmp_path / "workspace.db"))
        conn.execute("CREATE TABLE titles (tconst TEXT PRIMARY KEY, isWatched INTEGER)")
        conn.executemany(
            "INSERT INTO titles VALUES (?, ?)", [("ttA", 1), ("ttB", 1), ("ttC", 1)]
        )
        pre_watched = {"ttA", "ttB"}

        existing = {r[0] for r in conn.execute("SELECT tconst FROM titles")}
        existence_only_missing = pre_watched - existing
        assert not existence_only_missing, (
            "existence-only check finds nothing wrong here — that's the gap"
        )

        with pytest.raises(build_database.CanonicalRebuildAborted):
            build_database._validate_user_state_preserved(conn, pre_watched, [], [])
        conn.close()


class TestWatchedStateAuthority:
    def test_d_existing_db_authority_ignores_stale_csv(self, env):
        """Existing DB watched = {A, B}; CSV watched = {A} only. The
        rebuilt database must end up with {A, B}, not {A} — the existing
        DB, not the CSV, is authoritative once a real database exists."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])

        # First build: genuinely first-ever, CSV seeds watched state.
        _write_csv(env.csv_path, ["ttA", "ttB"])
        build_database.build_database(env.csv_path, force=False)
        assert _watched_set(env.db_path) == {"ttA", "ttB"}

        # Now the CSV goes stale/wrong (only knows about A), but the
        # existing DB still correctly has both A and B watched.
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=True)

        assert _watched_set(env.db_path) == {"ttA", "ttB"}, (
            "existing-DB watched state must be the rebuild authority, "
            "not a stale CSV"
        )

    def test_e_first_ever_db_still_uses_csv(self, env):
        """No existing DB/user state at all: CSV legitimately seeds the
        initial watched set, exactly as before this repair."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA", "ttB"])

        build_database.build_database(env.csv_path, force=False)

        assert _watched_set(env.db_path) == {"ttA", "ttB"}

    def test_existing_db_rebuild_succeeds_even_if_csv_is_missing(self, env):
        """Once a real database exists, its own watched state is the
        authority — the CSV should not even be read for that rebuild, so
        a missing CSV file must not block it (this would have been fatal
        under the old CSV-derived-every-time behavior)."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA", "ttB"])
        build_database.build_database(env.csv_path, force=False)
        assert _watched_set(env.db_path) == {"ttA", "ttB"}

        os.remove(env.csv_path)
        assert not os.path.exists(env.csv_path)

        build_database.build_database(env.csv_path, force=True)  # must not raise

        assert _watched_set(env.db_path) == {"ttA", "ttB"}

    def test_db_file_exists_but_no_titles_table_is_treated_as_first_build(self, env):
        """A DB_PATH file can exist without a usable Film Completion schema
        yet (e.g. an empty file, or a database some other tool touched).
        That must be treated as 'no authoritative watched state' — same as
        no file at all — and fall back to the CSV, not crash or silently
        invent an empty watched set from a table that doesn't exist."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA"])
        _write_csv(env.csv_path, ["ttA"])

        conn = sqlite3.connect(env.db_path)
        conn.execute("CREATE TABLE some_other_table (x INTEGER)")
        conn.commit()
        conn.close()

        build_database.build_database(env.csv_path, force=False)

        assert _watched_set(env.db_path) == {"ttA"}

    def test_existing_titles_table_but_zero_rows_is_treated_as_first_build(self, env):
        _write_minimal_raw_datasets(env.raw_dir, ["ttA"])
        _write_csv(env.csv_path, ["ttA"])

        conn = sqlite3.connect(env.db_path)
        build_database.create_schema(conn)  # titles table exists, 0 rows
        conn.commit()
        conn.close()
        assert build_database._table_count(sqlite3.connect(env.db_path), "titles") == 0

        build_database.build_database(env.csv_path, force=False)

        assert _watched_set(env.db_path) == {"ttA"}


class TestResumablePartialBuild:
    def test_resume_loads_only_missing_tables_and_preserves_user_state(self, env):
        """A previously interrupted non-force build can leave some
        canonical tables populated and others empty. Resuming must load
        only the missing ones (existing behavior, unchanged by R1) while
        still preserving watched state, tags, and notes captured from the
        partially-built existing database — not just from a fully-built
        one."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=False)
        assert _watched_set(env.db_path) == {"ttA"}

        # Simulate an interrupted prior run: titles/persons made it,
        # principals/crew/ratings/title_akas did not.
        conn = sqlite3.connect(env.db_path)
        conn.execute("DELETE FROM principals")
        conn.execute("DELETE FROM crew")
        conn.execute("DELETE FROM ratings")
        conn.execute("DELETE FROM title_akas")
        conn.execute("""
            CREATE TABLE user_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, tag TEXT NOT NULL, UNIQUE(tconst, tag)
            )
        """)
        conn.execute("INSERT INTO user_tags (tconst, tag) VALUES ('ttA', 'favorite')")
        conn.commit()
        for t in ("principals", "crew", "ratings", "title_akas"):
            assert build_database._table_count(conn, t) == 0
        conn.close()

        build_database.build_database(env.csv_path, force=False)

        conn = sqlite3.connect(env.db_path)
        for t in ("titles", "persons", "principals", "crew", "ratings", "title_akas"):
            assert build_database._table_count(conn, t) > 0, f"{t} was not resumed"
        tags = conn.execute("SELECT tconst, tag FROM user_tags").fetchall()
        conn.close()

        assert _watched_set(env.db_path) == {"ttA"}, (
            "watched state must survive a resumable partial build, not "
            "just a fully-populated one"
        )
        assert tags == [("ttA", "favorite")]


class TestCutoverValidation:
    def test_f_missing_watched_title_aborts_cutover(self, env):
        """Existing DB has {A, B} watched. A newer 'canonical' snapshot
        only contains A. The rebuild must abort, leave the original DB
        untouched, and both A and B must still be watched in it."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA", "ttB"])
        build_database.build_database(env.csv_path, force=False)
        assert _watched_set(env.db_path) == {"ttA", "ttB"}

        # Simulate a newer IMDb snapshot that dropped title B entirely.
        _write_minimal_raw_datasets(env.raw_dir, ["ttA"])

        with pytest.raises(build_database.CanonicalRebuildAborted) as excinfo:
            build_database.build_database(env.csv_path, force=True)

        assert "ttB" in str(excinfo.value) or "1" in str(excinfo.value)

        # The original live DB must be untouched — both still watched.
        assert _watched_set(env.db_path) == {"ttA", "ttB"}

    def test_g_tags_and_notes_preserved_exactly(self, env):
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=False)

        conn = sqlite3.connect(env.db_path)
        conn.execute("""
            CREATE TABLE user_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tconst TEXT NOT NULL, tag TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now')), UNIQUE(tconst, tag)
            )
        """)
        conn.execute("""
            CREATE TABLE user_notes (
                tconst TEXT PRIMARY KEY, note TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("INSERT INTO user_tags (tconst, tag) VALUES ('ttA', 'favorite')")
        conn.execute("INSERT INTO user_tags (tconst, tag) VALUES ('ttB', 'rewatch')")
        conn.execute("INSERT INTO user_notes (tconst, note) VALUES ('ttA', 'Great film')")
        conn.commit()
        pre_tags = sorted(conn.execute("SELECT tconst, tag FROM user_tags").fetchall())
        pre_notes = sorted(conn.execute("SELECT tconst, note FROM user_notes").fetchall())
        conn.close()

        build_database.build_database(env.csv_path, force=True)

        conn = sqlite3.connect(env.db_path)
        post_tags = sorted(conn.execute("SELECT tconst, tag FROM user_tags").fetchall())
        post_notes = sorted(conn.execute("SELECT tconst, note FROM user_notes").fetchall())
        conn.close()

        assert post_tags == pre_tags
        assert post_notes == pre_notes


class TestNoOpFastPath:
    def test_h_noop_nonforce_run_does_not_replace_db(self, env):
        _write_minimal_raw_datasets(env.raw_dir, ["ttA"])
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=False)

        with mock.patch.object(
            build_database, "_sqlite_backup", wraps=build_database._sqlite_backup
        ) as backup_spy, mock.patch("os.replace", wraps=__import__("os").replace) as replace_spy:
            build_database.build_database(env.csv_path, force=False)

        backup_spy.assert_not_called()
        replace_spy.assert_not_called()

    def test_force_run_does_use_the_snapshot_and_swap_path(self, env):
        """Sanity check that the no-op optimization is specific to the
        no-op case — a --force run still goes through the real path."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA"])
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=False)

        with mock.patch.object(
            build_database, "_sqlite_backup", wraps=build_database._sqlite_backup
        ) as backup_spy:
            build_database.build_database(env.csv_path, force=True)

        backup_spy.assert_called_once()


class TestLockIntegration:
    def test_rebuild_fails_fast_if_shared_lock_already_held(self, env):
        _write_minimal_raw_datasets(env.raw_dir, ["ttA"])
        _write_csv(env.csv_path, ["ttA"])

        with dl.shared_database_access(env.db_path):
            with pytest.raises(dl.DatabaseBusyError):
                build_database.build_database(env.csv_path, force=False)


class TestOptionalUserStateTablesAbsent:
    def test_force_rebuild_succeeds_when_user_tags_and_notes_tables_do_not_exist(self, env):
        """An older/simpler existing database may predate the user_tags
        and user_notes tables entirely (they're created by a later
        migration, not by build_database.py itself). Capturing and
        validating user state must treat them as empty, not crash."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA", "ttB"])
        build_database.build_database(env.csv_path, force=False)

        conn = sqlite3.connect(env.db_path)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("SELECT * FROM user_tags")
        conn.close()

        build_database.build_database(env.csv_path, force=True)  # must not raise

        assert _watched_set(env.db_path) == {"ttA", "ttB"}


def _assert_title_genres_index_contract(db_path: str) -> None:
    """Exact physical contract, not just presence: idx_title_genres_genre
    must be an index on (genre) specifically, and there must be a
    PK-backed autoindex on (tconst, genre) specifically — a wrongly
    defined index (wrong column, wrong order) would satisfy a
    name-only presence check but not this one."""
    conn = sqlite3.connect(db_path)
    try:
        indexes = {row[1]: row for row in conn.execute("PRAGMA index_list(title_genres)")}

        assert "idx_title_genres_genre" in indexes

        genre_cols = [
            row[2] for row in conn.execute("PRAGMA index_info(idx_title_genres_genre)")
        ]
        assert genre_cols == ["genre"]

        # Locate the PK-backed autoindex by its actual indexed columns
        # rather than assuming SQLite's generated name.
        autoindexes = [name for name in indexes if "autoindex" in name]
        assert autoindexes, "expected a PK-backed autoindex on title_genres"

        pk_matches = [
            name for name in autoindexes
            if [row[2] for row in conn.execute(f"PRAGMA index_info({name})")]
            == ["tconst", "genre"]
        ]
        assert pk_matches, (
            "title_genres must have a PK-backed index on (tconst, genre); "
            f"found autoindexes {autoindexes}"
        )
    finally:
        conn.close()


class TestTitleGenresIndexContractAcrossRealBuildLifecycle:
    """R3-2B final compliance gate section 6: prove the REAL
    pipeline/build_database.py entrypoints leave title_genres with its
    full physical contract (PK/autoindex on (tconst, genre) AND
    idx_title_genres_genre on (genre) specifically) — not just that the
    underlying genre_facets helper does so in isolation."""

    def test_first_ever_build_creates_full_index_contract(self, env):
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA"])

        build_database.build_database(env.csv_path, force=False)

        _assert_title_genres_index_contract(env.db_path)

    def test_force_rebuild_recreates_full_index_contract(self, env):
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=False)
        _assert_title_genres_index_contract(env.db_path)

        build_database.build_database(env.csv_path, force=True)

        _assert_title_genres_index_contract(env.db_path)

    def test_resumable_partial_build_restores_missing_title_genres_and_index(self, env):
        """Same interrupted-build shape as
        TestResumablePartialBuild::test_resume_loads_only_missing_tables
        (principals/crew/ratings/title_akas empty, forcing the non-force
        resume path to actually run the load loop instead of hitting the
        all-populated no-op fast path) — plus title_genres itself
        dropped entirely, simulating a prior interruption that never
        reached the genre-rebuild step at all. A plain non-force resume
        must restore both the table and its full index contract."""
        _write_minimal_raw_datasets(env.raw_dir, ["ttA", "ttB"])
        _write_csv(env.csv_path, ["ttA"])
        build_database.build_database(env.csv_path, force=False)
        _assert_title_genres_index_contract(env.db_path)

        conn = sqlite3.connect(env.db_path)
        conn.execute("DELETE FROM principals")
        conn.execute("DELETE FROM crew")
        conn.execute("DELETE FROM ratings")
        conn.execute("DELETE FROM title_akas")
        conn.execute("DROP TABLE title_genres")
        conn.commit()
        for t in ("principals", "crew", "ratings", "title_akas"):
            assert build_database._table_count(conn, t) == 0
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "title_genres" not in tables
        conn.close()

        build_database.build_database(env.csv_path, force=False)

        conn = sqlite3.connect(env.db_path)
        for t in ("titles", "persons", "principals", "crew", "ratings", "title_akas"):
            assert build_database._table_count(conn, t) > 0, f"{t} was not resumed"
        conn.close()

        _assert_title_genres_index_contract(env.db_path)

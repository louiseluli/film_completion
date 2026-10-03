"""import_candidate_titles must behave exactly like the watched-cohort
importer for core.* data, while adding ZERO personal.watch_sessions
rows -- the one new invariant checkpoint A2 depends on (a freshly
imported candidate must remain Unwatched-eligible immediately)."""
from __future__ import annotations

import gzip
import os

import pytest

from pipeline.postgres.import_imdb_candidates import import_candidate_titles
from tests.conftest import requires_pg

CANDIDATE_TCONST = "tt8800001"


def _write_tsv_gz(path: str, header: list[str], rows: list[list[str]]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("\t".join(header) + "\n")
        for row in rows:
            f.write("\t".join(row) + "\n")


@pytest.fixture
def tiny_snapshot_dir(tmp_path):
    d = tmp_path / "snapshot"
    d.mkdir()
    _write_tsv_gz(
        str(d / "title.basics.tsv.gz"),
        ["tconst", "titleType", "primaryTitle", "originalTitle", "isAdult", "startYear", "endYear", "runtimeMinutes", "genres"],
        [[CANDIDATE_TCONST, "movie", "Candidate Film One", "Candidate Film One", "0", "1937", r"\N", "88", "Comedy,Romance"]],
    )
    _write_tsv_gz(
        str(d / "title.ratings.tsv.gz"),
        ["tconst", "averageRating", "numVotes"],
        [[CANDIDATE_TCONST, "7.1", "4321"]],
    )
    _write_tsv_gz(
        str(d / "title.akas.tsv.gz"),
        ["titleId", "ordering", "title", "region", "language", "types", "attributes", "isOriginalTitle"],
        [[CANDIDATE_TCONST, "1", "Candidate Film One", "US", r"\N", r"\N", r"\N", "1"]],
    )
    _write_tsv_gz(
        str(d / "title.crew.tsv.gz"),
        ["tconst", "directors", "writers"],
        [[CANDIDATE_TCONST, "nm8800001", r"\N"]],
    )
    _write_tsv_gz(
        str(d / "title.principals.tsv.gz"),
        ["tconst", "ordering", "nconst", "category", "job", "characters"],
        [[CANDIDATE_TCONST, "1", "nm8800002", "actress", r"\N", r"\N"]],
    )
    _write_tsv_gz(
        str(d / "name.basics.tsv.gz"),
        ["nconst", "primaryName", "birthYear", "deathYear", "primaryProfession", "knownForTitles"],
        [
            ["nm8800001", "Fixture Director", r"\N", r"\N", "director", CANDIDATE_TCONST],
            ["nm8800002", "Fixture Actress", r"\N", r"\N", "actress", CANDIDATE_TCONST],
        ],
    )
    return str(d)


@requires_pg
class TestImportCandidateTitles:
    def _cleanup(self, cur):
        cur.execute("DELETE FROM core.title_principal_characters WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.title_principals WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.title_crew_members WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.title_akas WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.ratings WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.person_known_for_titles WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.titles WHERE tconst=%s", (CANDIDATE_TCONST,))
        cur.execute("DELETE FROM core.person_professions WHERE nconst IN ('nm8800001','nm8800002')")
        cur.execute("DELETE FROM core.persons WHERE nconst IN ('nm8800001','nm8800002')")
        cur.connection.commit()

    def test_imports_title_without_touching_watch_sessions(self, pg_conn, tiny_snapshot_dir):
        cur = pg_conn.cursor()
        self._cleanup(cur)
        cur.execute("SELECT COUNT(*) FROM personal.watch_sessions")
        sessions_before = cur.fetchone()[0]
        try:
            report = import_candidate_titles(
                pg_conn, tiny_snapshot_dir, "test-candidate-snapshot", [CANDIDATE_TCONST], "2026-09-17T00:00:00Z",
            )
            assert report.tconsts_found_in_basics == 1

            cur.execute(
                "SELECT primary_title, start_year, title_type FROM core.titles WHERE tconst=%s", (CANDIDATE_TCONST,),
            )
            row = cur.fetchone()
            assert row == ("Candidate Film One", 1937, "movie")

            cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst=%s ORDER BY genre", (CANDIDATE_TCONST,))
            assert [r[0] for r in cur.fetchall()] == ["Comedy", "Romance"]

            cur.execute(
                "SELECT nconst, role FROM core.title_crew_members WHERE tconst=%s", (CANDIDATE_TCONST,),
            )
            assert cur.fetchall() == [("nm8800001", "director")]

            cur.execute("SELECT COUNT(*) FROM personal.watch_sessions")
            sessions_after = cur.fetchone()[0]
            assert sessions_after == sessions_before, "candidate import must add zero watch-ledger rows"
        finally:
            self._cleanup(cur)

    def test_existing_watched_cohort_rows_untouched(self, pg_conn, tiny_snapshot_dir):
        cur = pg_conn.cursor()
        self._cleanup(cur)
        cur.execute("SELECT primary_title FROM core.titles WHERE tconst='tt9000001'")
        before = cur.fetchone()
        try:
            import_candidate_titles(
                pg_conn, tiny_snapshot_dir, "test-candidate-snapshot", [CANDIDATE_TCONST], "2026-09-17T00:00:00Z",
            )
            cur.execute("SELECT primary_title FROM core.titles WHERE tconst='tt9000001'")
            after = cur.fetchone()
            assert before == after
        finally:
            self._cleanup(cur)

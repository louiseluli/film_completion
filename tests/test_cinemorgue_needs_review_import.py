import gzip

import pytest

from pipeline.postgres.cinemorgue_person_import import import_and_confirm_needs_review_persons
from tests.conftest import requires_pg


def _write_name_basics(tmp_path, rows):
    path = tmp_path / "name.basics.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("nconst\tprimaryName\tbirthYear\tdeathYear\tprimaryProfession\tknownForTitles\n")
        for row in rows:
            f.write("\t".join(row) + "\n")
    return str(path)


@requires_pg
class TestImportAndConfirmNeedsReviewPersons:
    def _make_person_page(self, cur, snapshot_id, page_title, wikitext):
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, %s, 'person', 0, %s, 'x') RETURNING id",
            (snapshot_id, page_title, page_title, wikitext),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.person_matches (source_page_id, nconst, match_status, match_method, "
            "confidence, evidence) VALUES (%s, NULL, 'needs_review', 'embedded_imdb_link', NULL, "
            "'placeholder evidence') RETURNING id",
            (page_id,),
        )
        match_id = cur.fetchone()[0]
        return page_id, match_id

    def _cleanup(self, cur, snapshot_id, nconst):
        cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst=%s", (nconst,))
        cur.execute("DELETE FROM core.person_professions WHERE nconst=%s", (nconst,))
        cur.execute("DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                    "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
        cur.execute("DELETE FROM core.persons WHERE nconst=%s", (nconst,))
        cur.connection.commit()

    def test_valid_nconst_in_name_basics_is_imported_and_confirmed(self, pg_conn, tmp_path):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-needs-review-valid"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        page_id, match_id = self._make_person_page(
            cur, snapshot_id, "John Fixture Needs Review",
            "[http://imdb.com/name/nm9999910/ John Fixture Needs Review] (1910 - 1983)",
        )
        pg_conn.commit()
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999910", "John Fixture Needs Review", "1910", "1983", "actor", "tt0000001"),
        ])
        try:
            report = import_and_confirm_needs_review_persons(
                pg_conn, name_basics_path, "pytest-name-basics-nr", [page_id],
            )
            assert report.imported_and_confirmed == 1
            assert report.nconst_not_in_name_basics == 0

            cur.execute("SELECT primary_name, birth_year, death_year FROM core.persons WHERE nconst='nm9999910'")
            assert cur.fetchone() == ("John Fixture Needs Review", 1910, 1983)

            cur.execute(
                "SELECT nconst, match_status, review_status FROM cinemorgue.person_matches WHERE id=%s", (match_id,),
            )
            assert cur.fetchone() == ("nm9999910", "matched", "confirmed")
        finally:
            self._cleanup(cur, snapshot_id, "nm9999910")

    def test_nconst_not_in_name_basics_stays_unresolved(self, pg_conn, tmp_path):
        # The page claims an nconst that simply doesn't exist anywhere
        # in the pinned IMDb catalog -- a bad/stale link, not a person
        # we just haven't imported yet. Must never be guessed at.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-needs-review-invalid"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        page_id, match_id = self._make_person_page(
            cur, snapshot_id, "Nobody Fixture At All",
            "[http://imdb.com/name/nm9999999/ Nobody Fixture At All]",
        )
        pg_conn.commit()
        name_basics_path = _write_name_basics(tmp_path, [])
        try:
            report = import_and_confirm_needs_review_persons(
                pg_conn, name_basics_path, "pytest-name-basics-nr2", [page_id],
            )
            assert report.imported_and_confirmed == 0
            assert report.nconst_not_in_name_basics == 1

            cur.execute("SELECT 1 FROM core.persons WHERE nconst='nm9999999'")
            assert cur.fetchone() is None
            cur.execute("SELECT match_status, review_status FROM cinemorgue.person_matches WHERE id=%s", (match_id,))
            assert cur.fetchone() == ("needs_review", "unreviewed")
        finally:
            self._cleanup(cur, snapshot_id, "nm9999999")

    def test_birth_year_conflict_stays_unresolved(self, pg_conn, tmp_path):
        # Same guard resolve_person_page already applies when the
        # nconst IS already in core.persons -- must also apply here,
        # since this is the same kind of wrong-link risk (e.g. the
        # real "Brian Sites" page linking to the wrong nm-id).
        cur = pg_conn.cursor()
        snapshot_id = "pytest-needs-review-birthyear"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        page_id, match_id = self._make_person_page(
            cur, snapshot_id, "Mismatched Fixture Year",
            "[http://imdb.com/name/nm9999911/ Mismatched Fixture Year] (1983 - )",
        )
        pg_conn.commit()
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999911", "Mismatched Fixture Year", "1961", "\\N", "actor", "tt0000001"),
        ])
        try:
            report = import_and_confirm_needs_review_persons(
                pg_conn, name_basics_path, "pytest-name-basics-nr3", [page_id],
            )
            assert report.imported_and_confirmed == 0
            assert report.birth_year_incompatible == 1
            cur.execute("SELECT 1 FROM core.persons WHERE nconst='nm9999911'")
            assert cur.fetchone() is None
        finally:
            self._cleanup(cur, snapshot_id, "nm9999911")

    def test_scoped_to_explicit_page_ids_only(self, pg_conn, tmp_path):
        # A needs_review page that exists but is NOT in the passed
        # source_page_ids list must be left untouched -- this is the
        # whole point of a bounded batch, never an unscoped sweep.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-needs-review-scoped"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        _page_id, match_id = self._make_person_page(
            cur, snapshot_id, "Out Of Scope Fixture",
            "[http://imdb.com/name/nm9999912/ Out Of Scope Fixture] (1950 - )",
        )
        pg_conn.commit()
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999912", "Out Of Scope Fixture", "1950", "\\N", "actor", "tt0000001"),
        ])
        try:
            report = import_and_confirm_needs_review_persons(
                pg_conn, name_basics_path, "pytest-name-basics-nr4", [],  # empty scope
            )
            assert report.pages_checked == 0
            cur.execute("SELECT match_status FROM cinemorgue.person_matches WHERE id=%s", (match_id,))
            assert cur.fetchone() == ("needs_review",)
        finally:
            self._cleanup(cur, snapshot_id, "nm9999912")

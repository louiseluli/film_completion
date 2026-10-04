import gzip

import pytest

from pipeline.postgres.cinemorgue_person_import import import_persons_from_cinemorgue_evidence
from tests.conftest import requires_pg


def _write_name_basics(tmp_path, rows):
    path = tmp_path / "name.basics.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("nconst\tprimaryName\tbirthYear\tdeathYear\tprimaryProfession\tknownForTitles\n")
        for row in rows:
            f.write("\t".join(row) + "\n")
    return str(path)


@requires_pg
class TestImportPersonsFromCinemorgueEvidence:
    def test_unique_known_for_titles_hit_imports_a_new_person(self, pg_conn, tmp_path):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        snapshot_id = "pytest-person-import"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Definitely Fixture Person Xyz', 'Some Role')", (page_id,),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999901", "Definitely Fixture Person Xyz", "1950", "\\N", "actor", tconst),
        ])
        try:
            report = import_persons_from_cinemorgue_evidence(pg_conn, name_basics_path, "pytest-name-basics", snapshot_id)
            assert report.unique_knownfor_matches == 1
            assert report.new_persons_imported == 1

            cur.execute("SELECT primary_name, birth_year FROM core.persons WHERE nconst='nm9999901'")
            assert cur.fetchone() == ("Definitely Fixture Person Xyz", 1950)

            cur.execute(
                "SELECT candidate_nconst, evidence_type, resolved FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name='Definitely Fixture Person Xyz' AND tconst=%s", (tconst,),
            )
            assert cur.fetchone() == ("nm9999901", "unique_knownfor_match", True)
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name='Definitely Fixture Person Xyz'",
            )
            cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst='nm9999901'")
            cur.execute("DELETE FROM core.person_professions WHERE nconst='nm9999901'")
            cur.execute("DELETE FROM core.persons WHERE nconst='nm9999901'")
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

    def test_no_name_candidate_at_all_is_distinguished_from_no_knownfor_match(self, pg_conn, tmp_path):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        snapshot_id = "pytest-person-import-absent"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title 2', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title 2', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Nobody In Imdb At All Xyz', 'Extra')", (page_id,),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [])  # empty catalog -- nobody found
        try:
            report = import_persons_from_cinemorgue_evidence(pg_conn, name_basics_path, "pytest-name-basics-2", snapshot_id)
            assert report.new_persons_imported == 0

            cur.execute(
                "SELECT evidence_type, resolved FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name='Nobody In Imdb At All Xyz' AND tconst=%s", (tconst,),
            )
            assert cur.fetchone() == ("no_name_candidate_in_name_basics", False)
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name='Nobody In Imdb At All Xyz'",
            )
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

    def test_name_candidates_exist_but_none_known_for_this_title(self, pg_conn, tmp_path):
        # The distinction this migration exists for: a name.basics
        # candidate exists (so this person is NOT absent from IMDb),
        # but their own knownForTitles doesn't happen to include this
        # specific tconst -- knownForTitles is only a few most-notable
        # credits, not a full filmography, so this must never be
        # reported as "not found in IMDb".
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        other_tconst = "tt0000001"   # any tconst NOT equal to the fixture's own
        snapshot_id = "pytest-person-import-withoutmatch"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title 3', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title 3', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Known For Something Else Xyz', 'Extra')", (page_id,),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999903", "Known For Something Else Xyz", "1960", "\\N", "actor", other_tconst),
        ])
        try:
            report = import_persons_from_cinemorgue_evidence(pg_conn, name_basics_path, "pytest-name-basics-3", snapshot_id)
            assert report.new_persons_imported == 0

            cur.execute(
                "SELECT evidence_type, resolved FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name='Known For Something Else Xyz' AND tconst=%s", (tconst,),
            )
            assert cur.fetchone() == ("name_candidates_without_knownfor_match", False)
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name='Known For Something Else Xyz'",
            )
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

    def test_provenance_is_recorded_once_and_only_confirmed_thereafter(self, pg_conn, tmp_path):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        snapshot_id = "pytest-person-import-provenance"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title 4', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title 4', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Definitely Fixture Provenance Xyz', 'Some Role')", (page_id,),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999904", "Definitely Fixture Provenance Xyz", "1950", "\\N", "actor", tconst),
        ])
        try:
            import_persons_from_cinemorgue_evidence(pg_conn, name_basics_path, "pytest-name-basics-4", snapshot_id)
            cur.execute(
                "SELECT evidence_tconst, evidence_mentioned_name, first_imported_at "
                "FROM cinemorgue.person_import_provenance WHERE nconst='nm9999904'",
            )
            first_row = cur.fetchone()
            assert first_row == (tconst, "Definitely Fixture Provenance Xyz", first_row[2])
            first_imported_at = first_row[2]

            # rerunning must confirm, not re-import -- first_imported_at never changes
            import_persons_from_cinemorgue_evidence(pg_conn, name_basics_path, "pytest-name-basics-4", snapshot_id)
            cur.execute(
                "SELECT first_imported_at, last_confirmed_at FROM cinemorgue.person_import_provenance "
                "WHERE nconst='nm9999904'",
            )
            second_row = cur.fetchone()
            assert second_row[0] == first_imported_at
        finally:
            cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst='nm9999904'")
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name='Definitely Fixture Provenance Xyz'",
            )
            cur.execute("DELETE FROM core.person_professions WHERE nconst='nm9999904'")
            cur.execute("DELETE FROM core.persons WHERE nconst='nm9999904'")
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

    def test_accent_case_and_whitespace_differences_still_match(self, pg_conn, tmp_path):
        # Cinemorgue's mentioned_name and name.basics' primaryName can
        # differ only in accents, case, or whitespace (e.g. a wiki
        # editor typing an unaccented ASCII approximation of a name
        # that name.basics stores accented). An exact-string match
        # would wrongly report this as no_name_candidate_in_name_basics
        # -- softened per W2's correction #2 -- even though the person
        # is right there under a cosmetically different spelling.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        snapshot_id = "pytest-person-import-normalized"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title 5', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title 5', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'renee fixture xyz', 'Some Role')", (page_id,),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999905", "Renée  Fixture Xyz", "1950", "\\N", "actor", tconst),
        ])
        try:
            report = import_persons_from_cinemorgue_evidence(pg_conn, name_basics_path, "pytest-name-basics-5", snapshot_id)
            assert report.unique_knownfor_matches == 1
            assert report.new_persons_imported == 1

            cur.execute(
                "SELECT evidence_type, resolved FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name='renee fixture xyz' AND tconst=%s", (tconst,),
            )
            assert cur.fetchone() == ("unique_knownfor_match", True)
        finally:
            cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst='nm9999905'")
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name='renee fixture xyz'",
            )
            cur.execute("DELETE FROM core.person_professions WHERE nconst='nm9999905'")
            cur.execute("DELETE FROM core.persons WHERE nconst='nm9999905'")
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

    def test_newly_imported_person_stores_the_authoritative_name_basics_spelling(self, pg_conn, tmp_path):
        # Real bug, caught by a full-cohort validation against the
        # pinned name.basics file: 32 people imported via this exact
        # path earlier this session were stored under the Cinemorgue
        # page's own spelling ("Aimee Leigh") instead of name.basics'
        # authoritative one ("Aimée Leigh") -- the normalized match
        # correctly found the right nconst, but then wrote the wrong
        # name string for it. Reproduces that exact shape: the
        # Cinemorgue-side mentioned_name and the real primaryName
        # differ only by accent, and only the real one must land in
        # core.persons.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        snapshot_id = "pytest-person-import-authoritative-name"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title', 2000, "
            "'title_year_exact', 0.9)", (page_id, tconst),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Aimee Fixture Xyz', 'Some Role')", (page_id,),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999906", "Aimée Fixture Xyz", "1950", "\\N", "actor", tconst),
        ])
        try:
            report = import_persons_from_cinemorgue_evidence(
                pg_conn, name_basics_path, "pytest-name-basics-6", snapshot_id,
            )
            assert report.new_persons_imported == 1
            cur.execute("SELECT primary_name FROM core.persons WHERE nconst='nm9999906'")
            assert cur.fetchone() == ("Aimée Fixture Xyz",)   # name.basics' spelling, not "Aimee Fixture Xyz"
        finally:
            cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst='nm9999906'")
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name='Aimee Fixture Xyz'",
            )
            cur.execute("DELETE FROM core.person_professions WHERE nconst='nm9999906'")
            cur.execute("DELETE FROM core.persons WHERE nconst='nm9999906'")
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

    def test_tconsts_param_bounds_the_sweep(self, pg_conn, tmp_path):
        # Checkpoint C item 5: resuming watched-first enrichment must
        # process an explicit, bounded title list -- never an unscoped
        # sweep of the whole unresolved_mentions table, which would
        # touch far more than the intended batch.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-person-import-bounded"
        in_scope_tconst, out_of_scope_tconst = "tt9000001", "tt9000002"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        page_ids = {}
        for i, tconst in enumerate((in_scope_tconst, out_of_scope_tconst)):
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, 'Fixture Title', 'title', 0, 'x', 'x') "
                "RETURNING id", (snapshot_id, f"t{i}"),
            )
            page_id = cur.fetchone()[0]
            page_ids[tconst] = page_id
            cur.execute(
                "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
                "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'Fixture Title', 2000, "
                "'title_year_exact', 0.9)", (page_id, tconst),
            )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'In Scope Fixture Person', 'Role A'), (%s, 'Out Of Scope Fixture Person', 'Role B')",
            (page_ids[in_scope_tconst], page_ids[out_of_scope_tconst]),
        )
        pg_conn.commit()

        name_basics_path = _write_name_basics(tmp_path, [
            ("nm9999910", "In Scope Fixture Person", "1950", "\\N", "actor", in_scope_tconst),
            ("nm9999911", "Out Of Scope Fixture Person", "1950", "\\N", "actor", out_of_scope_tconst),
        ])
        try:
            report = import_persons_from_cinemorgue_evidence(
                pg_conn, name_basics_path, "pytest-name-basics-bounded", snapshot_id, tconsts=[in_scope_tconst],
            )
            assert report.pairs_checked == 1
            assert report.unique_knownfor_matches == 1
            cur.execute("SELECT 1 FROM core.persons WHERE nconst='nm9999910'")
            assert cur.fetchone() is not None
            cur.execute("SELECT 1 FROM core.persons WHERE nconst='nm9999911'")
            assert cur.fetchone() is None  # out-of-scope title's mention was never even considered
        finally:
            cur.execute("DELETE FROM cinemorgue.person_import_provenance WHERE nconst IN ('nm9999910','nm9999911')")
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name IN "
                "('In Scope Fixture Person', 'Out Of Scope Fixture Person')",
            )
            cur.execute("DELETE FROM core.person_professions WHERE nconst IN ('nm9999910','nm9999911')")
            cur.execute("DELETE FROM core.persons WHERE nconst IN ('nm9999910','nm9999911')")
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()

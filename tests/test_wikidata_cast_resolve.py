import pytest

from pipeline.postgres.wikidata_cast_resolve import (
    eligible_cast_statements_for_person,
    find_candidate_matches,
    persist_cast_statements,
    profession_review_flag,
)
from tests.conftest import requires_pg

TCONST = "tt9000001"


def _binding(film_qid, cast_qid, cast_label, imdb_id=None, rank="http://wikiba.se/ontology#NormalRank",
             role_qid=None, role_label=None, statement_id=None):
    b = {
        "film": {"value": f"http://www.wikidata.org/entity/{film_qid}"},
        "cast": {"value": f"http://www.wikidata.org/entity/{cast_qid}"},
        "castLabel": {"value": cast_label},
        "rank": {"value": rank},
    }
    if statement_id:
        b["castStatement"] = {"value": statement_id}
    if imdb_id:
        b["imdbId"] = {"value": imdb_id}
    if role_qid:
        b["role"] = {"value": f"http://www.wikidata.org/entity/{role_qid}"}
        b["roleLabel"] = {"value": role_label or role_qid}
    return b


@requires_pg
class TestPersistCastStatements:
    def _cleanup(self, cur):
        cur.execute("DELETE FROM enrichment.wikidata_cast_statements WHERE tconst=%s", (TCONST,))
        cur.connection.commit()

    def test_persists_one_row_per_binding(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            bindings = [
                _binding("Q1", "Q100", "Fixture Actor One", imdb_id="nm0000001",
                         role_qid="Q200", role_label="Sheriff", statement_id="stmt-1"),
                _binding("Q1", "Q101", "Fixture Actor Two"),
            ]
            n = persist_cast_statements(pg_conn, bindings, {"Q1": TCONST}, "pytest-batch")
            assert n == 2
            cur.execute(
                "SELECT person_qid, person_label, nconst, character_label, statement_rank, query_label "
                "FROM enrichment.wikidata_cast_statements WHERE tconst=%s ORDER BY person_qid", (TCONST,),
            )
            rows = cur.fetchall()
            assert rows[0] == ("Q100", "Fixture Actor One", "nm0000001", "Sheriff", "normal", "pytest-batch")
            assert rows[1] == ("Q101", "Fixture Actor Two", None, None, "normal", "pytest-batch")
        finally:
            self._cleanup(cur)

    def test_binding_for_unmapped_film_qid_is_skipped(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            bindings = [_binding("Q999999", "Q100", "Nobody")]
            n = persist_cast_statements(pg_conn, bindings, {"Q1": TCONST}, "pytest-batch")
            assert n == 0
        finally:
            self._cleanup(cur)

    def test_rerun_appends_new_rows_instead_of_overwriting(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            persist_cast_statements(pg_conn, [_binding("Q1", "Q100", "Fixture Actor One")], {"Q1": TCONST}, "run-1")
            persist_cast_statements(pg_conn, [_binding("Q1", "Q100", "Fixture Actor One")], {"Q1": TCONST}, "run-2")
            cur.execute(
                "SELECT query_label FROM enrichment.wikidata_cast_statements WHERE tconst=%s ORDER BY retrieved_at",
                (TCONST,),
            )
            assert [r[0] for r in cur.fetchall()] == ["run-1", "run-2"]
        finally:
            self._cleanup(cur)

    def test_raw_binding_preserved_verbatim(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            binding = _binding("Q1", "Q100", "Fixture Actor One", imdb_id="nm0000001")
            persist_cast_statements(pg_conn, [binding], {"Q1": TCONST}, "pytest-batch")
            cur.execute("SELECT raw_binding FROM enrichment.wikidata_cast_statements WHERE tconst=%s", (TCONST,))
            stored = cur.fetchone()[0]
            assert stored["castLabel"]["value"] == "Fixture Actor One"
            assert stored["imdbId"]["value"] == "nm0000001"
        finally:
            self._cleanup(cur)


@requires_pg
class TestFindCandidateMatches:
    def _seed_mention(self, cur, mentioned_name, tconst=TCONST, snapshot_id="pytest-wd-match"):
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING", (snapshot_id,),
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
            "VALUES (%s, %s, 'Some Role')", (page_id, mentioned_name),
        )
        return snapshot_id

    def _cleanup(self, cur, snapshot_id):
        cur.execute("DELETE FROM enrichment.wikidata_cast_statements WHERE tconst=%s", (TCONST,))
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
        cur.connection.commit()

    def test_exact_name_match_found(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor")
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm0000001")],
            {"Q1": TCONST}, "pytest-batch",
        )
        pg_conn.commit()
        try:
            results = find_candidate_matches(cur, [TCONST])
            assert len(results) == 1
            c = results[0]
            assert c.mentioned_name == "Fixture Match Actor"
            assert c.matched_via == "exact"
            assert c.distinct_nconsts == {"nm0000001"}
            assert c.conflict is False
        finally:
            self._cleanup(cur, snapshot_id)

    def test_disambiguation_suffix_falls_back_to_base_name(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor (II)")
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm0000001")],
            {"Q1": TCONST}, "pytest-batch",
        )
        pg_conn.commit()
        try:
            results = find_candidate_matches(cur, [TCONST])
            assert len(results) == 1
            assert results[0].matched_via == "base_name_disambiguation_suffix_stripped"
        finally:
            self._cleanup(cur, snapshot_id)

    def test_conflicting_nconsts_flagged_never_silently_picked(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor")
        persist_cast_statements(pg_conn, [
            _binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm0000001"),
            _binding("Q1", "Q101", "Fixture Match Actor", imdb_id="nm0000002"),
        ], {"Q1": TCONST}, "pytest-batch")
        pg_conn.commit()
        try:
            results = find_candidate_matches(cur, [TCONST])
            assert len(results) == 1
            assert results[0].conflict is True
            assert results[0].distinct_nconsts == {"nm0000001", "nm0000002"}
        finally:
            self._cleanup(cur, snapshot_id)

    def test_no_imdb_id_on_the_statement_still_surfaces_as_a_hit(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor")
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Match Actor")],  # no imdb_id
            {"Q1": TCONST}, "pytest-batch",
        )
        pg_conn.commit()
        try:
            results = find_candidate_matches(cur, [TCONST])
            assert len(results) == 1
            assert results[0].distinct_nconsts == set()  # nothing to confirm against, but visible
        finally:
            self._cleanup(cur, snapshot_id)

    def test_no_wikidata_evidence_means_no_candidate_returned(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Totally Unmatched Name")
        pg_conn.commit()
        try:
            assert find_candidate_matches(cur, [TCONST]) == []
        finally:
            self._cleanup(cur, snapshot_id)

    def test_uses_most_recent_retrieval_on_rerun(self, pg_conn):
        # A later fetch for the same person must not duplicate the
        # match or pick a stale row -- most-recent retrieved_at wins.
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor")
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm_old")],
            {"Q1": TCONST}, "run-1",
        )
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm_new")],
            {"Q1": TCONST}, "run-2",
        )
        pg_conn.commit()
        try:
            results = find_candidate_matches(cur, [TCONST])
            assert len(results) == 1
            assert results[0].distinct_nconsts == {"nm_new"}
        finally:
            self._cleanup(cur, snapshot_id)

    def test_deprecated_statement_is_never_used_as_evidence(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor")
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm0000001",
                                rank="http://wikiba.se/ontology#DeprecatedRank")],
            {"Q1": TCONST}, "pytest-batch",
        )
        pg_conn.commit()
        try:
            assert find_candidate_matches(cur, [TCONST]) == []
        finally:
            self._cleanup(cur, snapshot_id)

    def test_same_wikidata_person_with_two_imdb_ids_is_excluded_not_guessed(self, pg_conn):
        # The real production bug this round fixed: Wikidata's Q320167
        # ("Raekwon") carries P345 statements for BOTH the actual
        # rapper (nm0706095) and an unrelated person (nm6665844) at the
        # SAME retrieval -- the old DISTINCT ON query silently picked
        # whichever row Postgres returned first (batch 9 confirmed the
        # wrong one as a result). This must now be excluded entirely,
        # not resolved to either value.
        cur = pg_conn.cursor()
        snapshot_id = self._seed_mention(cur, "Fixture Match Actor")
        persist_cast_statements(pg_conn, [
            _binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm0000001"),
            _binding("Q1", "Q100", "Fixture Match Actor", imdb_id="nm0000002"),
        ], {"Q1": TCONST}, "pytest-batch")
        pg_conn.commit()
        try:
            assert find_candidate_matches(cur, [TCONST]) == []
        finally:
            self._cleanup(cur, snapshot_id)


@requires_pg
class TestEligibleCastStatementsForPerson:
    def _cleanup(self, cur):
        cur.execute("DELETE FROM enrichment.wikidata_cast_statements WHERE tconst=%s", (TCONST,))
        cur.connection.commit()

    def test_returns_eligible_statement_for_this_nconst(self, pg_conn):
        cur = pg_conn.cursor()
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Actor", imdb_id="nm0000001")], {"Q1": TCONST}, "pytest-batch",
        )
        pg_conn.commit()
        try:
            result = eligible_cast_statements_for_person(cur, "nm0000001")
            assert len(result) == 1
            assert result[0]["tconst"] == TCONST
        finally:
            self._cleanup(cur)

    def test_conflicting_identifier_mapping_excludes_both_nconsts(self, pg_conn):
        cur = pg_conn.cursor()
        persist_cast_statements(pg_conn, [
            _binding("Q1", "Q100", "Fixture Actor", imdb_id="nm0000001"),
            _binding("Q1", "Q100", "Fixture Actor", imdb_id="nm0000002"),
        ], {"Q1": TCONST}, "pytest-batch")
        pg_conn.commit()
        try:
            # Neither nconst is eligible -- the whole Q100 group is
            # excluded for carrying two different IMDb-ID statements.
            assert eligible_cast_statements_for_person(cur, "nm0000001") == []
            assert eligible_cast_statements_for_person(cur, "nm0000002") == []
        finally:
            self._cleanup(cur)

    def test_deprecated_statement_is_not_eligible(self, pg_conn):
        cur = pg_conn.cursor()
        persist_cast_statements(
            pg_conn, [_binding("Q1", "Q100", "Fixture Actor", imdb_id="nm0000001",
                                rank="http://wikiba.se/ontology#DeprecatedRank")],
            {"Q1": TCONST}, "pytest-batch",
        )
        pg_conn.commit()
        try:
            assert eligible_cast_statements_for_person(cur, "nm0000001") == []
        finally:
            self._cleanup(cur)

    def test_unknown_nconst_returns_empty(self, pg_conn):
        cur = pg_conn.cursor()
        assert eligible_cast_statements_for_person(cur, "nm_does_not_exist") == []


class TestProfessionReviewFlag:
    def test_actor_profession_has_no_flag(self):
        assert profession_review_flag({"professions": ["actor"]}) is None

    def test_actress_profession_has_no_flag(self):
        assert profession_review_flag({"professions": ["actress", "soundtrack"]}) is None

    def test_non_acting_profession_is_flagged_not_rejected(self):
        flag = profession_review_flag({"professions": ["director", "writer"]})
        assert flag is not None
        assert "director" in flag

    def test_missing_identity_is_flagged(self):
        flag = profession_review_flag(None)
        assert flag is not None
        assert "not found" in flag

from pipeline.postgres.cinemorgue_title_principals_resolve import resolve_via_title_principals
from tests.conftest import requires_pg

TCONST = "tt9000001"
OTHER_TCONST = "tt9000002"


@requires_pg
class TestResolveViaTitlePrincipals:
    def _seed_snapshot_and_page(self, cur, snapshot_id, tconst, mentioned_name):
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, 'Fixture Title', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id, tconst),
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
        return page_id

    def _cleanup(self, cur, snapshot_id, tconsts):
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
        cur.execute("DELETE FROM cinemorgue.person_identity_candidates WHERE tconst = ANY(%s)", (tconsts,))
        cur.connection.commit()

    def test_unique_normalized_match_against_this_titles_own_principals(self, pg_conn):
        # tt9000001's fixture principals include nm9000001 ('Fixture
        # Actor One'), per the seed file -- a Cinemorgue mention with an
        # accent/case difference must still resolve via normalization,
        # scoped to exactly this title's own credited cast.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-title-principals-1"
        self._seed_snapshot_and_page(cur, snapshot_id, TCONST, "FIXTURE  actor one")  # case+whitespace differs
        pg_conn.commit()
        try:
            report = resolve_via_title_principals(pg_conn, snapshot_id, [TCONST])
            assert report.pairs_checked == 1
            assert report.unique_normalized_match == 1
            cur.execute(
                "SELECT candidate_nconst, evidence_type, resolved FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name=%s AND tconst=%s", ("FIXTURE  actor one", TCONST),
            )
            assert cur.fetchone() == ("nm9000001", "resolved_by_other_evidence", True)
        finally:
            self._cleanup(cur, snapshot_id, [TCONST])

    def test_no_match_among_this_titles_principals_is_not_a_guess(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-title-principals-2"
        self._seed_snapshot_and_page(cur, snapshot_id, TCONST, "Definitely Nobody In This Cast")
        pg_conn.commit()
        try:
            report = resolve_via_title_principals(pg_conn, snapshot_id, [TCONST])
            assert report.no_normalized_match_among_principals == 1
            cur.execute(
                "SELECT resolved, evidence_type FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name=%s AND tconst=%s", ("Definitely Nobody In This Cast", TCONST),
            )
            assert cur.fetchone() == (False, "no_match_among_title_principals")
        finally:
            self._cleanup(cur, snapshot_id, [TCONST])

    def test_multiple_normalized_matches_is_manual_review_never_guessed(self, pg_conn):
        # Two fixture principals ('Fixture Actor One', 'Fixture Actor
        # Two') normalize-collide only if we search for an ambiguous
        # substring -- construct a real collision by adding a second
        # principal with the SAME normalized name as an existing one.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-title-principals-3"
        cur.execute(
            "INSERT INTO core.persons (nconst, primary_name, snapshot_id) VALUES "
            "('nm9999920', 'Fixture Actor One', 'fixture-snapshot') ON CONFLICT DO NOTHING",
        )
        cur.execute(
            "INSERT INTO core.title_principals (tconst, ordering, nconst, category, job) VALUES "
            "(%s, 99, 'nm9999920', 'actor', NULL) ON CONFLICT DO NOTHING", (TCONST,),
        )
        self._seed_snapshot_and_page(cur, snapshot_id, TCONST, "Fixture Actor One")
        pg_conn.commit()
        try:
            report = resolve_via_title_principals(pg_conn, snapshot_id, [TCONST])
            assert report.multiple_normalized_matches_ambiguous == 1
            cur.execute(
                "SELECT resolved, evidence_type, candidate_count FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name=%s AND tconst=%s", ("Fixture Actor One", TCONST),
            )
            assert cur.fetchone() == (False, "manual_review", 2)
        finally:
            self._cleanup(cur, snapshot_id, [TCONST])
            cur.execute("DELETE FROM core.title_principals WHERE tconst=%s AND nconst='nm9999920'", (TCONST,))
            cur.execute("DELETE FROM core.persons WHERE nconst='nm9999920'")
            pg_conn.commit()

    def test_tconts_param_bounds_the_sweep(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-title-principals-4"
        self._seed_snapshot_and_page(cur, snapshot_id, TCONST, "Fixture Actor One")
        self._seed_snapshot_and_page(cur, snapshot_id, OTHER_TCONST, "Fixture Actor Two")
        pg_conn.commit()
        try:
            report = resolve_via_title_principals(pg_conn, snapshot_id, [TCONST])
            assert report.pairs_checked == 1  # only the in-scope title's pair was considered
        finally:
            self._cleanup(cur, snapshot_id, [TCONST, OTHER_TCONST])

    def test_already_resolved_pairs_are_not_reconsidered(self, pg_conn):
        # A pair already resolved=true (e.g. by the knownForTitles pass)
        # must not be re-decided by this resolver -- it layers on top,
        # it doesn't re-litigate what's already settled.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-title-principals-5"
        self._seed_snapshot_and_page(cur, snapshot_id, TCONST, "Fixture Actor One")
        cur.execute(
            "INSERT INTO cinemorgue.person_identity_candidates "
            "(mentioned_name, tconst, candidate_nconst, candidate_count, evidence_type, resolved) "
            "VALUES ('Fixture Actor One', %s, 'nm9000002', 1, 'unique_knownfor_match', true)", (TCONST,),
        )
        pg_conn.commit()
        try:
            report = resolve_via_title_principals(pg_conn, snapshot_id, [TCONST])
            assert report.pairs_checked == 0
            cur.execute(
                "SELECT candidate_nconst FROM cinemorgue.person_identity_candidates "
                "WHERE mentioned_name='Fixture Actor One' AND tconst=%s", (TCONST,),
            )
            assert cur.fetchone() == ("nm9000002",)  # untouched
        finally:
            self._cleanup(cur, snapshot_id, [TCONST])

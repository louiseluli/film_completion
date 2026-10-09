import pytest

from pipeline.postgres.source_absent_audit import audit_title, normalize_title
from tests.conftest import requires_pg


class TestNormalizeTitle:
    def test_strips_trailing_year_qualifier(self):
        assert normalize_title("Diabolique (1996)") == "diabolique"
        assert normalize_title("The 39 Steps (2008)") == "the 39 steps"

    def test_hyphen_and_punctuation_variants_match(self):
        assert normalize_title("The Devil-Doll") == normalize_title("The Devil Doll")
        assert normalize_title("I Don't Want to Be a Man") == normalize_title("I Dont Want to Be a Man")

    def test_case_insensitive(self):
        assert normalize_title("GASLIGHT") == normalize_title("Gaslight")

    def test_accents_stripped(self):
        assert normalize_title("François Guétary") == normalize_title("Francois Guetary")

    def test_empty_and_none_safe(self):
        assert normalize_title("") == ""
        assert normalize_title(None) == ""

    def test_non_latin_script_title_normalizes_to_empty_not_a_false_match(self):
        # Real production bug this guards against: a Cyrillic-only page
        # title ("Керр Смит") has no ASCII decomposition at all, so it
        # normalized to "" -- and "" == "" meant it silently matched
        # EVERY film whose alias list also happened to produce "" (any
        # other non-Latin-only alias), a false "recoverable match" for
        # titles that had no real evidence at all. The empty string
        # itself proves nothing and must never be compared as a match.
        assert normalize_title("Керр Смит") == ""


@requires_pg
class TestAuditTitle:
    def test_a_non_latin_only_candidate_page_never_false_matches_via_empty_normalization(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap4', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap4', 'audit4', "
            "'Керр Смит', 'unknown', 0, 'unrelated person page', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            assert result["classification"] == "no_evidence_found"
            assert not any(m["page_id"] == page_id for m in result["title_page_candidates"])
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap4'")
            pg_conn.commit()

    def test_unknown_tconst_returns_no_evidence_found(self, pg_conn):
        cur = pg_conn.cursor()
        result = audit_title(cur, "tt9000099")
        assert result["classification"] == "no_evidence_found"
        assert result["title_page_candidates"] == []
        assert result["actor_page_hits"] == []

    def test_an_exact_title_page_match_is_a_recoverable_matching_gap(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap', 'audit1', "
            "'Fixture Feature One (1985)', 'title', 0, 'some content', 'x') RETURNING id",   # 1985 matches tt9000001's real start_year
        )
        page_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")   # fixture title: "Fixture Feature One"
            assert result["classification"] == "recoverable_matching_gap"
            assert any(m["page_id"] == page_id for m in result["title_page_candidates"])
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap'")
            pg_conn.commit()

    def test_a_same_title_different_year_page_is_excluded_as_a_likely_remake(self, pg_conn):
        # Real production case this guards against: "The Devils (1971)"
        # is Ken Russell's unrelated film, which happens to share an
        # AKA string with Diabolique (1955) -- a same-title match whose
        # OWN page year explicitly differs from the target film's year
        # must never count as a confirmed or even ambiguous match for
        # THIS film; it goes in remakes_or_unrelated_same_title_excluded
        # instead, kept separate per this round's explicit instruction.
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap3', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap3', 'audit3', "
            "'Fixture Feature One (1999)', 'title', 0, 'unrelated remake content', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")   # real start_year is 1985, not 1999
            assert result["classification"] == "no_evidence_found"
            assert result["title_page_candidates"] == []
            assert any(m["page_id"] == page_id for m in result["remakes_or_unrelated_same_title_excluded"])
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap3'")
            pg_conn.commit()

    def test_a_yearless_title_match_is_unresolved_not_confirmed(self, pg_conn):
        # Controller correction: a title-string match whose own page
        # carries NO year at all must not be silently promoted to
        # recoverable_matching_gap -- there's no way to rule out a
        # different, same-titled film without year corroboration.
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap5', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap5', 'audit5', "
            "'Fixture Feature One', 'title', 0, 'no year in this page title', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            assert result["classification"] == "unresolved_possible_match"
            match = next(m for m in result["title_page_candidates"] if m["page_id"] == page_id)
            assert match["year_confirmed"] is False
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap5'")
            pg_conn.commit()

    def test_a_redirect_to_a_yearless_target_is_unresolved_not_confirmed(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap6', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap6', 'audit6a', "
            "'Fixture Feature One', 'unknown', 0, '#REDIRECT [[Fixture Feature One Target]]', 'x') RETURNING id",
        )
        redirect_page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap6', 'audit6b', "
            "'Fixture Feature One Target', 'title', 0, 'no year here either', 'x')",
        )
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            assert result["classification"] == "unresolved_possible_match"
            match = next(m for m in result["title_page_candidates"] if m["page_id"] == redirect_page_id)
            assert match["redirect_target_exists_in_snapshot"] is True
            assert match["redirect_target_year_confirmed"] is False
            assert match["year_confirmed"] is False
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id='pytest-audit-snap6'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap6'")
            pg_conn.commit()

    def test_a_redirect_to_a_year_confirmed_target_is_recoverable(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap7', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap7', 'audit7a', "
            "'Fixture Feature One', 'unknown', 0, '#REDIRECT [[Fixture Feature One Target]]', 'x') RETURNING id",
        )
        redirect_page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap7', 'audit7b', "
            "'Fixture Feature One Target (1985)', 'title', 0, 'matches the real year', 'x')",   # tt9000001 start_year=1985
        )
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            assert result["classification"] == "recoverable_matching_gap"
            match = next(m for m in result["title_page_candidates"] if m["page_id"] == redirect_page_id)
            assert match["year_confirmed"] is True
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id='pytest-audit-snap7'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap7'")
            pg_conn.commit()

    def test_a_resolving_actor_page_claim_with_accepted_identity_is_recoverable(self, pg_conn):
        # Real shape: Pamela Carme's person page, a parseable Film
        # Deaths claim whose title+year resolves to this exact tconst,
        # with an accepted person_matches identity link.
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap8', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        wikitext = (
            "[Fixture Actor One] (1940)\n\n== Film Deaths ==\n"
            "*'''''Fixture Feature One''''' '''(1985)''' [''Some Character'']: Shot to death.\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap8', 'audit8', "
            "'Fixture Actor One', 'person', 0, %s, 'x') RETURNING id", (wikitext,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.person_matches (source_page_id, nconst, match_status, match_method, "
            "confidence, evidence) VALUES (%s, 'nm9000001', 'matched', 'embedded_imdb_link', 1.0, 'fixture')",
            (page_id,),
        )
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            assert result["classification"] == "recoverable_matching_gap"
            hit = next(h for h in result["actor_page_hits"] if h["person_page_id"] == page_id)
            assert hit["confirmed"] is True
            assert hit["character_name"] == "Some Character"
        finally:
            cur.execute("DELETE FROM cinemorgue.person_matches WHERE source_page_id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id='pytest-audit-snap8'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap8'")
            pg_conn.commit()

    def test_an_actor_page_claim_without_an_accepted_identity_link_is_not_confirmed(self, pg_conn):
        # The same resolvable claim, but with NO cinemorgue.person_matches
        # row at all -- must not be accepted as confirmed evidence just
        # because the title+year happens to resolve.
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap9', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        wikitext = (
            "[Fixture Actor One] (1940)\n\n== Film Deaths ==\n"
            "*'''''Fixture Feature One''''' '''(1985)''' [''Some Character'']: Shot to death.\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap9', 'audit9', "
            "'Fixture Actor One', 'person', 0, %s, 'x') RETURNING id", (wikitext,),
        )
        page_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            hit = next(h for h in result["actor_page_hits"] if h["person_page_id"] == page_id)
            assert hit["confirmed"] is False
            assert hit["has_accepted_identity_link"] is False
            assert result["classification"] != "recoverable_matching_gap"
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id='pytest-audit-snap9'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap9'")
            pg_conn.commit()

    def test_a_redirect_to_a_nonexistent_target_is_unresolved_possible_match(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-audit-snap2', 'x.xml', 'deadbeef', 'https://example.com', now()) "
            "ON CONFLICT (snapshot_id) DO NOTHING",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-audit-snap2', 'audit2', "
            "'Fixture Feature One', 'unknown', 0, '#REDIRECT [[Some Page Nobody Has]]', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = audit_title(cur, "tt9000001")
            assert result["classification"] == "unresolved_possible_match"
            match = next(m for m in result["title_page_candidates"] if m["page_id"] == page_id)
            assert match["is_redirect"] is True
            assert match["redirect_target_exists_in_snapshot"] is False
        finally:
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-audit-snap2'")
            pg_conn.commit()

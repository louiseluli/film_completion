import pytest

from pipeline.postgres.cinemorgue_resolve import (
    resolve_actor_name,
    resolve_claim_title,
    resolve_person_page,
    resolve_title_page,
)
from tests.conftest import requires_pg


@pytest.fixture
def sample_snapshot(pg_conn):
    cur = pg_conn.cursor()
    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "downloaded_at) VALUES ('pytest-snap', 'x.xml', 'deadbeef', 'https://example.com', now())",
    )
    pg_conn.commit()
    yield "pytest-snap"
    cur.execute("DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id='pytest-snap')")
    cur.execute("DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id='pytest-snap')")
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id='pytest-snap'")
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-snap'")
    pg_conn.commit()


def _insert_page(cur, snapshot_id, title, page_type, wikitext):
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, raw_wikitext, content_sha256) VALUES (%s, %s, %s, %s, 0, %s, 'x') RETURNING id",
        (snapshot_id, title, title, page_type, wikitext),
    )
    return cur.fetchone()[0]


@requires_pg
class TestResolvePersonPage:
    def test_matches_when_nconst_exists_in_core(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst FROM core.persons LIMIT 1")
        real_nconst = cur.fetchone()[0]
        page_id = _insert_page(cur, sample_snapshot, "Some Actor", "person",
                                f"[http://www.imdb.com/name/{real_nconst}/ Some Actor]")
        match = resolve_person_page(cur, page_id, f"[http://www.imdb.com/name/{real_nconst}/ Some Actor]")
        assert match["match_status"] == "matched"
        assert match["nconst"] == real_nconst
        assert match["match_method"] == "embedded_imdb_link"
        assert match["confidence"] == 1.0

    def test_stated_birth_year_matching_the_linked_person_still_matches(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst, birth_year FROM core.persons WHERE birth_year IS NOT NULL LIMIT 1")
        real_nconst, birth_year = cur.fetchone()
        wikitext = f"[http://www.imdb.com/name/{real_nconst}/ Some Actor] ({birth_year} - )"
        page_id = _insert_page(cur, sample_snapshot, "Some Actor", "person", wikitext)
        match = resolve_person_page(cur, page_id, wikitext)
        assert match["match_status"] == "matched"
        assert match["nconst"] == real_nconst

    def test_stated_birth_year_incompatible_with_the_linked_person_is_a_conflict(self, pg_conn, sample_snapshot):
        # Real case found in production: Cinemorgue's "Brian Sites"
        # page states "(1983 - )" but embeds a link to nm1052414, who
        # is actually Helen Eigenberg, born 1961 -- a wrong link, not a
        # name variant, and it had already produced a real
        # misattributed death_event before this check existed.
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst, birth_year FROM core.persons WHERE birth_year IS NOT NULL LIMIT 1")
        real_nconst, birth_year = cur.fetchone()
        wrong_year = birth_year + 25
        wikitext = f"[http://www.imdb.com/name/{real_nconst}/ Some Other Actor] ({wrong_year} - )"
        page_id = _insert_page(cur, sample_snapshot, "Some Other Actor", "person", wikitext)
        match = resolve_person_page(cur, page_id, wikitext)
        assert match["match_status"] == "source_identity_conflict"
        assert match["nconst"] is None

    def test_no_stated_birth_year_cannot_conflict(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst FROM core.persons WHERE birth_year IS NOT NULL LIMIT 1")
        real_nconst = cur.fetchone()[0]
        wikitext = f"[http://www.imdb.com/name/{real_nconst}/ Some Actor]"
        page_id = _insert_page(cur, sample_snapshot, "Some Actor", "person", wikitext)
        match = resolve_person_page(cur, page_id, wikitext)
        assert match["match_status"] == "matched"
        assert match["nconst"] == real_nconst

    def test_needs_review_when_nconst_not_in_core(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        page_id = _insert_page(cur, sample_snapshot, "Unknown Actor", "person",
                                "[http://www.imdb.com/name/nm9999999/ Unknown Actor]")
        match = resolve_person_page(cur, page_id, "[http://www.imdb.com/name/nm9999999/ Unknown Actor]")
        assert match["match_status"] == "needs_review"
        assert match["nconst"] is None

    def test_no_match_when_no_imdb_link_present(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        page_id = _insert_page(cur, sample_snapshot, "No Link Actor", "person", "Just some text, no link.")
        match = resolve_person_page(cur, page_id, "Just some text, no link.")
        assert match["match_status"] == "no_match"
        assert match["nconst"] is None


@requires_pg
class TestResolveTitlePage:
    def test_matches_via_embedded_tconst(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        page_title = f"{title} ({year})"
        wikitext = f"[http://www.imdb.com/title/{real_tconst}/ {title}] ({year})"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", wikitext)
        match = resolve_title_page(cur, page_id, page_title, wikitext)
        assert match["match_status"] == "matched"
        assert match["tconst"] == real_tconst
        assert match["match_method"] == "imdb_link_direct"  # not the weaker title_year_exact
        assert match["confidence"] == 1.0

    def test_matches_via_normalized_title_and_year_fallback(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        page_title = f"{title} ({year})"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", "no imdb link here")
        match = resolve_title_page(cur, page_id, page_title, "no imdb link here")
        assert match["match_status"] == "matched"
        assert match["tconst"] == real_tconst
        assert match["match_method"] == "title_year_exact"
        assert match["confidence"] < 1.0  # less certain than an embedded id

    def test_no_match_for_nonexistent_title(self, pg_conn, sample_snapshot):
        cur = pg_conn.cursor()
        page_title = "Definitely Not A Real Title Xyz (1899)"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", "text")
        match = resolve_title_page(cur, page_id, page_title, "text")
        assert match["match_status"] == "no_match"
        assert match["tconst"] is None

    def test_embedded_link_conflicting_with_page_title_year_is_flagged_not_trusted(self, pg_conn, sample_snapshot):
        # The real Hellraiser defect: Cinemorgue's own page titled
        # "Hellraiser: Bloodline (1996)" embeds a link to a
        # DIFFERENT real film (tt0104409 = Hellraiser III, 1992). A
        # source-supplied id is strong evidence, but not infallible on
        # a community-edited wiki -- it must be cross-checked against
        # what that id actually is before being trusted at confidence 1.0.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT tconst, primary_title, start_year FROM core.titles "
            "WHERE start_year IS NOT NULL ORDER BY tconst LIMIT 2",
        )
        rows = cur.fetchall()
        if len(rows) < 2:
            pytest.skip("need at least two real titles in this database")
        (wrong_tconst, wrong_title, wrong_year), (_other_tconst, _other_title, _other_year) = rows
        # Construct a page that claims to be about a DIFFERENT title/year
        # than wrong_tconst actually is, while embedding wrong_tconst's link.
        fake_page_title = f"Definitely A Different Movie Xyz ({wrong_year + 30})"
        wikitext = f"[http://www.imdb.com/title/{wrong_tconst}/ Definitely A Different Movie Xyz] ({wrong_year + 30})"
        page_id = _insert_page(cur, sample_snapshot, fake_page_title, "title", wikitext)
        match = resolve_title_page(cur, page_id, fake_page_title, wikitext)
        assert match["match_status"] == "source_identity_conflict"
        assert match["tconst"] is None
        assert wrong_tconst in match["alternative_title_evidence"]

    def test_punctuation_only_difference_is_not_a_conflict(self, pg_conn, sample_snapshot):
        # Real false-positive found by the audit: Cinemorgue's page
        # "Dr. Strangelove: Or, How I Learned..." vs IMDb's own
        # "Dr. Strangelove or: How I Learned..." -- same film, only
        # colon/comma placement differs. Punctuation must not trip
        # the conflict guard.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, original_primary_title, year = cur.fetchone()
        # A commit is required here (resolve_title_page reads through a
        # fresh query, not the same in-progress transaction), which
        # means the later rollback() in the pg_conn fixture teardown
        # CANNOT undo this UPDATE -- it must be restored explicitly, in
        # a finally, or this permanently corrupts a real title row (as
        # happened before this fix: 9 real silent-era titles' primary_
        # title were left overwritten with this fixture string).
        cur.execute(
            "UPDATE core.titles SET primary_title = %s WHERE tconst = %s",
            ("Dr. Strangelove or: How I Learned to Love the Bomb", real_tconst),
        )
        pg_conn.commit()
        try:
            page_title = f"Dr. Strangelove: Or, How I Learned to Love the Bomb ({year})"
            wikitext = f"[http://www.imdb.com/title/{real_tconst}/ Dr. Strangelove] ({year})"
            page_id = _insert_page(cur, sample_snapshot, page_title, "title", wikitext)
            match = resolve_title_page(cur, page_id, page_title, wikitext)
            assert match["match_status"] == "matched"
            assert match["tconst"] == real_tconst
        finally:
            pg_conn.rollback()
            cur.execute("UPDATE core.titles SET primary_title = %s WHERE tconst = %s", (original_primary_title, real_tconst))
            pg_conn.commit()

    def test_accent_and_ampersand_differences_are_not_conflicts(self, pg_conn, sample_snapshot):
        # Real false positives found by the full-catalog audit:
        # "Compañeros" vs "Companeros" (a stripped diacritic) and
        # "Harry & Son" vs "Harry and Son" (ampersand vs word) --
        # neither is a different film.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, original_primary_title, year = cur.fetchone()
        # See the identical note in test_punctuation_only_difference_is_
        # not_a_conflict above: this UPDATE must be committed for
        # resolve_title_page to see it, so it must also be explicitly
        # restored -- a later rollback() cannot undo an already-
        # committed write.
        cur.execute(
            "UPDATE core.titles SET primary_title = %s WHERE tconst = %s",
            ("Harry & Son", real_tconst),
        )
        pg_conn.commit()
        try:
            page_title = f"Harry and Son ({year})"
            wikitext = f"[http://www.imdb.com/title/{real_tconst}/ Harry and Son] ({year})"
            page_id = _insert_page(cur, sample_snapshot, page_title, "title", wikitext)
            match = resolve_title_page(cur, page_id, page_title, wikitext)
            assert match["match_status"] == "matched"
            assert match["tconst"] == real_tconst
        finally:
            pg_conn.rollback()
            cur.execute("UPDATE core.titles SET primary_title = %s WHERE tconst = %s", (original_primary_title, real_tconst))
            pg_conn.commit()

    def test_embedded_link_with_compatible_title_year_still_matches(self, pg_conn, sample_snapshot):
        # A one-year release-date discrepancy (regional/wiki sourcing)
        # must not trip the conflict guard -- only a real mismatch should.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        page_title = f"{title} ({year + 1})"   # one year off -- still compatible
        wikitext = f"[http://www.imdb.com/title/{real_tconst}/ {title}] ({year + 1})"
        page_id = _insert_page(cur, sample_snapshot, page_title, "title", wikitext)
        match = resolve_title_page(cur, page_id, page_title, wikitext)
        assert match["match_status"] == "matched"
        assert match["tconst"] == real_tconst


@requires_pg
class TestResolveActorName:
    def test_prefers_already_resolved_person_page_over_direct_lookup(self, pg_conn):
        cur = pg_conn.cursor()
        resolved = {"Vincent Price": "nm0001637"}
        result = resolve_actor_name(cur, "Vincent Price", resolved)
        assert result == "nm0001637"

    def test_falls_back_to_exact_core_persons_name_match(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT nconst, primary_name FROM core.persons LIMIT 1")
        real_nconst, real_name = cur.fetchone()
        result = resolve_actor_name(cur, real_name, {})
        assert result == real_nconst

    def test_returns_none_for_unknown_name(self, pg_conn):
        cur = pg_conn.cursor()
        result = resolve_actor_name(cur, "Definitely Not A Real Person Xyz123", {})
        assert result is None

    def test_ambiguous_name_resolves_via_cast_overlap_on_the_specific_title(self, pg_conn):
        # A real, if rare, case: two different people share the exact
        # same primary_name in core.persons (e.g. two actors both
        # named "Robert Russell"). A bare name lookup must stay
        # unresolved (len(rows) > 1), but if exactly ONE of them is
        # actually credited as cast on THIS specific tconst, that's
        # real structural evidence -- not a guess from the name alone.
        # Owns its own colliding-name pair rather than searching the
        # shared seed for one, so this real behavior is always covered.
        cur = pg_conn.cursor()
        name = "Fixture Colliding Name Xyz"
        cur.execute(
            "INSERT INTO core.persons (nconst, primary_name, snapshot_id) VALUES "
            "('nm9099001', %s, 'fixture-snapshot'), ('nm9099002', %s, 'fixture-snapshot')",
            (name, name),
        )
        cur.execute(
            "INSERT INTO core.title_principals (tconst, ordering, nconst, category) "
            "VALUES ('tt9000001', 90, 'nm9099001', 'actor')",
        )
        assert resolve_actor_name(cur, name, {}) is None   # bare lookup stays ambiguous
        assert resolve_actor_name(cur, name, {}, tconst="tt9000001") == "nm9099001"

    def test_ambiguous_name_with_no_cast_overlap_stays_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        name = "Fixture Colliding Name Abc"
        cur.execute(
            "INSERT INTO core.persons (nconst, primary_name, snapshot_id) VALUES "
            "('nm9099003', %s, 'fixture-snapshot'), ('nm9099004', %s, 'fixture-snapshot')",
            (name, name),
        )
        # tt9000002 (from the shared seed) credits neither colliding candidate.
        assert resolve_actor_name(cur, name, {}, tconst="tt9000002") is None

    def test_persisted_known_for_titles_evidence_resolves_even_if_name_now_ambiguous(self, pg_conn):
        # The Robert Russell/Doom pattern: a person resolved via
        # title-specific name.basics evidence isn't necessarily a
        # title_principals cast member, so cast overlap can't find
        # them -- and importing them can itself make primary_name
        # newly ambiguous for this same lookup. Their own persisted
        # resolution evidence must still resolve them.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst FROM core.titles LIMIT 1")
        tconst = cur.fetchone()[0]
        name = "Definitely Fixture Person For Known For Titles Xyz"
        cur.execute(
            "INSERT INTO core.persons (nconst, primary_name, snapshot_id) VALUES "
            "('nm9999902', %s, (SELECT snapshot_id FROM core.persons LIMIT 1)) ON CONFLICT DO NOTHING", (name,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.person_identity_candidates (mentioned_name, tconst, candidate_nconst, "
            "candidate_count, evidence_type, resolved) VALUES (%s, %s, 'nm9999902', 1, 'unique_knownfor_match', true)",
            (name, tconst),
        )
        pg_conn.commit()
        try:
            assert resolve_actor_name(cur, name, {}, tconst=tconst) == "nm9999902"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s AND tconst=%s",
                (name, tconst),
            )
            cur.execute("DELETE FROM core.persons WHERE nconst='nm9999902'")
            pg_conn.commit()


@requires_pg
class TestResolveClaimTitle:
    def test_resolves_exact_title_year(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        result = resolve_claim_title(cur, title, year)
        assert result == real_tconst

    def test_returns_none_when_not_found(self, pg_conn):
        cur = pg_conn.cursor()
        result = resolve_claim_title(cur, "Definitely Not A Real Title Xyz", 1899)
        assert result is None

    def test_strips_an_embedded_aka_parenthetical_before_the_year(self, pg_conn):
        # Real case found this round: a Cinemorgue person-page bullet's
        # title_year string can carry an embedded AKA note between the
        # title and the year ("'''Title''' (''AKA'') '''(Year)'''"),
        # which parse_person_page leaves attached to the title once the
        # trailing year is stripped off -- "Title (AKA)" never
        # exact-matches primary_title on its own. Verified against two
        # real titles (Young and Innocent / Diabolique) that had this
        # exact shape and were unrecoverable before this fallback.
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles WHERE start_year IS NOT NULL LIMIT 1")
        real_tconst, title, year = cur.fetchone()
        decorated = f"{title} (Some Alternate Title)"
        result = resolve_claim_title(cur, decorated, year)
        assert result == real_tconst

    def test_still_returns_none_when_the_stripped_base_also_does_not_resolve(self, pg_conn):
        cur = pg_conn.cursor()
        result = resolve_claim_title(cur, "Definitely Not A Real Title Xyz (Some Alternate Title)", 1899)
        assert result is None

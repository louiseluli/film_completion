import pytest

from pipeline.postgres.cinemorgue_parse import RawClaim
from pipeline.postgres.cinemorgue_reconcile import (
    _character_names_match,
    _cluster_claims_by_character,
    populate_claims,
    resolve_all_pages,
)


def _claim(character_name):
    return RawClaim(
        character_name=character_name, outcome_claimed="dies", original_text_excerpt="x",
        presentation=None, certainty="confirmed", medium="film", finality="permanent",
        appearance_status=None, event_scope="main_story", method_normalized=None,
        death_depiction="permanent_death", canonical_outcome="dies",
    )


class TestCharacterNamesMatch:
    def test_missing_name_is_a_wildcard(self):
        assert _character_names_match("David Kirmani", None) is True
        assert _character_names_match(None, None) is True

    def test_exact_match(self):
        assert _character_names_match("Thor", "thor") is True

    def test_substring_match(self):
        assert _character_names_match("Thor", "Thor Odinson") is True
        assert _character_names_match("Thor Odinson", "Thor") is True

    def test_unrelated_names_do_not_match(self):
        assert _character_names_match("Nicholas", "Sebastian Medina") is False

    def test_composite_names_never_fuzzy_match_a_split_sub_name(self):
        assert _character_names_match("Nicholas", "Nicholas Medina/Sebastian Medina") is False

    def test_identical_composite_names_do_match(self):
        assert _character_names_match("A/B", "A/B") is True

    def test_near_typo_spelling_variant_matches(self):
        assert _character_names_match("Larry Gopnick", "Larry Gopnik") is True

    def test_composite_names_do_not_typo_match_either(self):
        assert _character_names_match("Nicholas Medina/Sebastian Medinaa", "Nicholas Medina/Sebastian Medina") is False

    def test_doppelganger_suffixed_name_does_not_match_its_base_name(self):
        # "Ben Richards" is a literal substring of "Ben Richards
        # Doppelganger", but they're DIFFERENT split characters -- the
        # substring rule that correctly merges "Thor"/"Thor Odinson"
        # must not also reunite a real/double pair.
        assert _character_names_match("Ben Richards", "Ben Richards Doppelganger") is False
        assert _character_names_match("Ben Richards Doppelganger", "Ben Richards") is False


class TestClusterClaimsByCharacter:
    def test_wildcard_empty_name_merges_with_named_claim(self):
        clusters = _cluster_claims_by_character([(1, _claim("David Kirmani")), (2, _claim(None))])
        assert len(clusters) == 1
        assert {cid for cid, _c in clusters[0]} == {1, 2}

    def test_substring_names_merge(self):
        clusters = _cluster_claims_by_character([(1, _claim("Thor")), (2, _claim("Thor Odinson"))])
        assert len(clusters) == 1

    def test_distinct_characters_stay_separate(self):
        clusters = _cluster_claims_by_character([(1, _claim("Nicholas")), (2, _claim("Sebastian Medina"))])
        assert len(clusters) == 2

    def test_composite_stays_separate_from_its_own_split_sub_names(self):
        clusters = _cluster_claims_by_character([
            (1, _claim("Nicholas")), (2, _claim("Sebastian Medina")),
            (3, _claim("Nicholas Medina/Sebastian Medina")),
        ])
        assert len(clusters) == 3

from tests.conftest import requires_pg


@pytest.fixture
def synthetic_snapshot(pg_conn):
    """A tiny, real (not fabricated) pair of pages: an actor page and a
    title page that reference each other, both resolvable against a
    real title/person already in core.*. Isolated under its own
    snapshot_id so it never touches the real 2026-05-04 data."""
    cur = pg_conn.cursor()
    # picked to have zero existing real Cinemorgue data, so assertions
    # below aren't at the mercy of whichever pair LIMIT 1 happens to
    # return coinciding with the real 2026-05-04 reconciliation.
    cur.execute(
        "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
        "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
        "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
        "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
        "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
    )
    row = cur.fetchone()
    if row is None:  # fall back if every pair somehow already has data
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') LIMIT 1",
        )
        row = cur.fetchone()
    nconst, actor_name, tconst, title, year = row

    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "downloaded_at) VALUES ('pytest-reconcile', 'x.xml', 'deadbeef', 'https://example.com', now())",
    )
    person_wikitext = (
        f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
        f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Some Character'']: Shot to death.\n"
    )
    title_wikitext = (
        f"{title} ({year})\n\nDirector: Someone\n\n"
        f"== Male Deaths ==\n* [[{actor_name}]] [''Some Character'']\n"
        f"[[Category:Pytest Fixture Category]]\n"
    )
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, raw_wikitext, content_sha256) VALUES ('pytest-reconcile', 'p1', %s, 'person', 0, %s, 'x')",
        (actor_name, person_wikitext),
    )
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, raw_wikitext, content_sha256) VALUES ('pytest-reconcile', 't1', %s, 'title', 0, %s, 'x')",
        (f"{title} ({year})", title_wikitext),
    )
    pg_conn.commit()
    yield nconst, tconst

    cur.execute(
        "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
        "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
        "WHERE sp.snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.death_events WHERE claim_id IN (SELECT claim_id FROM cinemorgue.outcome_claims oc "
        "JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id WHERE sp.snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.page_categories WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute(
        "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
        "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile')",
    )
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-reconcile'")
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-reconcile'")
    pg_conn.commit()


@requires_pg
class TestResolveAllPages:
    def test_resolves_both_pages_and_returns_person_page_map(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        result = resolve_all_pages(pg_conn, "pytest-reconcile")
        assert result["person_matched"] == 1
        assert result["title_matched"] == 1
        assert list(result["resolved_person_pages"].values()) == [nconst]


@requires_pg
class TestPopulateClaims:
    def test_actor_and_title_claims_merge_into_one_event_with_two_sources(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        result = populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])
        # two claims (actor page + title page, both about the same
        # death), reconciled into ONE event backed by both as sources --
        # not two separate events.
        assert result["claims_inserted"] == 2
        assert result["death_events_inserted"] == 1

        cur = pg_conn.cursor()
        cur.execute(
            "SELECT count(*) FROM cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp "
            "ON sp.id = oc.source_page_id WHERE oc.nconst=%s AND oc.tconst=%s AND sp.snapshot_id='pytest-reconcile'",
            (nconst, tconst),
        )
        assert cur.fetchone()[0] == 2

        cur.execute(
            "SELECT count(*) FROM cinemorgue.death_event_sources des JOIN cinemorgue.death_events de "
            "ON de.event_id = des.event_id WHERE de.nconst=%s AND de.tconst=%s", (nconst, tconst),
        )
        assert cur.fetchone()[0] == 2  # both claims linked as sources to the one event

    def test_coverage_state_is_checked_once_a_claim_exists(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])

        cur = pg_conn.cursor()
        cur.execute(
            "SELECT coverage_state FROM cinemorgue.person_title_outcomes WHERE nconst=%s AND tconst=%s",
            (nconst, tconst),
        )
        assert cur.fetchone()[0] == "checked"
        cur.execute(
            "SELECT canonical_outcome, death_depiction FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s",
            (nconst, tconst),
        )
        assert cur.fetchone() == ("dies", "permanent_death")

    def test_rerun_is_idempotent_no_duplicate_claims(self, pg_conn, synthetic_snapshot):
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])
        resolution2 = resolve_all_pages(pg_conn, "pytest-reconcile")
        result2 = populate_claims(pg_conn, "pytest-reconcile", resolution2["resolved_person_pages"])
        assert result2["claims_inserted"] == 2  # not 4

    def test_categories_stored_separately_from_imdb_genres(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        cur = pg_conn.cursor()
        cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst = %s", (tconst,))
        genres_before = {r[0] for r in cur.fetchall()}

        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])

        cur.execute(
            "SELECT pc.category FROM cinemorgue.page_categories pc "
            "JOIN cinemorgue.source_pages sp ON sp.id = pc.source_page_id "
            "WHERE sp.snapshot_id = 'pytest-reconcile' AND sp.page_type = 'title'",
        )
        assert cur.fetchall() == [("Pytest Fixture Category",)]

        # the Cinemorgue category must never leak into IMDb's own genres
        cur.execute("SELECT genre FROM core.title_genres_imdb WHERE tconst = %s", (tconst,))
        genres_after = {r[0] for r in cur.fetchall()}
        assert genres_after == genres_before
        assert "Pytest Fixture Category" not in genres_after


@requires_pg
class TestConflictingClaimsReconciliation:
    def test_dies_and_survives_claims_merge_with_disputed_certainty(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-conflict', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Some Character'']: Shot to death.\n"
        )
        title_wikitext = (
            f"{title} ({year})\n\n== Male Deaths ==\n"
            f"* [[{actor_name}]] [''Some Character'']: Actually survives the film in a director's cut.\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-conflict', 'p1', %s, 'person', 0, %s, 'x')",
            (actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-conflict', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-conflict")
            result = populate_claims(pg_conn, "pytest-conflict", resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 1

            cur.execute(
                "SELECT certainty FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            assert cur.fetchone()[0] == "disputed"

            # coverage_state only answers "did we find anything" -- a
            # genuine disagreement is visible via the event's certainty
            # (asserted above as 'disputed'), not overloaded into this field.
            cur.execute(
                "SELECT coverage_state FROM cinemorgue.person_title_outcomes WHERE nconst=%s AND tconst=%s",
                (nconst, tconst),
            )
            assert cur.fetchone()[0] == "checked"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
                "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
                "WHERE sp.snapshot_id = 'pytest-conflict')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-conflict'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-conflict'")
            pg_conn.commit()


@requires_pg
class TestManuallyConfirmedMappingPreserved:
    def test_confirmed_match_is_not_recomputed_on_rerun(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolve_all_pages(pg_conn, "pytest-reconcile")

        cur = pg_conn.cursor()
        # simulate a human manually correcting/confirming the person match
        cur.execute(
            "UPDATE cinemorgue.person_matches SET review_status='confirmed', nconst=%s "
            "WHERE source_page_id IN (SELECT id FROM cinemorgue.source_pages "
            "WHERE snapshot_id='pytest-reconcile' AND page_type='person')", (nconst,),
        )
        pg_conn.commit()

        result = resolve_all_pages(pg_conn, "pytest-reconcile")
        assert result["person_manually_confirmed"] == 1
        # the confirmed row must still be exactly what was set, not recomputed away
        cur.execute(
            "SELECT nconst, review_status FROM cinemorgue.person_matches WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id='pytest-reconcile' AND page_type='person')",
        )
        assert cur.fetchone() == (nconst, "confirmed")


@requires_pg
class TestVisionDeathIsNotAFalseConflict:
    def test_vision_death_with_canonical_survival_does_not_dispute_against_terse_listing(self, pg_conn):
        # The Avengers/A Serious Man pattern: a detailed actor-page claim
        # depicting a vision/dream death that explicitly resolves as
        # survival "in reality", paired with a bare title-page listing
        # noting only "(dream sequence)" -- these agree, not conflict.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-vision', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Hero'']: In a dream sequence, he is "
            f"shot in the head. He survives the film in reality.\n"
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]] [''Hero''] (dream sequence)\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-vision', 'p1', %s, 'person', 0, %s, 'x')",
            (actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-vision', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-vision")
            result = populate_claims(pg_conn, "pytest-vision", resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 1

            cur.execute(
                "SELECT certainty, canonical_outcome, death_depiction FROM cinemorgue.death_events "
                "WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            certainty, canonical_outcome, death_depiction = cur.fetchone()
            assert certainty != "disputed"
            assert canonical_outcome == "survives"
            assert death_depiction == "dream_or_vision_death"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
                "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
                "WHERE sp.snapshot_id = 'pytest-vision')",
            )
            cur.execute("DELETE FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst))
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-vision')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-vision')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-vision')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-vision'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-vision'")
            pg_conn.commit()


@requires_pg
class TestNotApplicableIsNotAFalseConflict:
    def test_alternate_ending_death_with_canonical_survival_does_not_dispute_against_survives_claim(self, pg_conn):
        # Final Destination's Alex Browning pattern: the person page
        # explicitly says he survives the actual movie (canonical_outcome
        # ='survives'); the title page's bare "(alternate ending)" bullet
        # resolves to canonical_outcome='not_applicable' (that footage
        # never aired). Neither is a stance against the other -- both
        # agree nothing happens to him in the released film.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-not-applicable', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Hero'']: Although he survives the actual movie, "
            f"the DVD includes an alternate ending in which he is electrocuted.\n"
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]] [''Hero''] (alternate ending)\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-not-applicable', 'p1', %s, 'person', 0, %s, 'x')",
            (actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-not-applicable', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-not-applicable")
            result = populate_claims(pg_conn, "pytest-not-applicable", resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 1

            cur.execute(
                "SELECT certainty, canonical_outcome FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s",
                (nconst, tconst),
            )
            certainty, canonical_outcome = cur.fetchone()
            assert certainty != "disputed"
            assert canonical_outcome == "survives"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
                "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
                "WHERE sp.snapshot_id = 'pytest-not-applicable')",
            )
            cur.execute("DELETE FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst))
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-not-applicable')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-not-applicable')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-not-applicable')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-not-applicable'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-not-applicable'")
            pg_conn.commit()


@requires_pg
class TestBareDefaultDoesNotOutvoteDetailedClaim:
    def test_bare_title_page_bullet_does_not_dispute_against_a_detailed_survives_claim(self, pg_conn):
        # The real There's Something About Mary/Sully pattern found by
        # hand review (72% of ALL disputed events matched this shape):
        # a bare title-page "* [[Actor]] [Character]" bullet has no
        # text at all, so outcome_claimed defaults to 'dies' for lack
        # of anything else to say -- not because Cinemorgue actually
        # asserted a death. That default must not out-vote a detailed
        # person-page claim's explicit "survives in the theatrical
        # version" (deleted/extended-scene material).
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        snapshot_id = "pytest-bare-default"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Hero'']: Although he survives in the "
            f"theatrical version, the US DVD includes a deleted/extended scene in which he is killed.\n"
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]] [Hero]\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', %s, 'person', 0, %s, 'x')",
            (snapshot_id, actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', %s, 'title', 0, %s, 'x')",
            (snapshot_id, f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, snapshot_id)
            result = populate_claims(pg_conn, snapshot_id, resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 1

            cur.execute(
                "SELECT certainty, canonical_outcome FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s",
                (nconst, tconst),
            )
            certainty, canonical_outcome = cur.fetchone()
            assert certainty != "disputed"
            assert canonical_outcome == "survives"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
                "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
                "WHERE sp.snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst))
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
            pg_conn.commit()


@requires_pg
class TestWildcardOrphanInheritsCompositeDispute:
    def test_bare_bullet_wildcard_clustered_with_unlinked_composite_becomes_disputed_too(self, pg_conn):
        # The Haunted Palace pattern: a person page has an unsplit
        # dual-role composite ("Charles Dexter Ward/Joseph Curwen",
        # flagged disputed), and the SAME actor's title-page bullet has
        # no character bracket at all (a bare "* [[Vincent Price]]").
        # The wildcard (empty-character) bullet clusters with the
        # composite via _character_names_match's "no name is a
        # wildcard" rule, and since the composite never links to any
        # event, BOTH claims must end up disputed -- not one 'ambiguous'
        # and the other a confident, contradictory 'dies'.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        snapshot_id = "pytest-wildcard-orphan"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Alpha/Beta'']: Playing a dual role, "
            "both roles die by the end of the film.\n"   # no quoted names -- splitting must fail
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]]\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', %s, 'person', 0, %s, 'x')",
            (snapshot_id, actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', %s, 'title', 0, %s, 'x')",
            (snapshot_id, f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, snapshot_id)
            result = populate_claims(pg_conn, snapshot_id, resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 0   # composite splits are its own test; this never links

            cur.execute(
                "SELECT manual_verification_status FROM cinemorgue.outcome_claims WHERE nconst=%s AND tconst=%s",
                (nconst, tconst),
            )
            statuses = {r[0] for r in cur.fetchall()}
            assert statuses == {"disputed"}   # both claims, not just the composite one

            cur.execute(
                "SELECT outcome FROM cinemorgue.outcomes WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            outcomes = {r[0] for r in cur.fetchall()}
            assert outcomes == {"ambiguous"}   # never a contradictory 'dies' alongside 'ambiguous'
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-wildcard-orphan')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-wildcard-orphan')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-wildcard-orphan')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-wildcard-orphan'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-wildcard-orphan'")
            pg_conn.commit()


@requires_pg
class TestCompositeClaimsDoNotInflateEventCount:
    def test_composite_matching_already_split_events_links_as_extra_source_not_new_event(self, pg_conn):
        # Pit and the Pendulum pattern: the person page splits cleanly
        # into two quoted sub-character claims; the title page has only
        # a terse, unsplit "A/B" bullet for the same pair. The composite
        # must attach to BOTH existing events as an extra source, not
        # create a third event.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-composite-link', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        person_wikitext = (
            f"[http://www.imdb.com/name/{nconst}/ {actor_name}]\n\n"
            f"==Film Deaths==\n*'''''{title}'' ({year})''' [''Alpha/Beta'']: Playing a dual role, "
            '"Beta" presumably dies (off-screen). "Alpha" falls to his death.\n'
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]] [''Alpha/Beta'']\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-composite-link', 'p1', %s, 'person', 0, %s, 'x')",
            (actor_name, person_wikitext),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-composite-link', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-composite-link")
            result = populate_claims(pg_conn, "pytest-composite-link", resolution["resolved_person_pages"])
            assert result["claims_inserted"] == 3   # 2 split person-page claims + 1 composite title-page claim
            assert result["death_events_inserted"] == 2   # NOT 3 -- the composite must not add a third

            cur.execute(
                "SELECT count(*) FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            assert cur.fetchone()[0] == 2

            # the composite claim is linked to BOTH events as an extra source
            cur.execute(
                "SELECT claim_id FROM cinemorgue.outcome_claims WHERE nconst=%s AND tconst=%s "
                "AND character_name = 'Alpha/Beta'", (nconst, tconst),
            )
            composite_claim_id = cur.fetchone()[0]
            cur.execute(
                "SELECT count(DISTINCT event_id) FROM cinemorgue.death_event_sources WHERE claim_id = %s",
                (composite_claim_id,),
            )
            assert cur.fetchone()[0] == 2
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN (SELECT claim_id FROM "
                "cinemorgue.outcome_claims oc JOIN cinemorgue.source_pages sp ON sp.id = oc.source_page_id "
                "WHERE sp.snapshot_id = 'pytest-composite-link')",
            )
            cur.execute("DELETE FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst))
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-link')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-link')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.person_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-link')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-link'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-composite-link'")
            pg_conn.commit()

    def test_unmatched_composite_is_quarantined_not_counted_as_an_event(self, pg_conn):
        # Tales of Terror pattern: a bare, unsplit triple-role bullet
        # with no other source to split against. It must stay visible
        # as a disputed claim but create zero death_events.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-composite-quarantine', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]] [X/Y/Z]\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES "
            "('pytest-composite-quarantine', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-composite-quarantine")
            result = populate_claims(pg_conn, "pytest-composite-quarantine", resolution["resolved_person_pages"])
            assert result["claims_inserted"] == 1
            assert result["death_events_inserted"] == 0

            cur.execute(
                "SELECT count(*) FROM cinemorgue.death_events WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            assert cur.fetchone()[0] == 0

            cur.execute(
                "SELECT manual_verification_status FROM cinemorgue.outcome_claims "
                "WHERE nconst=%s AND tconst=%s AND character_name = 'X/Y/Z'", (nconst, tconst),
            )
            assert cur.fetchone()[0] == "disputed"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-quarantine')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-quarantine')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-composite-quarantine'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-composite-quarantine'")
            pg_conn.commit()


@requires_pg
class TestTitleCoverage:
    def test_title_with_a_claim_is_checked(self, pg_conn, synthetic_snapshot):
        _nconst, tconst = synthetic_snapshot
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])

        cur = pg_conn.cursor()
        cur.execute("SELECT coverage_state FROM cinemorgue.title_coverage WHERE tconst=%s", (tconst,))
        assert cur.fetchone()[0] == "checked"

    def test_title_never_touched_by_cinemorgue_is_not_checked(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT t.tconst FROM core.titles t WHERE NOT EXISTS "
            "(SELECT 1 FROM cinemorgue.title_matches tm WHERE tm.tconst = t.tconst) LIMIT 1",
        )
        tconst = cur.fetchone()[0]
        cur.execute("SELECT coverage_state FROM cinemorgue.title_coverage WHERE tconst=%s", (tconst,))
        assert cur.fetchone()[0] == "not_checked"


@requires_pg
class TestOutcomesView:
    """cinemorgue.outcomes (migration 020) is the first-class view real
    queries ("Vincent Price films where he dies/survives") run against
    -- it must never leave a real outcome only discoverable in raw
    outcome_claims or unresolved_mentions."""

    def test_event_backed_death_appears_with_full_metadata(self, pg_conn, synthetic_snapshot):
        nconst, tconst = synthetic_snapshot
        resolution = resolve_all_pages(pg_conn, "pytest-reconcile")
        populate_claims(pg_conn, "pytest-reconcile", resolution["resolved_person_pages"])

        cur = pg_conn.cursor()
        cur.execute(
            "SELECT character_name, outcome, event_scope, certainty, source_page_types, coverage_state "
            "FROM cinemorgue.outcomes WHERE nconst=%s AND tconst=%s", (nconst, tconst),
        )
        character_name, outcome, event_scope, certainty, source_page_types, coverage_state = cur.fetchone()
        assert outcome == "dies"
        assert event_scope == "main_story"
        assert certainty == "confirmed"
        assert source_page_types == "person,title"   # both sources, not just one
        assert coverage_state == "checked"

    def test_survives_claim_with_no_depicted_death_is_not_hidden(self, pg_conn):
        # The Running Man pattern: an explicit "survives" claim with no
        # death scene depicted at all never produces a death_event (see
        # cinemorgue_parse._classify_death_depiction). It must still
        # surface here as its own 'survives' row, not disappear just
        # because it has no event.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-outcomes-survives', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        title_wikitext = (
            f"{title} ({year})\n\n== Male Deaths ==\n"
            f"* [[{actor_name}]] [''Hero'']: He survives to the end credits.\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES "
            "('pytest-outcomes-survives', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-outcomes-survives")
            result = populate_claims(pg_conn, "pytest-outcomes-survives", resolution["resolved_person_pages"])
            assert result["death_events_inserted"] == 0   # no depicted death -- no event at all

            cur.execute(
                "SELECT outcome, certainty FROM cinemorgue.outcomes WHERE nconst=%s AND tconst=%s",
                (nconst, tconst),
            )
            assert cur.fetchone() == ("survives", None)
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-survives')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-survives')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-survives'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-outcomes-survives'")
            pg_conn.commit()

    def test_quarantined_composite_is_ambiguous_not_dies(self, pg_conn):
        # Tales of Terror pattern: a never-split composite must not
        # surface as a confident 'dies' just because outcome_claimed
        # says so -- it stays 'ambiguous' pending review.
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT p.nconst, p.primary_name, t.tconst, t.primary_title, t.start_year "
            "FROM core.title_principals pr JOIN core.persons p ON p.nconst = pr.nconst "
            "JOIN core.titles t ON t.tconst = pr.tconst WHERE pr.category IN ('actor','actress') "
            "AND NOT EXISTS (SELECT 1 FROM cinemorgue.outcome_claims oc "
            "WHERE oc.nconst = p.nconst AND oc.tconst = t.tconst) LIMIT 1",
        )
        nconst, actor_name, tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-outcomes-ambiguous', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        title_wikitext = f"{title} ({year})\n\n== Male Deaths ==\n* [[{actor_name}]] [X/Y/Z]\n"
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES "
            "('pytest-outcomes-ambiguous', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-outcomes-ambiguous")
            populate_claims(pg_conn, "pytest-outcomes-ambiguous", resolution["resolved_person_pages"])

            cur.execute(
                "SELECT outcome FROM cinemorgue.outcomes WHERE nconst=%s AND tconst=%s", (nconst, tconst),
            )
            assert cur.fetchone()[0] == "ambiguous"
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-ambiguous')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-ambiguous')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-ambiguous'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-outcomes-ambiguous'")
            pg_conn.commit()

    def test_unresolved_mention_appears_with_null_nconst(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles LIMIT 1")
        tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-outcomes-unresolved', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        title_wikitext = (
            f"{title} ({year})\n\n== Male Deaths ==\n"
            f"* [[Definitely Not A Real Person Xyz789]] [''Nobody'']\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES "
            "('pytest-outcomes-unresolved', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-outcomes-unresolved")
            populate_claims(pg_conn, "pytest-outcomes-unresolved", resolution["resolved_person_pages"])

            cur.execute(
                "SELECT nconst, outcome, character_name FROM cinemorgue.outcomes "
                "WHERE tconst=%s AND outcome='unresolved_identity'", (tconst,),
            )
            assert cur.fetchone() == (None, "unresolved_identity", "Nobody")
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-unresolved')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-unresolved')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-outcomes-unresolved'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-outcomes-unresolved'")
            pg_conn.commit()

    def test_one_actors_filmography_splits_cleanly_across_outcome_states(self, pg_conn):
        # The concrete query shape the view exists for: one actor's
        # filmography split cleanly into dies / survives / no_actor_
        # specific_evidence / no_death_information -- self-contained
        # (this used to depend on Vincent Price's real data being
        # present, which meant the whole check was skipped whenever it
        # wasn't -- these are real behaviors worth covering every run).
        cur = pg_conn.cursor()
        nconst = "nm9099020"
        other_nconst = "nm9099021"
        cur.execute(
            "INSERT INTO core.persons (nconst, primary_name, snapshot_id) VALUES (%s, 'Fixture Fate Actor', "
            "'fixture-snapshot'), (%s, 'Fixture Other Actor', 'fixture-snapshot')", (nconst, other_nconst),
        )
        # Credit the actor on the 'dies', 'survives', and 'no_actor_
        # specific_evidence' titles; the other actor on the last one
        # too (whose claim belongs to them, not the fixture actor) and
        # alone on tt9000009 (credited, but with no claims at all --
        # what makes it a real 'no_death_information' row).
        cur.execute(
            "INSERT INTO core.title_principals (tconst, ordering, nconst, category) VALUES "
            "('tt9000006', 91, %s, 'actor'), ('tt9000007', 91, %s, 'actor'), "
            "('tt9000008', 91, %s, 'actor'), ('tt9000008', 92, %s, 'actor'), "
            "('tt9000009', 91, %s, 'actor')",
            (nconst, nconst, nconst, other_nconst, other_nconst),
        )
        cur.execute(
            "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='matched_checked' "
            "WHERE tconst IN ('tt9000006', 'tt9000007', 'tt9000008', 'tt9000009')",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, downloaded_at) "
            "VALUES ('outcomes-fixture', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )

        def _insert_death_event(tconst, claim_nconst, character, outcome):
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES ('outcomes-fixture', %s, %s, 'title', 0, 'x', 'x') "
                "RETURNING id", (tconst, tconst),
            )
            page_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
                "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, %s, %s, 'x') RETURNING claim_id",
                (page_id, tconst, claim_nconst, character, outcome),
            )
            claim_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, canonical_outcome) "
                "VALUES (%s, %s, %s, %s, %s)", (claim_id, claim_nconst, tconst, character, outcome),
            )

        _insert_death_event("tt9000006", nconst, "Someone", "dies")
        _insert_death_event("tt9000007", nconst, "Someone Else", "survives")
        # tt9000008: a claim exists, but about the OTHER actor, not this one.
        _insert_death_event("tt9000008", other_nconst, "A Different Character", "dies")
        # tt9000009: matched_checked but genuinely zero claims for anyone.

        cur.execute(
            "SELECT tconst FROM cinemorgue.outcomes WHERE nconst = %s AND outcome = 'dies'", (nconst,),
        )
        assert cur.fetchone()[0] == "tt9000006"

        cur.execute(
            "SELECT tconst FROM cinemorgue.outcomes WHERE nconst = %s AND outcome = 'survives'", (nconst,),
        )
        assert cur.fetchone()[0] == "tt9000007"

        # tt9000008's page was checked and doesn't list this actor --
        # but the title DOES have claims about another actor, so this
        # is 'no_actor_specific_evidence', not a bare "nothing found".
        cur.execute(
            "SELECT tconst FROM cinemorgue.outcomes WHERE nconst = %s AND outcome = 'no_actor_specific_evidence'",
            (nconst,),
        )
        assert cur.fetchone()[0] == "tt9000008"

        # no_death_information (checked, genuinely zero claims for
        # anyone) for tt9000009.
        cur.execute(
            "SELECT count(*) FROM cinemorgue.outcomes WHERE tconst = 'tt9000009' AND outcome = 'no_death_information'",
        )
        assert cur.fetchone()[0] > 0

        # not_checked must never appear for a title this test actually
        # attempted (tt9000006/7/8/9, all set to matched_checked above)
        # -- scoped to those rather than checked globally, since other
        # seed titles this test doesn't own may genuinely still be at
        # 'not_attempted' depending on what ran earlier in the suite,
        # and that's not this test's concern.
        cur.execute(
            "SELECT count(*) FROM cinemorgue.outcomes WHERE outcome = 'not_checked' "
            "AND tconst IN ('tt9000006', 'tt9000007', 'tt9000008', 'tt9000009')",
        )
        assert cur.fetchone()[0] == 0

        # dies and survives must never overlap for the same title
        cur.execute(
            "SELECT count(*) FROM cinemorgue.outcomes WHERE nconst = %s "
            "AND tconst IN (SELECT tconst FROM cinemorgue.outcomes WHERE nconst = %s AND outcome = 'dies') "
            "AND outcome = 'survives'", (nconst, nconst),
        )
        assert cur.fetchone()[0] == 0


@requires_pg
class TestUnresolvedMentionsStayVisible:
    def test_unmatched_actor_name_recorded_not_silently_dropped(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT tconst, primary_title, start_year FROM core.titles LIMIT 1")
        tconst, title, year = cur.fetchone()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-unresolved', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        title_wikitext = (
            f"{title} ({year})\n\n== Male Deaths ==\n"
            f"* [[Definitely Not A Real Person Xyz123]] [''Nobody'']\n"
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-unresolved', 't1', %s, 'title', 0, %s, 'x')",
            (f"{title} ({year})", title_wikitext),
        )
        pg_conn.commit()
        try:
            resolution = resolve_all_pages(pg_conn, "pytest-unresolved")
            result = populate_claims(pg_conn, "pytest-unresolved", resolution["resolved_person_pages"])
            assert result["unresolved_mentions_recorded"] == 1

            cur.execute(
                "SELECT mentioned_name, character_name FROM cinemorgue.unresolved_mentions um "
                "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
                "WHERE sp.snapshot_id = 'pytest-unresolved'",
            )
            assert cur.fetchone() == ("Definitely Not A Real Person Xyz123", "Nobody")
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-unresolved')",
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-unresolved')",
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = 'pytest-unresolved'")
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = 'pytest-unresolved'")
            pg_conn.commit()

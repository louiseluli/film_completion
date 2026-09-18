import os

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

pg_available = bool(os.environ.get("FILM_COMPLETION_PG_ADMIN_PASSWORD"))
requires_pg = pytest.mark.skipif(not pg_available, reason="requires a live film_completion_v2 connection")


@pytest.fixture
def pg_conn():
    import psycopg2

    conn = psycopg2.connect(
        f"dbname=film_completion_v2 user=film_completion_admin host=localhost "
        f"password={os.environ['FILM_COMPLETION_PG_ADMIN_PASSWORD']}"
    )
    yield conn
    conn.rollback()
    conn.close()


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

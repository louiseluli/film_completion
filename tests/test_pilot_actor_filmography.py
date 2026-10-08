import pytest

from pilot.actor_filmography import classify_event, classify_film_outcome, filter_filmography, get_actor_filmography
from tests.conftest import requires_pg


def _event(canonical_outcome, finality, certainty="confirmed", death_depiction=None, character_name="Someone"):
    return {
        "character_name": character_name, "canonical_outcome": canonical_outcome, "finality": finality,
        "certainty": certainty, "presentation": None, "death_depiction": death_depiction,
    }


class TestClassifyEvent:
    def test_plain_death_tags_documented_death_only(self):
        e = _event("dies", "permanent", death_depiction="permanent_death")
        assert classify_event(e) == {"documented_death"}

    def test_reversed_death_tags_both_documented_death_and_revival(self):
        # The core bug this round fixes: canonical_outcome for a
        # reversed death is already 'survives' (what happens by the
        # story's end), so "documented_death" must come from
        # death_depiction, not canonical_outcome, or a death that was
        # later reversed silently stops being a documented death at all.
        e = _event("survives", "reversed", death_depiction="temporary_or_reversed_death")
        assert classify_event(e) == {"documented_death", "death_then_revival"}

    def test_explicit_survival_with_nothing_depicted(self):
        e = _event("survives", "unknown", death_depiction=None)
        assert classify_event(e) == {"explicit_survival"}

    def test_disputed_certainty_is_additive_not_exclusive(self):
        e = _event("dies", "permanent", certainty="disputed", death_depiction="permanent_death")
        assert classify_event(e) == {"documented_death", "conflicting_evidence"}


class TestClassifyFilmOutcome:
    def test_no_events_falls_back_to_title_coverage(self):
        assert classify_film_outcome("complete", [])["tags"] == ["checked_no_death_info"]
        assert classify_film_outcome("incomplete_unresolved_people", [])["tags"] == ["unresolved_identity"]
        assert classify_film_outcome("not_checked", [])["tags"] == ["not_checked"]

    def test_death_then_revival_never_hides_the_documented_death(self):
        # Filtering for documented_death must still find a death that
        # was later reversed -- this is the regression for the exact
        # bug the prior checkpoint had (revival silently overriding
        # "a death occurred" for the whole film).
        events = [_event("survives", "reversed", death_depiction="temporary_or_reversed_death")]
        result = classify_film_outcome("complete", events)
        assert set(result["tags"]) == {"documented_death", "death_then_revival"}
        assert result["primary"] == "death_then_revival"

    def test_multiple_characters_with_different_outcomes_both_retained(self):
        # One actor, two distinct characters in the same film: one
        # just dies, the other has an unrelated reversed death. Both
        # facts must be visible at the film level, and each
        # character's own event keeps its own distinct tags --
        # nothing here infers which happened "first" from event order.
        events = [
            _event("dies", "permanent", death_depiction="permanent_death", character_name="Guard"),
            _event("survives", "reversed", death_depiction="temporary_or_reversed_death", character_name="Ghost"),
        ]
        result = classify_film_outcome("complete", events)
        assert set(result["tags"]) == {"documented_death", "death_then_revival"}
        per_char = {e["character_name"]: set(e["tags"]) for e in result["per_character"]}
        assert per_char["Guard"] == {"documented_death"}
        assert per_char["Ghost"] == {"documented_death", "death_then_revival"}

    def test_revival_then_later_permanent_death_across_two_events_preserves_both_facts(self):
        # Models a character whose arc spans two recorded events (e.g.
        # imperfect clustering, or two distinct stages Cinemorgue
        # tracked separately): a first death/revival, and a second,
        # unrelated permanent death. Both the revival and the
        # permanent-death facts must survive the aggregation -- the
        # film is correctly BOTH death_then_revival and documented_death,
        # never silently just one or the other. No chronology is
        # inferred from which event came first in the list.
        events = [
            _event("survives", "reversed", death_depiction="temporary_or_reversed_death", character_name="Zombie"),
            _event("dies", "permanent", death_depiction="permanent_death", character_name="Zombie"),
        ]
        result = classify_film_outcome("complete", events)
        assert set(result["tags"]) == {"documented_death", "death_then_revival"}

    def test_disputed_event_does_not_erase_an_unrelated_characters_clean_outcome(self):
        events = [
            _event("dies", "permanent", certainty="disputed", death_depiction="permanent_death", character_name="A"),
            _event("survives", "unknown", death_depiction=None, character_name="B"),
        ]
        result = classify_film_outcome("complete", events)
        assert set(result["tags"]) == {"documented_death", "conflicting_evidence", "explicit_survival"}
        per_char = {e["character_name"]: set(e["tags"]) for e in result["per_character"]}
        assert per_char["A"] == {"documented_death", "conflicting_evidence"}
        assert per_char["B"] == {"explicit_survival"}

    def test_primary_tag_is_only_for_compact_display_full_set_still_present(self):
        events = [_event("dies", "permanent", certainty="disputed", death_depiction="permanent_death")]
        result = classify_film_outcome("complete", events)
        assert result["primary"] == "conflicting_evidence"
        assert "documented_death" in result["tags"]   # not hidden just because primary picked something else


class TestFilterFilmography:
    FILMS = [
        {"tconst": "tt1", "start_year": 1935, "genres": ["Horror"], "directors": ["James Whale"],
         "is_watched": True, "outcome_tags": ["documented_death"]},
        {"tconst": "tt2", "start_year": 1941, "genres": ["Drama"], "directors": ["Orson Welles"],
         "is_watched": False, "outcome_tags": ["explicit_survival"]},
        {"tconst": "tt3", "start_year": 1953, "genres": ["Horror", "Sci-Fi"], "directors": ["Eugène Lourié"],
         "is_watched": False, "outcome_tags": ["not_checked"]},
        {"tconst": "tt4", "start_year": 1970, "genres": ["Horror"], "directors": ["Gordon Hessler"],
         "is_watched": True, "outcome_tags": ["documented_death", "death_then_revival"]},
    ]

    def test_status_watched(self):
        assert {f["tconst"] for f in filter_filmography(self.FILMS, status="watched")} == {"tt1", "tt4"}

    def test_status_unwatched(self):
        assert {f["tconst"] for f in filter_filmography(self.FILMS, status="unwatched")} == {"tt2", "tt3"}

    def test_decade_filter(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, decade=1930)] == ["tt1"]

    def test_year_filter(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, year=1953)] == ["tt3"]

    def test_genre_filter(self):
        assert {f["tconst"] for f in filter_filmography(self.FILMS, genre="Horror")} == {"tt1", "tt3", "tt4"}

    def test_director_filter_case_insensitive_substring(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, director="welles")] == ["tt2"]

    def test_documented_death_filter_also_finds_a_death_later_reversed(self):
        # tt4 is tagged BOTH documented_death and death_then_revival --
        # the documented_death filter must still surface it.
        assert {f["tconst"] for f in filter_filmography(self.FILMS, outcome_state="documented_death")} == {"tt1", "tt4"}

    def test_death_then_revival_filter_finds_only_the_reversed_one(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, outcome_state="death_then_revival")] == ["tt4"]

    def test_filters_combine_with_and(self):
        result = filter_filmography(self.FILMS, status="all", genre="Horror", decade=1950)
        assert [f["tconst"] for f in result] == ["tt3"]

    def test_no_filters_returns_everything(self):
        assert len(filter_filmography(self.FILMS)) == 4


@requires_pg
class TestGetActorFilmographyIntegration:
    def _cleanup(self, cur, nconst, tconst, snapshot_id=None):
        for _ in range(10):
            cur.execute(
                "DELETE FROM personal.identity_corrections c WHERE c.tconst=%s "
                "AND NOT EXISTS (SELECT 1 FROM personal.identity_corrections c2 "
                "WHERE c2.supersedes_correction_id = c.correction_id)", (tconst,),
            )
            if cur.rowcount == 0:
                break
        cur.execute("DELETE FROM cinemorgue.person_identity_candidates WHERE tconst=%s", (tconst,))
        cur.execute("DELETE FROM enrichment.wikidata_cast_statements WHERE tconst=%s AND nconst=%s", (tconst, nconst))
        cur.execute(
            "DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN "
            "(SELECT claim_id FROM cinemorgue.outcome_claims WHERE tconst=%s AND nconst=%s)", (tconst, nconst),
        )
        cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst=%s AND nconst=%s", (tconst, nconst))
        cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst=%s AND nconst=%s", (tconst, nconst))
        if snapshot_id:
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
        cur.connection.commit()

    def test_title_principals_credit_included_with_provenance_and_no_death_info(self, pg_conn):
        # tt9000001's fixture principals include nm9000001 ("Fixture
        # Actor One") -- no death_events row exists for this pair, so
        # this exercises membership WITHOUT any death coverage, and
        # the not-checked/no-info fallback path.
        cur = pg_conn.cursor()
        try:
            films = get_actor_filmography(cur, "nm9000001")
            film = next(f for f in films if f["tconst"] == "tt9000001")
            assert film["provenance"] == ["imdb_title_principals"]
            assert film["events"] == []
            assert film["outcome_tags"] in (["not_checked"], ["unresolved_identity"], ["checked_no_death_info"])
        finally:
            self._cleanup(cur, "nm9000001", "tt9000001")

    def test_confirmed_identity_correction_adds_a_film_imdb_principals_never_covered(self, pg_conn):
        cur = pg_conn.cursor()
        from pilot.identity_review import confirm_identity

        cur.execute(
            "SELECT 1 FROM core.title_principals WHERE tconst='tt9000002' AND nconst='nm9000001'",
        )
        assert cur.fetchone() is None  # confirmed precondition: not already a principal there

        correction_id = confirm_identity(cur, "Fixture Background Mention", "tt9000002", "nm9000001")
        pg_conn.commit()
        try:
            films = get_actor_filmography(cur, "nm9000001")
            film = next((f for f in films if f["tconst"] == "tt9000002"), None)
            assert film is not None
            assert film["provenance"] == ["confirmed_identity_correction"]
        finally:
            from pilot.identity_review import undo_correction

            undo_correction(cur, correction_id)
            pg_conn.commit()
            self._cleanup(cur, "nm9000001", "tt9000002")

    def test_wikidata_cast_statement_alone_adds_a_film_with_no_identity_correction_at_all(self, pg_conn):
        # The point 2 fix: an identifier-verified Wikidata cast
        # statement must add a film to the filmography on its own --
        # no Cinemorgue mention, no identity_corrections row, no
        # death_events row required at all.
        cur = pg_conn.cursor()
        from pipeline.postgres.wikidata_cast_resolve import persist_cast_statements

        binding = {
            "film": {"value": "http://www.wikidata.org/entity/Q1"},
            "cast": {"value": "http://www.wikidata.org/entity/Q100"},
            "castLabel": {"value": "Fixture Wikidata-Only Actor"},
            "rank": {"value": "http://wikiba.se/ontology#NormalRank"},
            "imdbId": {"value": "nm9000001"},
        }
        persist_cast_statements(pg_conn, [binding], {"Q1": "tt9000003"}, "pytest-filmography")
        try:
            films = get_actor_filmography(cur, "nm9000001")
            film = next((f for f in films if f["tconst"] == "tt9000003"), None)
            assert film is not None
            assert film["provenance"] == ["wikidata_cast_statement"]
            assert film["events"] == []
        finally:
            self._cleanup(cur, "nm9000001", "tt9000003")

    def test_death_event_drives_the_films_outcome_tags(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-actor-filmography"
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
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, 'nm9000001', 'tt9000001', 'Some Role', "
            "'dies', 'Fixture excerpt text.') RETURNING claim_id", (page_id,),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, "
            "certainty, finality, canonical_outcome, death_depiction) VALUES (%s, 'nm9000001', 'tt9000001', "
            "'Some Role', 'dies', 'confirmed', 'permanent', 'dies', 'permanent_death') RETURNING event_id",
            (claim_id,),
        )
        pg_conn.commit()
        try:
            films = get_actor_filmography(cur, "nm9000001")
            film = next(f for f in films if f["tconst"] == "tt9000001")
            assert film["outcome_tags"] == ["documented_death"]
            assert len(film["events"]) == 1
            assert film["events"][0]["character_name"] == "Some Role"
            assert film["events"][0]["tags"] == ["documented_death"]
        finally:
            self._cleanup(cur, "nm9000001", "tt9000001", snapshot_id=snapshot_id)

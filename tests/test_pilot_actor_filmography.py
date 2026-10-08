import pytest

from pilot.actor_filmography import classify_film_outcome, filter_filmography, get_actor_filmography
from tests.conftest import requires_pg


class TestClassifyFilmOutcome:
    def test_disputed_certainty_wins_over_everything_else(self):
        events = [{"canonical_outcome": "dies", "finality": "permanent", "certainty": "disputed"}]
        assert classify_film_outcome("complete", events) == "conflicting_evidence"

    def test_reversed_finality_is_death_then_revival_not_survival(self):
        events = [{"canonical_outcome": "survives", "finality": "reversed", "certainty": "confirmed"}]
        assert classify_film_outcome("complete", events) == "death_then_revival"

    def test_plain_death_is_documented_death(self):
        events = [{"canonical_outcome": "dies", "finality": "permanent", "certainty": "confirmed"}]
        assert classify_film_outcome("complete", events) == "documented_death"

    def test_explicit_survives_with_no_revival_is_explicit_survival(self):
        events = [{"canonical_outcome": "survives", "finality": "unknown", "certainty": "confirmed"}]
        assert classify_film_outcome("complete", events) == "explicit_survival"

    def test_no_events_but_title_fully_checked_is_checked_no_death_info(self):
        assert classify_film_outcome("complete", []) == "checked_no_death_info"
        assert classify_film_outcome("page_matched_no_death_information", []) == "checked_no_death_info"

    def test_no_events_and_title_has_unresolved_identity_gap(self):
        assert classify_film_outcome("incomplete_unresolved_people", []) == "unresolved_identity"
        assert classify_film_outcome("manual_review", []) == "unresolved_identity"

    def test_no_events_and_title_never_checked(self):
        assert classify_film_outcome("not_checked", []) == "not_checked"
        assert classify_film_outcome("source_absent", []) == "not_checked"

    def test_one_event_dying_and_another_reversed_prioritizes_revival_over_plain_death(self):
        # A dual-role actor: one character dies for good, another is
        # revived -- the revival state is more informative (it's the
        # one most easily misread as "doesn't die"), so it wins.
        events = [
            {"canonical_outcome": "dies", "finality": "permanent", "certainty": "confirmed"},
            {"canonical_outcome": "survives", "finality": "reversed", "certainty": "confirmed"},
        ]
        assert classify_film_outcome("complete", events) == "death_then_revival"


class TestFilterFilmography:
    FILMS = [
        {"tconst": "tt1", "start_year": 1935, "genres": ["Horror"], "directors": ["James Whale"],
         "is_watched": True, "outcome_state": "documented_death"},
        {"tconst": "tt2", "start_year": 1941, "genres": ["Drama"], "directors": ["Orson Welles"],
         "is_watched": False, "outcome_state": "explicit_survival"},
        {"tconst": "tt3", "start_year": 1953, "genres": ["Horror", "Sci-Fi"], "directors": ["Eugène Lourié"],
         "is_watched": False, "outcome_state": "not_checked"},
    ]

    def test_status_watched(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, status="watched")] == ["tt1"]

    def test_status_unwatched(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, status="unwatched")] == ["tt2", "tt3"]

    def test_decade_filter(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, decade=1930)] == ["tt1"]

    def test_year_filter(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, year=1953)] == ["tt3"]

    def test_genre_filter(self):
        assert {f["tconst"] for f in filter_filmography(self.FILMS, genre="Horror")} == {"tt1", "tt3"}

    def test_director_filter_case_insensitive_substring(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, director="welles")] == ["tt2"]

    def test_outcome_state_filter(self):
        assert [f["tconst"] for f in filter_filmography(self.FILMS, outcome_state="not_checked")] == ["tt3"]

    def test_filters_combine_with_and(self):
        result = filter_filmography(self.FILMS, status="all", genre="Horror", decade=1950)
        assert [f["tconst"] for f in result] == ["tt3"]

    def test_no_filters_returns_everything(self):
        assert len(filter_filmography(self.FILMS)) == 3


@requires_pg
class TestGetActorFilmographyIntegration:
    def _cleanup(self, cur, nconst, tconst, snapshot_id=None):
        # Scoped by (mentioned_name, tconst) rather than nconst: an
        # undo row supersedes a confirm row without itself carrying
        # nconst (resolution='left_unresolved' never sets one), so an
        # nconst-scoped delete can leave a superseding row behind and
        # trip the self-referencing FK on the row it still points at.
        for _ in range(10):
            cur.execute(
                "DELETE FROM personal.identity_corrections c WHERE c.tconst=%s "
                "AND NOT EXISTS (SELECT 1 FROM personal.identity_corrections c2 "
                "WHERE c2.supersedes_correction_id = c.correction_id)", (tconst,),
            )
            if cur.rowcount == 0:
                break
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

    def test_title_principals_credit_included_with_provenance(self, pg_conn):
        # tt9000001's fixture principals include nm9000001 ("Fixture
        # Actor One") per the seed file.
        cur = pg_conn.cursor()
        try:
            films = get_actor_filmography(cur, "nm9000001")
            film = next(f for f in films if f["tconst"] == "tt9000001")
            assert film["provenance"] == ["imdb_title_principals"]
            assert film["outcome_state"] == "not_checked"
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

    def test_death_event_drives_the_films_outcome_state(self, pg_conn):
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
            "certainty, finality, canonical_outcome) VALUES (%s, 'nm9000001', 'tt9000001', 'Some Role', "
            "'dies', 'confirmed', 'permanent', 'dies') RETURNING event_id",
            (claim_id,),
        )
        pg_conn.commit()
        try:
            films = get_actor_filmography(cur, "nm9000001")
            film = next(f for f in films if f["tconst"] == "tt9000001")
            assert film["outcome_state"] == "documented_death"
            assert len(film["events"]) == 1
            assert film["events"][0]["character_name"] == "Some Role"
        finally:
            self._cleanup(cur, "nm9000001", "tt9000001", snapshot_id=snapshot_id)

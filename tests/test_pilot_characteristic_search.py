import pytest

from pilot.character_evidence import create_character, save_assessment, set_protagonist_set_review
from pilot.characteristic_search import (
    CharacteristicSearchError,
    SOURCED_SUBTYPES,
    search_titles,
)
from tests.conftest import requires_pg

FIXTURE_TCONSTS = ["tt9000001", "tt9000002", "tt9000003", "tt9000004", "tt9000005", "tt9000006"]


@requires_pg
class TestCharacteristicSearch:
    def _cleanup(self, cur):
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (FIXTURE_TCONSTS,))
        cur.execute("DELETE FROM enrichment.wikidata_genres WHERE tconst = ANY(%s)", (FIXTURE_TCONSTS,))
        cur.execute("DELETE FROM enrichment.tmdb_detail WHERE tconst = ANY(%s)", (FIXTURE_TCONSTS,))
        cur.connection.commit()

    def test_no_filters_raises(self, pg_conn):
        cur = pg_conn.cursor()
        with pytest.raises(CharacteristicSearchError, match="at least one filter"):
            search_titles(cur)

    def test_invalid_status_raises(self, pg_conn):
        cur = pg_conn.cursor()
        with pytest.raises(CharacteristicSearchError, match="status must be one of"):
            search_titles(cur, imdb_genres=["Horror"], status="kinda-watched")

    def test_unknown_sourced_subtype_raises(self, pg_conn):
        cur = pg_conn.cursor()
        with pytest.raises(CharacteristicSearchError, match="Unknown sourced subtype"):
            search_titles(cur, sourced_subtypes=["not_a_real_subtype"], status="all")

    def test_person_search_distinguishes_credit_role(self, pg_conn):
        # nm9000006 ("Fixture Director One") directs tt9000001 -- a
        # search for them specifically AS AN ACTOR must not match that
        # credit; a search for them as a director must.
        cur = pg_conn.cursor()
        try:
            as_actor = search_titles(cur, person_nconst="nm9000006", person_roles=["actor"], status="all")
            assert as_actor["total_matched"] == 0

            as_director = search_titles(cur, person_nconst="nm9000006", person_roles=["director"], status="all")
            assert "tt9000001" in {r["tconst"] for r in as_director["results"]}
            match = next(r for r in as_director["results"] if r["tconst"] == "tt9000001")
            assert any("director" in reason for reason in match["match_reasons"])
        finally:
            self._cleanup(cur)

    def test_imdb_genre_filter_with_match_reason(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Horror',0)")
        cur.connection.commit()
        try:
            result = search_titles(cur, imdb_genres=["Horror"], status="all")
            assert "tt9000001" in {r["tconst"] for r in result["results"]}
            match = next(r for r in result["results"] if r["tconst"] == "tt9000001")
            assert match["match_reasons"] == ["IMDb genre: Horror"]
        finally:
            self._cleanup(cur)

    def test_sourced_subtype_never_matches_from_broad_genre_alone(self, pg_conn):
        # tt9000001 has the broad "Comedy" IMDb genre but NO Wikidata
        # screwball-comedy genre claim -- it must not appear in a
        # screwball_comedy search just because it's a comedy.
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Comedy',0)")
        cur.connection.commit()
        try:
            result = search_titles(cur, sourced_subtypes=["screwball_comedy"], status="all")
            assert "tt9000001" not in {r["tconst"] for r in result["results"]}
        finally:
            self._cleanup(cur)

    def test_sourced_subtype_matches_with_real_wikidata_evidence(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt9000002', 'Q248583', 'screwball comedy film')",
        )
        cur.connection.commit()
        try:
            result = search_titles(cur, sourced_subtypes=["screwball_comedy"], status="all")
            assert {r["tconst"] for r in result["results"]} == {"tt9000002"}
            match = result["results"][0]
            assert "Wikidata-sourced screwball comedy film (wdt:P136=wd:Q248583)" in match["match_reasons"]
        finally:
            self._cleanup(cur)

    def test_time_travel_subtype_covers_both_qids(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.wikidata_genres (tconst, genre_qid, genre_label) VALUES "
            "('tt9000001', 'Q104765957', 'time-travel film'), ('tt9000002', 'Q182154', 'time travel')",
        )
        cur.connection.commit()
        try:
            result = search_titles(cur, sourced_subtypes=["time_travel"], status="all")
            assert {r["tconst"] for r in result["results"]} == {"tt9000001", "tt9000002"}
        finally:
            self._cleanup(cur)

    def test_combined_filters_are_anded_across_categories(self, pg_conn):
        # tt9000001 has Horror genre; tt9000002 has the screwball claim
        # but not Horror -- requesting BOTH filters must match neither
        # alone, only a title satisfying both (none here).
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Horror',0)")
        cur.execute(
            "INSERT INTO enrichment.wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt9000002', 'Q248583', 'screwball comedy film')",
        )
        cur.connection.commit()
        try:
            result = search_titles(cur, imdb_genres=["Horror"], sourced_subtypes=["screwball_comedy"], status="all")
            assert result["total_matched"] == 0

            # Now give tt9000001 BOTH -- it should be the only match.
            cur.execute(
                "INSERT INTO enrichment.wikidata_genres (tconst, genre_qid, genre_label) "
                "VALUES ('tt9000001', 'Q248583', 'screwball comedy film')",
            )
            cur.connection.commit()
            result = search_titles(cur, imdb_genres=["Horror"], sourced_subtypes=["screwball_comedy"], status="all")
            assert {r["tconst"] for r in result["results"]} == {"tt9000001"}
            match = result["results"][0]
            assert "IMDb genre: Horror" in match["match_reasons"]
            assert any("screwball" in r for r in match["match_reasons"])
        finally:
            self._cleanup(cur)

    def test_decade_filter(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            # Fixture titles are 1985, 1994, 2001, 2012, 2020, 1968.
            result = search_titles(cur, decade=1980, status="all")
            assert {r["tconst"] for r in result["results"]} == {"tt9000001"}
        finally:
            self._cleanup(cur)

    def test_language_filter(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.tmdb_detail (tconst, original_language) VALUES ('tt9000001', 'fr')",
        )
        cur.connection.commit()
        try:
            result = search_titles(cur, language="fr", status="all")
            assert {r["tconst"] for r in result["results"]} == {"tt9000001"}
        finally:
            self._cleanup(cur)

    def test_status_filter_respects_ledger(self, pg_conn, monkeypatch):
        import pilot.watched_membership as wm
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-charsearch@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        monkeypatch.setattr(wm, "PILOT_USER_ID", user_id)
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Horror',0), ('tt9000004','Horror',0)")
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (%s, 'tt9000001', now(), 'watched', 'fixture')", (user_id,),
        )
        cur.connection.commit()
        try:
            watched = search_titles(cur, imdb_genres=["Horror"], status="watched")
            assert {r["tconst"] for r in watched["results"]} == {"tt9000001"}
            unwatched = search_titles(cur, imdb_genres=["Horror"], status="unwatched")
            assert {r["tconst"] for r in unwatched["results"]} == {"tt9000004"}
        finally:
            cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
            cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
            cur.connection.commit()
            self._cleanup(cur)

    def _cleanup_characters(self, cur, tconsts):
        cur.execute(
            "DELETE FROM personal.character_assessments WHERE character_id IN "
            "(SELECT character_id FROM personal.characters WHERE tconst = ANY(%s))", (tconsts,),
        )
        cur.execute("DELETE FROM personal.characters WHERE tconst = ANY(%s)", (tconsts,))
        cur.execute("DELETE FROM personal.title_protagonist_set_review WHERE tconst = ANY(%s)", (tconsts,))
        cur.connection.commit()

    def test_ending_survives_alone_is_a_valid_filter(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, "tt9000001", "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="survives", review_status="reviewed")
            set_protagonist_set_review(cur, "tt9000001", True)
            pg_conn.commit()
            result = search_titles(cur, ending_survives=True, status="all")
            assert "tt9000001" in {r["tconst"] for r in result["results"]}
        finally:
            self._cleanup_characters(cur, ["tt9000001"])

    def test_ending_survives_combined_with_genre_filter(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Horror',0)")
        try:
            cid = create_character(cur, "tt9000001", "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="survives", review_status="reviewed")
            set_protagonist_set_review(cur, "tt9000001", True)
            # tt9000002 is also Horror but has no review at all -- must
            # not appear in confirmed results, only (if at all) unresolved.
            cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000002','Horror',0)")
            pg_conn.commit()
            result = search_titles(cur, imdb_genres=["Horror"], ending_survives=True, status="all")
            assert {r["tconst"] for r in result["results"]} == {"tt9000001"}
            assert "tt9000002" in {r["tconst"] for r in result["unresolved_possibilities"]}
        finally:
            cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (["tt9000001", "tt9000002"],))
            self._cleanup_characters(cur, ["tt9000001", "tt9000002"])

    def test_documented_non_match_appears_in_its_own_category(self, pg_conn):
        # A reviewed, evidenced, undisputed DEAD protagonist must never
        # be lumped into unresolved_possibilities -- it's a confirmed
        # verdict (just a negative one), reported separately.
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Horror',0)")
        try:
            cid = create_character(cur, "tt9000001", "Hero")
            save_assessment(cur, cid, "protagonist", "dead", evidence="dies at the end", review_status="reviewed")
            set_protagonist_set_review(cur, "tt9000001", True)
            pg_conn.commit()
            result = search_titles(cur, imdb_genres=["Horror"], ending_survives=True, status="all")
            assert result["results"] == []
            assert "tt9000001" in {r["tconst"] for r in result["documented_non_matches"]}
            assert "tt9000001" not in {r["tconst"] for r in result["unresolved_possibilities"]}
        finally:
            cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst='tt9000001'")
            self._cleanup_characters(cur, ["tt9000001"])

    def test_reveal_spoilers_controls_evidence_detail(self, pg_conn):
        cur = pg_conn.cursor()
        try:
            cid = create_character(cur, "tt9000001", "Hero")
            save_assessment(cur, cid, "protagonist", "alive", evidence="survives at the end", review_status="reviewed")
            set_protagonist_set_review(cur, "tt9000001", True)
            pg_conn.commit()

            hidden = search_titles(cur, ending_survives=True, status="all")
            assert "survival_evidence" not in hidden["results"][0]
            assert "Hero" not in hidden["results"][0]["match_reasons"][-1]

            revealed = search_titles(cur, ending_survives=True, reveal_spoilers=True, status="all")
            assert "survival_evidence" in revealed["results"][0]
            assert revealed["results"][0]["survival_evidence"][0]["name"] == "Hero"
        finally:
            self._cleanup_characters(cur, ["tt9000001"])

    def test_unresolved_possibilities_only_present_when_filter_used(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000001','Horror',0)")
        cur.connection.commit()
        try:
            result = search_titles(cur, imdb_genres=["Horror"], status="all")
            assert "unresolved_possibilities" not in result
        finally:
            cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst='tt9000001'")
            cur.connection.commit()

    def test_registry_has_the_two_requested_starter_subtypes(self):
        assert "screwball_comedy" in SOURCED_SUBTYPES
        assert "time_travel" in SOURCED_SUBTYPES
        assert SOURCED_SUBTYPES["screwball_comedy"]["wikidata_genre_qids"] == ["Q248583"]
        assert SOURCED_SUBTYPES["time_travel"]["wikidata_genre_qids"] == ["Q104765957", "Q182154"]

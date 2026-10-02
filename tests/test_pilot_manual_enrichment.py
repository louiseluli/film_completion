import pytest

from pilot.manual_enrichment import (
    edit_observation,
    get_current_observations,
    get_current_observations_for_actor,
    get_unresolved_mentions_for_title,
    save_observation,
    search_actors,
    undo_observation,
)
from tests.conftest import requires_pg

TCONST = "tt9000001"


@requires_pg
class TestManualEnrichment:
    @pytest.fixture
    def fixture_user(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-manual@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        pg_conn.commit()
        yield user_id
        cur.execute("DELETE FROM personal.manual_death_observations WHERE user_id=%s", (user_id,))
        cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
        pg_conn.commit()

    def test_save_requires_an_identity_one_way_or_the_other(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        with pytest.raises(ValueError, match="Either nconst or unresolved_actor_name"):
            save_observation(cur, fixture_user, TCONST, outcome="dies")

    def test_save_rejects_unknown_nconst(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        with pytest.raises(ValueError, match="not a known IMDb identity"):
            save_observation(cur, fixture_user, TCONST, nconst="nm9999999999", outcome="dies")

    def test_save_rejects_invalid_outcome(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        with pytest.raises(ValueError, match="outcome must be one of"):
            save_observation(cur, fixture_user, TCONST, nconst="nm9000001", outcome="probably_dies")

    def test_save_with_resolved_identity_and_read_back(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        obs_id = save_observation(
            cur, fixture_user, TCONST, nconst="nm9000001", character_name="Fixture Role",
            outcome="dies", note="Shown in the final act", scene_timestamp="1:42:10",
        )
        current = get_current_observations(cur, TCONST)
        matching = [o for o in current if o["observation_id"] == obs_id]
        assert len(matching) == 1
        assert matching[0]["outcome"] == "dies"
        assert matching[0]["nconst"] == "nm9000001"

    def test_save_unresolved_actor_for_review(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        obs_id = save_observation(
            cur, fixture_user, TCONST, unresolved_actor_name="Someone Not Yet Identified",
            outcome="unclear",
        )
        current = get_current_observations(cur, TCONST)
        matching = [o for o in current if o["observation_id"] == obs_id]
        assert matching[0]["nconst"] is None
        assert matching[0]["unresolved_actor_name"] == "Someone Not Yet Identified"

    def test_edit_creates_a_new_row_and_supersedes_the_old_one(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        obs_id = save_observation(
            cur, fixture_user, TCONST, nconst="nm9000001", character_name="Fixture Role", outcome="unclear",
        )
        new_id = edit_observation(cur, obs_id, outcome="dies", note="Confirmed on rewatch")
        assert new_id != obs_id
        current = get_current_observations(cur, TCONST)
        ids = {o["observation_id"] for o in current}
        assert obs_id not in ids
        assert new_id in ids
        edited = next(o for o in current if o["observation_id"] == new_id)
        assert edited["outcome"] == "dies"
        assert edited["note"] == "Confirmed on rewatch"
        # character_name wasn't touched by the edit -- must carry over
        # from the original, not silently reset to NULL.
        assert edited["character_name"] == "Fixture Role"
        assert edited["action"] == "edit"

    def test_undo_removes_the_lineage_from_current_observations(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        obs_id = save_observation(cur, fixture_user, TCONST, nconst="nm9000001", outcome="dies")
        undo_observation(cur, obs_id)
        current = get_current_observations(cur, TCONST)
        assert obs_id not in {o["observation_id"] for o in current}
        assert all(o.get("nconst") != "nm9000001" or o["observation_id"] != obs_id for o in current)

    def test_undo_then_new_save_reads_as_only_the_new_one(self, pg_conn, fixture_user):
        cur = pg_conn.cursor()
        obs_id = save_observation(cur, fixture_user, TCONST, nconst="nm9000001", outcome="dies")
        undo_observation(cur, obs_id)
        new_id = save_observation(cur, fixture_user, TCONST, nconst="nm9000001", outcome="survives")
        current = get_current_observations(cur, TCONST)
        matching = [o for o in current if o["nconst"] == "nm9000001"]
        assert len(matching) == 1
        assert matching[0]["observation_id"] == new_id
        assert matching[0]["outcome"] == "survives"

    def test_search_actors_prioritizes_cast_members_of_the_given_title(self, pg_conn):
        cur = pg_conn.cursor()
        # tt9000001's fixture cast includes nm9000001/nm9000002 (seed_test_db.sql)
        results = search_actors(cur, "Fixture", tconst=TCONST)
        cast_flags = [r["is_cast_member"] for r in results]
        if any(cast_flags):
            first_cast_idx = cast_flags.index(True)
            assert all(cast_flags[:first_cast_idx + 1]) or first_cast_idx == 0

    def test_observation_survives_a_reconciliation_rerun_that_clears_its_mention(self, pg_conn, fixture_user):
        # Real bug: resolves_unresolved_mention_id originally had the
        # default ON DELETE NO ACTION. populate_title_page_claims_for_titles
        # (and the unscoped populate_claims) DELETE and recompute
        # unresolved_mentions for a title every time they run -- once a
        # manual observation referenced one of those rows, that DELETE
        # would be REJECTED with a foreign key violation, breaking
        # reconciliation for the title entirely. Fixed to ON DELETE SET
        # NULL (migration 040): the observation survives, only its link
        # to that specific mention is cleared.
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-manual-fk-rerun', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-manual-fk-rerun', 't1', 'Fixture Page', "
            "'title', 0, 'x', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'x', 2000, 'title_year_exact', 0.9)",
            (page_id, TCONST),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Rerun Test Actor', 'A Role') RETURNING id", (page_id,),
        )
        mention_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            obs_id = save_observation(
                cur, fixture_user, TCONST, nconst="nm9000001", outcome="unclear",
                resolves_unresolved_mention_id=mention_id,
            )
            # Simulate what a reconciliation re-run's DELETE actually does.
            cur.execute("DELETE FROM cinemorgue.unresolved_mentions WHERE id=%s", (mention_id,))
            pg_conn.commit()

            current = get_current_observations(cur, TCONST)
            matching = next(o for o in current if o["observation_id"] == obs_id)
            assert matching["outcome"] == "unclear"
            assert matching["resolves_unresolved_mention_id"] is None
        finally:
            cur.execute("DELETE FROM cinemorgue.title_matches WHERE source_page_id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-manual-fk-rerun'")
            pg_conn.commit()

    def test_actor_page_shows_observations_across_different_films(self, pg_conn, fixture_user):
        # nm9000002 is cast in both tt9000001 and tt9000002 (seed fixture).
        cur = pg_conn.cursor()
        obs1 = save_observation(cur, fixture_user, "tt9000001", nconst="nm9000002", outcome="dies")
        obs2 = save_observation(cur, fixture_user, "tt9000002", nconst="nm9000002", outcome="survives")
        try:
            actor_obs = get_current_observations_for_actor(cur, "nm9000002")
            ids = {o["observation_id"] for o in actor_obs}
            assert {obs1, obs2} <= ids
            tconsts = {o["tconst"] for o in actor_obs if o["observation_id"] in (obs1, obs2)}
            assert tconsts == {"tt9000001", "tt9000002"}
        finally:
            cur.execute("DELETE FROM personal.manual_death_observations WHERE observation_id IN (%s, %s)", (obs1, obs2))
            pg_conn.commit()

    def test_get_unresolved_mentions_returns_original_text(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES ('pytest-manual-enrich-mentions', 'x.xml', 'deadbeef', 'https://example.com', now())",
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES ('pytest-manual-enrich-mentions', 't1', 'Fixture Page', "
            "'title', 0, 'x', 'x') RETURNING id",
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, %s, 'matched', 'x', 2000, 'title_year_exact', 0.9)",
            (page_id, TCONST),
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Some Unidentified Actor', 'A Role')", (page_id,),
        )
        pg_conn.commit()
        try:
            mentions = get_unresolved_mentions_for_title(cur, TCONST)
            assert any(m["mentioned_name"] == "Some Unidentified Actor" for m in mentions)
        finally:
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id=%s", (page_id,),
            )
            cur.execute("DELETE FROM cinemorgue.title_matches WHERE source_page_id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE id=%s", (page_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id='pytest-manual-enrich-mentions'")
            pg_conn.commit()

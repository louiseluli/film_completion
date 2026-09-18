import os

import pytest

from pipeline.postgres.watch_reactions import (
    MAX_TAGS,
    correct_reaction,
    get_current_reaction,
    get_reaction_history,
    parse_reaction_draft,
    record_reaction,
)


class TestParseReactionDraft:
    def test_the_readme_example_sentence(self):
        text = "I liked it. Great atmosphere and acting, but it was predictable. I'd watch more like this."
        d = parse_reaction_draft(text)
        assert d.overall_feeling == "liked"
        assert d.tags == ["atmosphere", "acting", "predictable"]
        assert d.more_like_this == "yes"
        assert d.free_text == text

    def test_loved_it(self):
        d = parse_reaction_draft("I loved it!")
        assert d.overall_feeling == "loved"

    def test_disliked_it(self):
        d = parse_reaction_draft("I hated it, disliked it a lot.")
        assert d.overall_feeling == "disliked"

    def test_not_for_me(self):
        d = parse_reaction_draft("Well made, but not for me.")
        assert d.overall_feeling == "not_for_me"

    def test_unsure(self):
        d = parse_reaction_draft("I'm unsure how I feel about it.")
        assert d.overall_feeling == "unsure"

    def test_caps_at_three_tags_in_order_of_appearance(self):
        text = "Great music, acting, writing, and visuals throughout."
        d = parse_reaction_draft(text)
        assert len(d.tags) == MAX_TAGS
        assert d.tags == ["music", "acting", "writing"]

    def test_more_like_this_some_aspects(self):
        d = parse_reaction_draft("Liked it, would want more of certain aspects though.")
        assert d.more_like_this == "some_aspects"

    def test_more_like_this_no(self):
        d = parse_reaction_draft("Liked it but wouldn't want more like this.")
        assert d.more_like_this == "no"

    def test_no_duplicate_tags(self):
        d = parse_reaction_draft("The acting was great -- really great acting.")
        assert d.tags.count("acting") == 1

    def test_unmatched_text_flags_hint_not_a_guess(self):
        d = parse_reaction_draft("asdkjfh qwoiuer")
        assert d.overall_feeling is None
        assert d.tags == []
        assert d.unmatched_hint is not None

    def test_partial_input_is_fine(self):
        d = parse_reaction_draft("Loved it.")
        assert d.overall_feeling == "loved"
        assert d.tags == []
        assert d.more_like_this is None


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
def session_and_user(pg_conn):
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO personal.users (display_name) VALUES ('pytest-reactions') RETURNING user_id")
    user_id = cur.fetchone()[0]
    cur.execute("SELECT tconst FROM core.titles LIMIT 1")
    tconst = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, started_at_precision, current_status) "
        "VALUES (%s, %s, now(), 'exact', 'watched') RETURNING session_id", (user_id, tconst),
    )
    session_id = cur.fetchone()[0]
    pg_conn.commit()
    yield session_id, user_id, tconst

    cur.execute("DELETE FROM personal.watch_reaction_tags WHERE reaction_id IN "
                "(SELECT reaction_id FROM personal.watch_reactions WHERE user_id=%s)", (user_id,))
    cur.execute("DELETE FROM personal.watch_reactions WHERE user_id=%s", (user_id,))
    cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
    cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
    pg_conn.commit()


@requires_pg
class TestRecordReaction:
    def test_bare_overall_feeling_is_a_valid_complete_reaction(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        reaction_id = record_reaction(pg_conn, session_id, user_id, tconst, overall_feeling="liked")
        cur = pg_conn.cursor()
        cur.execute("SELECT overall_feeling, more_like_this FROM personal.watch_reactions WHERE reaction_id=%s",
                    (reaction_id,))
        assert cur.fetchone() == ("liked", None)

    def test_up_to_three_tags_stored(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        reaction_id = record_reaction(
            pg_conn, session_id, user_id, tconst, overall_feeling="liked",
            tags=["atmosphere", "acting", "predictable"],
        )
        cur = pg_conn.cursor()
        cur.execute("SELECT tag_id FROM personal.watch_reaction_tags WHERE reaction_id=%s ORDER BY tag_id",
                    (reaction_id,))
        assert [r[0] for r in cur.fetchall()] == ["acting", "atmosphere", "predictable"]

    def test_more_than_three_tags_rejected(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        with pytest.raises(ValueError):
            record_reaction(
                pg_conn, session_id, user_id, tconst,
                tags=["acting", "atmosphere", "predictable", "music"],
            )

    def test_unknown_tag_id_rejected(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        with pytest.raises(ValueError):
            record_reaction(pg_conn, session_id, user_id, tconst, tags=["great_acting"])

    def test_stable_tag_ids_reused_not_duplicated(self, pg_conn, session_and_user):
        # "acting" is the ONE stable id -- there is no separate
        # "performances"/"good performances" entry to accidentally pick.
        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) FROM personal.reaction_tag_definitions WHERE label ILIKE '%acting%'")
        assert cur.fetchone()[0] == 1


@requires_pg
class TestCorrectReaction:
    def test_correction_creates_new_version_preserving_old(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        first = record_reaction(pg_conn, session_id, user_id, tconst, overall_feeling="mixed")
        second = correct_reaction(pg_conn, first, overall_feeling="loved")

        cur = pg_conn.cursor()
        cur.execute("SELECT overall_feeling, supersedes_reaction_id FROM personal.watch_reactions WHERE reaction_id=%s",
                    (first,))
        assert cur.fetchone() == ("mixed", None)
        cur.execute("SELECT overall_feeling, supersedes_reaction_id FROM personal.watch_reactions WHERE reaction_id=%s",
                    (second,))
        assert cur.fetchone() == ("loved", first)

    def test_correcting_unknown_reaction_raises(self, pg_conn):
        with pytest.raises(LookupError):
            correct_reaction(pg_conn, 999999999, overall_feeling="loved")


@requires_pg
class TestGetCurrentReaction:
    def test_returns_latest_non_superseded_version(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        first = record_reaction(pg_conn, session_id, user_id, tconst, overall_feeling="mixed")
        correct_reaction(pg_conn, first, overall_feeling="loved")
        current = get_current_reaction(pg_conn, session_id)
        assert current["overall_feeling"] == "loved"

    def test_no_reaction_returns_none(self, pg_conn, session_and_user):
        session_id, _user_id, _tconst = session_and_user
        assert get_current_reaction(pg_conn, session_id) is None


@requires_pg
class TestReactionHistoryAcrossRewatches:
    def test_rewatch_gets_its_own_reaction(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, started_at_precision, "
            "current_status) VALUES (%s, %s, now(), 'exact', 'watched') RETURNING session_id",
            (user_id, tconst),
        )
        second_session_id = cur.fetchone()[0]
        pg_conn.commit()

        record_reaction(pg_conn, session_id, user_id, tconst, overall_feeling="mixed")
        record_reaction(pg_conn, second_session_id, user_id, tconst, overall_feeling="loved")

        history = get_reaction_history(pg_conn, user_id, tconst)
        assert len(history) == 2
        assert {r["session_id"] for r in history} == {session_id, second_session_id}

    def test_history_includes_superseded_versions_with_tags(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        first = record_reaction(pg_conn, session_id, user_id, tconst, overall_feeling="mixed", tags=["predictable"])
        correct_reaction(pg_conn, first, overall_feeling="loved", tags=["moving"])

        history = get_reaction_history(pg_conn, user_id, tconst)
        assert len(history) == 2
        first_entry = next(r for r in history if r["reaction_id"] == first)
        assert [t["tag_id"] for t in first_entry["tags"]] == ["predictable"]

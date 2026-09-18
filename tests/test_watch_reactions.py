import os

import pytest

from pipeline.postgres.watch_reactions import (
    correct_reaction,
    get_current_reaction,
    get_reaction_history,
    parse_natural_language_reaction,
    record_reaction,
)


class TestParseNaturalLanguageReaction:
    def test_the_example_sentence(self):
        text = ("I admired it more than I enjoyed it. The performances and atmosphere were "
                "excellent, but it became predictable. I wouldn't rewatch it, although I'd "
                "watch another film by the director.")
        r = parse_natural_language_reaction(text)
        assert r.overall_response == "admired_more_than_enjoyed"
        assert r.rewatch_intent == "would_not_rewatch"
        tag_pairs = {(d, t) for d, t, _s in r.tags}
        assert ("strength", "performances") in tag_pairs
        assert ("strength", "atmosphere") in tag_pairs
        assert ("reservation", "predictable") in tag_pairs
        assert ("desired_more_of", "director") in tag_pairs

    def test_loved_it(self):
        r = parse_natural_language_reaction("I loved it!")
        assert r.overall_response == "loved_it"

    def test_contradictory_but_valid_loved_but_never_rewatch(self):
        r = parse_natural_language_reaction("Loved it but never want to see it again.")
        assert r.overall_response == "loved_it"
        assert r.rewatch_intent == "never_again"

    def test_reservation_tag_is_negative(self):
        r = parse_natural_language_reaction("It was too slow and confusing.")
        tag_pairs = {(d, t, s) for d, t, s in r.tags}
        assert ("reservation", "too_slow", "negative") in tag_pairs
        assert ("reservation", "confusing", "negative") in tag_pairs

    def test_disturbing_style_word_not_forced_negative(self):
        # "unsettled" is an emotion tag, always descriptive -- the
        # module never assumes a word like this is automatically bad.
        r = parse_natural_language_reaction("It left me unsettled in a good way.")
        tag_pairs = {(d, t, s) for d, t, s in r.tags}
        assert ("emotion", "unsettled", "descriptive") in tag_pairs

    def test_unmatched_text_flags_hint_not_a_guess(self):
        r = parse_natural_language_reaction("asdkjfh qwoiuer")
        assert r.overall_response is None
        assert r.unmatched_hint is not None

    def test_partial_input_leaves_other_fields_none(self):
        r = parse_natural_language_reaction("I loved it!")
        assert r.engagement is None
        assert r.more_like_this is None
        assert r.recommendation_intent is None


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
    def test_partial_reaction_is_valid(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        reaction_id = record_reaction(pg_conn, session_id, user_id, tconst, overall_response="loved_it")
        cur = pg_conn.cursor()
        cur.execute("SELECT overall_response, engagement FROM personal.watch_reactions WHERE reaction_id=%s",
                    (reaction_id,))
        overall, engagement = cur.fetchone()
        assert overall == "loved_it"
        assert engagement is None

    def test_contradictory_but_valid_combination_stored_as_is(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        reaction_id = record_reaction(
            pg_conn, session_id, user_id, tconst, overall_response="loved_it", rewatch_intent="never_again",
        )
        cur = pg_conn.cursor()
        cur.execute("SELECT overall_response, rewatch_intent FROM personal.watch_reactions WHERE reaction_id=%s",
                    (reaction_id,))
        assert cur.fetchone() == ("loved_it", "never_again")

    def test_custom_tag_marked_is_custom(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        reaction_id = record_reaction(
            pg_conn, session_id, user_id, tconst,
            tags=[("emotion", "gobsmacked", "positive")],
        )
        cur = pg_conn.cursor()
        cur.execute("SELECT tag, is_custom FROM personal.watch_reaction_tags WHERE reaction_id=%s", (reaction_id,))
        assert cur.fetchone() == ("gobsmacked", True)

    def test_controlled_tag_not_marked_custom(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        reaction_id = record_reaction(
            pg_conn, session_id, user_id, tconst, tags=[("strength", "performances", "positive")],
        )
        cur = pg_conn.cursor()
        cur.execute("SELECT is_custom FROM personal.watch_reaction_tags WHERE reaction_id=%s", (reaction_id,))
        assert cur.fetchone()[0] is False


@requires_pg
class TestCorrectReaction:
    def test_correction_creates_new_version_preserving_old(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        first = record_reaction(pg_conn, session_id, user_id, tconst, overall_response="mixed_feelings")
        second = correct_reaction(pg_conn, first, overall_response="loved_it")

        cur = pg_conn.cursor()
        cur.execute("SELECT overall_response, supersedes_reaction_id FROM personal.watch_reactions WHERE reaction_id=%s",
                    (first,))
        assert cur.fetchone() == ("mixed_feelings", None)  # untouched
        cur.execute("SELECT overall_response, supersedes_reaction_id FROM personal.watch_reactions WHERE reaction_id=%s",
                    (second,))
        assert cur.fetchone() == ("loved_it", first)

    def test_correcting_unknown_reaction_raises(self, pg_conn):
        with pytest.raises(LookupError):
            correct_reaction(pg_conn, 999999999, overall_response="loved_it")


@requires_pg
class TestGetCurrentReaction:
    def test_returns_latest_non_superseded_version(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        first = record_reaction(pg_conn, session_id, user_id, tconst, overall_response="mixed_feelings")
        correct_reaction(pg_conn, first, overall_response="loved_it")
        current = get_current_reaction(pg_conn, session_id)
        assert current["overall_response"] == "loved_it"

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

        record_reaction(pg_conn, session_id, user_id, tconst, overall_response="mixed_feelings")
        record_reaction(pg_conn, second_session_id, user_id, tconst, overall_response="loved_it")

        history = get_reaction_history(pg_conn, user_id, tconst)
        assert len(history) == 2
        session_ids = {r["session_id"] for r in history}
        assert session_ids == {session_id, second_session_id}

    def test_history_includes_superseded_versions_with_tags(self, pg_conn, session_and_user):
        session_id, user_id, tconst = session_and_user
        first = record_reaction(
            pg_conn, session_id, user_id, tconst, overall_response="mixed_feelings",
            tags=[("reservation", "predictable", "negative")],
        )
        correct_reaction(pg_conn, first, overall_response="loved_it", tags=[("emotion", "moved", "positive")])

        history = get_reaction_history(pg_conn, user_id, tconst)
        assert len(history) == 2
        first_entry = next(r for r in history if r["reaction_id"] == first)
        assert first_entry["tags"] == [{"dimension": "reservation", "tag": "predictable",
                                         "stance": "negative", "is_custom": False}]

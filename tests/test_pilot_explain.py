from pilot.explain import explanation_text, shared_features
from tests.conftest import requires_pg

ANCHOR = "tt9000001"
CANDIDATE = "tt9000002"


@requires_pg
class TestSharedFeatures:
    def _seed(self, cur):
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", ([ANCHOR, CANDIDATE],))
        cur.executemany(
            "INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES (%s,%s,%s)",
            [(ANCHOR, "Horror", 0), (ANCHOR, "Comedy", 1), (CANDIDATE, "Horror", 0), (CANDIDATE, "Drama", 1)],
        )
        cur.connection.commit()

    def _cleanup(self, cur):
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", ([ANCHOR, CANDIDATE],))
        cur.connection.commit()

    def test_shared_genre_detected(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            shared = shared_features(cur, ANCHOR, CANDIDATE)
            assert shared["shared_imdb_genres"] == ["Horror"]
        finally:
            self._cleanup(cur)

    def test_different_directors_not_reported_as_shared(self, pg_conn):
        # tt9000001 (nm9000006) and tt9000002 (nm9000007) have
        # different directors in the seed fixture -- must not appear
        # as a shared feature.
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            shared = shared_features(cur, ANCHOR, CANDIDATE)
            assert shared["shared_directors"] == []
        finally:
            self._cleanup(cur)

    def test_explanation_text_mentions_shared_genre(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            shared = shared_features(cur, ANCHOR, CANDIDATE)
            text = explanation_text(shared)
            assert "Horror" in text
        finally:
            self._cleanup(cur)

    def test_explanation_text_handles_nothing_shared(self):
        shared = {
            "shared_imdb_genres": [], "shared_directors": [], "shared_themes": [],
            "shared_keywords": [], "same_decade": False, "decade": None,
            "same_language": False, "language": None,
        }
        text = explanation_text(shared)
        assert "no single standout" in text

from pilot.explain import build_explanation, explanation_text, shared_features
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

    def test_director_is_never_a_ranking_driver(self, pg_conn):
        # tt9000001 and tt9000002 have different directors in the seed
        # fixture (nm9000006 vs nm9000007) -- but even if they shared
        # one, shared_directors must never appear in ranking_drivers:
        # SimilarityEngine has no director/cast scorer at all.
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            component_scores = {
                "imdb_genre_vector": 0.9, "extended_genre_vector": None, "theme_vector": None,
                "combined_text_embedding": None, "enrichment_keyword_vector": None,
                "language_vector": None, "country_vector": None, "era_vector": None,
                "mood_content_vector": None, "quality_vector": None, "metadata_vector": None,
            }
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            driver_labels = " ".join(d["label"] for d in result["ranking_drivers"])
            assert "director" not in driver_labels.lower()
            assert all("director" not in d["label"].lower() for d in result["ranking_drivers"])
        finally:
            self._cleanup(cur)

    def test_drivers_ranked_by_real_component_score(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            # Genre is the real higher-scoring component here, even
            # though a fixed-priority scheme (genre always first) would
            # get the SAME order by coincidence -- add theme as a
            # higher-scoring driver than genre to prove it's the real
            # score driving order, not a hardcoded type priority.
            component_scores = {
                "imdb_genre_vector": 0.2, "extended_genre_vector": None, "theme_vector": 0.95,
                "combined_text_embedding": None, "enrichment_keyword_vector": None,
                "language_vector": None, "country_vector": None, "era_vector": None,
                "mood_content_vector": None, "quality_vector": None, "metadata_vector": None,
            }
            # Give both titles a shared theme so the theme driver fires.
            cur.execute(
                "INSERT INTO enrichment.wikidata_themes (tconst, theme_qid, theme_label, theme_source) "
                "VALUES (%s, 'Q1', 'Isolation', 'main_subject'), (%s, 'Q1', 'Isolation', 'main_subject')",
                (ANCHOR, CANDIDATE),
            )
            cur.connection.commit()
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            assert result["ranking_drivers"][0]["score"] == 0.95
            assert "Isolation" in result["ranking_drivers"][0]["label"]
        finally:
            cur.execute("DELETE FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)", ([ANCHOR, CANDIDATE],))
            cur.connection.commit()
            self._cleanup(cur)

    def test_component_availability_count_is_honest(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            component_scores = {f"c{i}": (0.5 if i < 3 else None) for i in range(11)}
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            assert "3 of 11 components available" in result["explanation"]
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

from pilot.similarity import SimilarityEngine
from tests.conftest import requires_pg

BUILD_ID = "pytest-pilot-similarity-engine"
TCONSTS = ["tt9000001", "tt9000002", "tt9000003"]


@requires_pg
class TestSimilarityEngine:
    def _seed(self, cur):
        cur.execute("DELETE FROM features.title_vectors WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (BUILD_ID,))
        cur.execute(
            "INSERT INTO features.feature_builds (build_id, status, builder_contract_id, manifest) "
            "VALUES (%s, 'complete', 'pytest-fixture', '{}')", (BUILD_ID,),
        )
        # tt9000001 and tt9000002 share an identical genre vector
        # (should score highly); tt9000003 is maximally different.
        # death_content_vector is deliberately given wildly different
        # values -- it must never affect the overall score.
        vectors = [
            (BUILD_ID, "tt9000001", "imdb_genre_vector", [1.0, 0.0, 0.0]),
            (BUILD_ID, "tt9000002", "imdb_genre_vector", [1.0, 0.0, 0.0]),
            (BUILD_ID, "tt9000003", "imdb_genre_vector", [0.0, 0.0, 1.0]),
            (BUILD_ID, "tt9000001", "death_content_vector", [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
            (BUILD_ID, "tt9000002", "death_content_vector", [50.0, 50.0, 0.0, 0.0, 50.0, 0.0]),
            (BUILD_ID, "tt9000003", "death_content_vector", [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        ]
        cur.executemany(
            "INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s)",
            vectors,
        )
        masks = [(BUILD_ID, t, "imdb_genre_vector", True) for t in TCONSTS]
        masks += [(BUILD_ID, t, "death_content_vector", True) for t in TCONSTS]
        # Every other similarity component is explicitly unavailable
        # for all three fixture titles -- only imdb_genre_vector (and
        # the deliberately-excluded death_content_vector) should drive
        # the score here.
        from pilot.similarity import SIMILARITY_COMPONENTS
        for component in SIMILARITY_COMPONENTS:
            if component == "imdb_genre_vector":
                continue
            masks += [(BUILD_ID, t, component, False) for t in TCONSTS]
        cur.executemany(
            "INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s)",
            masks,
        )
        cur.connection.commit()

    def _cleanup(self, cur):
        cur.execute("DELETE FROM features.title_vectors WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (BUILD_ID,))
        cur.connection.commit()

    def test_identical_genre_vectors_rank_above_different_one(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            engine = SimilarityEngine(cur, BUILD_ID, TCONSTS)
            results = engine.recommend("tt9000001", top_n=10)
            by_tconst = {r["tconst"]: r for r in results}
            assert by_tconst["tt9000002"]["score"] > by_tconst["tt9000003"]["score"]
            assert by_tconst["tt9000002"]["score"] == 1.0
        finally:
            self._cleanup(cur)

    def test_death_content_vector_never_affects_the_score(self, pg_conn):
        # tt9000002 has a wildly different death_content_vector from
        # tt9000001 (one has deaths recorded, the other doesn't) --
        # if this component leaked into the overall score, that huge
        # divergence would drag the score down. It must not.
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            engine = SimilarityEngine(cur, BUILD_ID, TCONSTS)
            results = engine.recommend("tt9000001", top_n=10)
            by_tconst = {r["tconst"]: r for r in results}
            assert by_tconst["tt9000002"]["score"] == 1.0
            assert "death_content_vector" not in by_tconst["tt9000002"]["component_scores"]
        finally:
            self._cleanup(cur)

    def test_unavailable_components_reported_as_none_not_zero(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            engine = SimilarityEngine(cur, BUILD_ID, TCONSTS)
            results = engine.recommend("tt9000001", top_n=10)
            by_tconst = {r["tconst"]: r for r in results}
            scores = by_tconst["tt9000002"]["component_scores"]
            assert scores["quality_vector"] is None
            assert scores["imdb_genre_vector"] == 1.0
        finally:
            self._cleanup(cur)

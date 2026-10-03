import pytest

from pilot.recommendation_service import get_recommendations
from tests.conftest import requires_pg

BUILD_ID = "pytest-pilot-recsvc"
TCONSTS = ["tt9000001", "tt9000002", "tt9000003"]


@requires_pg
class TestRecommendationService:
    def _seed_build(self, cur):
        cur.execute("DELETE FROM features.title_vectors WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (BUILD_ID,))
        cur.execute(
            "INSERT INTO features.feature_builds (build_id, status, builder_contract_id, manifest) "
            "VALUES (%s, 'complete', 'pytest-fixture', '{}')", (BUILD_ID,),
        )
        vectors = [
            (BUILD_ID, "tt9000001", "imdb_genre_vector", [1.0, 0.0]),
            (BUILD_ID, "tt9000002", "imdb_genre_vector", [1.0, 0.0]),
            (BUILD_ID, "tt9000003", "imdb_genre_vector", [1.0, 0.0]),
        ]
        cur.executemany(
            "INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s)",
            vectors,
        )
        from pilot.similarity import SIMILARITY_COMPONENTS
        masks = []
        for t in TCONSTS:
            for component in SIMILARITY_COMPONENTS:
                masks.append((BUILD_ID, t, component, component == "imdb_genre_vector"))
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

    def test_all_status_returns_every_candidate_when_nothing_watched(self, pg_conn):
        # No watch_sessions rows for these fixture titles at all by
        # default -- 'all' must still find them regardless of ledger state.
        cur = pg_conn.cursor()
        self._seed_build(cur)
        try:
            result = get_recommendations(cur, "tt9000001", status="all", top_n=10)
            assert result["build_id"] == BUILD_ID
            tconsts = {r["tconst"] for r in result["results"]}
            assert tconsts <= {"tt9000002", "tt9000003"}
        finally:
            self._cleanup(cur)

    def test_unwatched_honest_empty_state_when_pool_is_fully_watched(self, pg_conn):
        # Simulates the real pre-A2 invariant: core.titles == the
        # watched cohort exactly (every title has a ledger row), so
        # 'unwatched' has a genuinely empty, zero-size candidate pool
        # -- not just zero titles sharing this specific build's vectors.
        cur = pg_conn.cursor()
        self._seed_build(cur)
        cur.execute("SELECT tconst FROM core.titles")
        every_tconst = [r[0] for r in cur.fetchall()]
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-recsvc@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        for t in every_tconst:
            cur.execute(
                "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
                "VALUES (%s, %s, now(), 'watched', 'fixture')", (user_id, t),
            )
        pg_conn.commit()
        try:
            import pilot.watched_membership as wm
            old_id = wm.PILOT_USER_ID
            wm.PILOT_USER_ID = user_id
            try:
                result = get_recommendations(cur, "tt9000001", status="unwatched", top_n=10)
            finally:
                wm.PILOT_USER_ID = old_id
            assert result["empty"] is True
            assert result["candidate_pool_size"] == 0
            assert "next step" in result["empty_reason"] or "checkpoint A2" in result["empty_reason"]
            assert result["results"] == []
        finally:
            cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
            cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
            pg_conn.commit()
            self._cleanup(cur)

    def test_selector_excludes_candidates_before_ranking_not_after(self, pg_conn):
        # tt9000002 would otherwise be the only real match for tt9000001
        # -- marking it watched and asking for 'unwatched' must remove
        # it from scoring entirely, not just hide it after the fact.
        cur = pg_conn.cursor()
        self._seed_build(cur)
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-recsvc2@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (%s, 'tt9000002', now(), 'watched', 'fixture')", (user_id,),
        )
        pg_conn.commit()
        try:
            import pilot.watched_membership as wm
            old_id = wm.PILOT_USER_ID
            wm.PILOT_USER_ID = user_id
            try:
                result = get_recommendations(cur, "tt9000001", status="unwatched", top_n=10)
            finally:
                wm.PILOT_USER_ID = old_id
            tconsts = {r["tconst"] for r in result["results"]}
            assert "tt9000002" not in tconsts
            assert "tt9000003" in tconsts
        finally:
            cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (user_id,))
            cur.execute("DELETE FROM personal.users WHERE user_id=%s", (user_id,))
            pg_conn.commit()
            self._cleanup(cur)

    def test_invalid_status_raises(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed_build(cur)
        try:
            with pytest.raises(ValueError, match="status must be one of"):
                get_recommendations(cur, "tt9000001", status="kinda-watched")
        finally:
            self._cleanup(cur)

    def test_canceled_and_planned_excluded_by_default(self, pg_conn):
        # Real bug this is fixed from: tt32094399 ("Gods Unknown",
        # status=Canceled) surfaced as an ordinary unwatched
        # recommendation. tt9000002 and tt9000003 would otherwise both
        # be real matches for tt9000001 -- confirmed unreleased status
        # on one of them must remove it from the candidate side by
        # default, without needing a watched-status change at all.
        cur = pg_conn.cursor()
        self._seed_build(cur)
        cur.execute(
            "INSERT INTO enrichment.tmdb_detail (tconst, release_status) VALUES ('tt9000002', 'Canceled') "
            "ON CONFLICT (tconst) DO UPDATE SET release_status=EXCLUDED.release_status",
        )
        pg_conn.commit()
        try:
            result = get_recommendations(cur, "tt9000001", status="all", top_n=10)
            tconsts = {r["tconst"] for r in result["results"]}
            assert "tt9000002" not in tconsts
            assert "tt9000003" in tconsts
        finally:
            cur.execute("UPDATE enrichment.tmdb_detail SET release_status=NULL WHERE tconst='tt9000002'")
            pg_conn.commit()
            self._cleanup(cur)

    def test_include_unreleased_true_restores_them(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed_build(cur)
        cur.execute(
            "INSERT INTO enrichment.tmdb_detail (tconst, release_status) VALUES ('tt9000002', 'Planned') "
            "ON CONFLICT (tconst) DO UPDATE SET release_status=EXCLUDED.release_status",
        )
        pg_conn.commit()
        try:
            result = get_recommendations(cur, "tt9000001", status="all", top_n=10, include_unreleased=True)
            tconsts = {r["tconst"] for r in result["results"]}
            assert "tt9000002" in tconsts
        finally:
            cur.execute("UPDATE enrichment.tmdb_detail SET release_status=NULL WHERE tconst='tt9000002'")
            pg_conn.commit()
            self._cleanup(cur)

    def test_null_release_status_never_excluded(self, pg_conn):
        # "Not yet checked" (NULL) must never be treated as confirmed
        # unreleased -- only an explicit Planned/Canceled value excludes.
        cur = pg_conn.cursor()
        self._seed_build(cur)
        try:
            result = get_recommendations(cur, "tt9000001", status="all", top_n=10)
            tconsts = {r["tconst"] for r in result["results"]}
            assert {"tt9000002", "tt9000003"} <= tconsts
        finally:
            self._cleanup(cur)

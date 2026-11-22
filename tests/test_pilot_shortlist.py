import pilot.watched_membership as watched_membership_mod
from pilot.shortlist import build_candidate_pool, select_shortlist
from tests.conftest import requires_pg

BUILD_ID = "pytest-pilot-shortlist"
FIXTURE_TCONSTS = ["tt9000001", "tt9000002", "tt9000003", "tt9000004", "tt9000005", "tt9000006"]


@requires_pg
class TestPilotShortlist:
    def _seed(self, cur, monkeypatch):
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (FIXTURE_TCONSTS,))
        cur.execute(
            "INSERT INTO features.feature_builds (build_id, status, builder_contract_id, manifest) "
            "VALUES (%s, 'complete', 'pytest-fixture', '{}')", (BUILD_ID,),
        )
        rows = []
        genre_rows = []
        decades_genres = [
            (1985, "Horror"), (1994, "Comedy"), (2001, "Drama"),
            (2012, "Horror"), (2020, "Comedy"), (1968, "Drama"),
        ]
        for t, (_year, genre) in zip(FIXTURE_TCONSTS, decades_genres, strict=True):
            for component in ("imdb_genre_vector", "quality_vector", "theme_vector"):
                rows.append((BUILD_ID, t, component, component != "theme_vector"))
            genre_rows.append((t, genre, 0))
        cur.executemany(
            "INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s)",
            rows,
        )
        cur.executemany(
            "INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES (%s,%s,%s)", genre_rows,
        )
        # The shortlist's candidate pool is WATCHED titles only
        # (checkpoint A2 regression: this module's query used to read
        # core.titles with no watched filter at all, which started
        # surfacing genuinely unwatched candidates as shortlist anchors
        # the moment A2 imported any) -- seed real watch_sessions rows
        # for the fixture titles so this suite still reflects the real
        # "pick an anchor from what you've watched" contract.
        cur.execute(
            "INSERT INTO personal.users (email) VALUES ('fixture-shortlist@example.com') RETURNING user_id",
        )
        user_id = cur.fetchone()[0]
        monkeypatch.setattr(watched_membership_mod, "PILOT_USER_ID", user_id)
        cur.executemany(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (%s, %s, now(), 'watched', 'fixture')",
            [(user_id, t) for t in FIXTURE_TCONSTS],
        )
        cur.connection.commit()
        return user_id

    def _cleanup(self, cur, user_id):
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (BUILD_ID,))
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (FIXTURE_TCONSTS,))
        cur.execute("DELETE FROM personal.watch_sessions WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM personal.users WHERE user_id = %s", (user_id,))
        cur.connection.commit()

    def test_candidate_pool_requires_genre_and_quality_coverage(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        user_id = self._seed(cur, monkeypatch)
        try:
            pool = build_candidate_pool(cur, BUILD_ID)
            pool_tconsts = {p["tconst"] for p in pool}
            assert set(FIXTURE_TCONSTS) <= pool_tconsts
            tt1 = next(p for p in pool if p["tconst"] == "tt9000001")
            assert tt1["genres"] == ["Horror"]
            assert tt1["directors"] == ["Fixture Director One"]
        finally:
            self._cleanup(cur, user_id)

    def test_unwatched_titles_are_never_shortlist_candidates(self, pg_conn, monkeypatch):
        # The real regression, directly: an unwatched title with full
        # coverage must never appear in the candidate pool just because
        # it's in core.titles with the right coverage masks.
        cur = pg_conn.cursor()
        user_id = self._seed(cur, monkeypatch)
        try:
            cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst='tt9000007'")
            cur.execute(
                "INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES ('tt9000007','Horror',0)",
            )
            cur.executemany(
                "INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (build_id, tconst, component) DO UPDATE SET available=EXCLUDED.available",
                [(BUILD_ID, "tt9000007", "imdb_genre_vector", True), (BUILD_ID, "tt9000007", "quality_vector", True)],
            )
            cur.connection.commit()
            pool = build_candidate_pool(cur, BUILD_ID)
            assert "tt9000007" not in {p["tconst"] for p in pool}
        finally:
            cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s AND tconst='tt9000007'", (BUILD_ID,))
            cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst='tt9000007'")
            cur.connection.commit()
            self._cleanup(cur, user_id)

    def test_shortlist_is_deterministic_and_bounded(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        user_id = self._seed(cur, monkeypatch)
        try:
            result1 = select_shortlist(cur, BUILD_ID, n=6, n_preselect=3)
            result2 = select_shortlist(cur, BUILD_ID, n=6, n_preselect=3)
            assert [s["tconst"] for s in result1["shortlist"]] == [s["tconst"] for s in result2["shortlist"]]
            assert len(result1["preselected_tconsts"]) == 3
            assert len(result1["shortlist"]) <= 6
        finally:
            self._cleanup(cur, user_id)

    def test_shortlist_spans_multiple_decades_not_just_the_earliest(self, pg_conn, monkeypatch):
        # Real bug: a flat (decade, genre, coverage) bucket key let the
        # many genre sub-buckets of the earliest decades alone fill
        # every slot before later decades were ever reached. The
        # fixture spans 1968-2020 across 6 titles; a 6-item shortlist
        # must include more than just the oldest one or two decades.
        cur = pg_conn.cursor()
        user_id = self._seed(cur, monkeypatch)
        try:
            result = select_shortlist(cur, BUILD_ID, n=6, n_preselect=3)
            decades = set()
            for item in result["shortlist"]:
                cur.execute("SELECT start_year FROM core.titles WHERE tconst=%s", (item["tconst"],))
                year = cur.fetchone()[0]
                decades.add((year // 10) * 10)
            assert len(decades) >= 4
        finally:
            self._cleanup(cur, user_id)

    def test_titles_missing_quality_coverage_are_excluded(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        user_id = self._seed(cur, monkeypatch)
        try:
            cur.execute(
                "UPDATE features.coverage_masks SET available = false WHERE build_id = %s "
                "AND tconst = 'tt9000001' AND component = 'quality_vector'", (BUILD_ID,),
            )
            cur.connection.commit()
            pool = build_candidate_pool(cur, BUILD_ID)
            assert "tt9000001" not in {p["tconst"] for p in pool}
        finally:
            self._cleanup(cur, user_id)


def _p(tconst, year, genre, director, level="rich", n=14, title_type="movie"):
    return {"tconst": tconst, "primary_title": tconst, "start_year": year, "decade": (year // 10) * 10,
            "genres": [genre], "directors": [director], "coverage_level": level, "n_components_available": n,
            "n_components_total": 17, "title_type": title_type}


class TestPickReviewAnchors:
    def pool(self):
        rich = [_p(f"tt{i:03d}", 1930 + 10 * i, g, f"D{i}") for i, g in
                enumerate(["Drama", "Drama", "Comedy", "Crime", "Action", "Horror", "Drama", "Comedy", "Crime"])]
        partial = [_p("tt800", 1975, "Drama", "D800", level="partial", n=10),
                   _p("tt801", 1962, "Adventure", "D801", level="partial", n=10),
                   _p("tt802", 1985, "Comedy", "D802", level="partial", n=7)]
        return rich + partial

    def test_five_rich_films_one_lower_coverage_film_sorted_by_year(self):
        from pilot.shortlist import pick_review_anchors
        picked = pick_review_anchors(self.pool(), lower_coverage_tconst="tt801")
        roles = [p["review_role"] for p in picked]
        assert roles.count("rich") == 5 and roles.count("lower_coverage") == 1
        years = [p["start_year"] for p in picked]
        assert years == sorted(years)

    def test_the_chosen_lower_coverage_film_is_used_when_it_is_in_the_pool(self):
        from pilot.shortlist import pick_review_anchors
        picked = pick_review_anchors(self.pool(), lower_coverage_tconst="tt801")
        assert next(p for p in picked if p["review_role"] == "lower_coverage")["tconst"] == "tt801"

    def test_without_a_chosen_film_a_non_rich_film_adding_a_new_decade_and_genre_is_used(self):
        from pilot.shortlist import pick_review_anchors
        picked = pick_review_anchors(self.pool(), lower_coverage_tconst="tt-not-in-pool")
        lower = next(p for p in picked if p["review_role"] == "lower_coverage")
        # tt801 (1960s, Adventure) adds a new decade AND genre; tt802 has fewer components but repeats a genre
        assert lower["tconst"] == "tt801" and lower["coverage_level"] != "rich"

    def test_rich_picks_are_distinct_decades_and_feature_films_only(self):
        from pilot.shortlist import pick_review_anchors
        pool = self.pool() + [_p("tt950", 1951, "Comedy", "D950", title_type="tvMovie")]
        rich = [p for p in pick_review_anchors(pool) if p["review_role"] == "rich"]
        assert len({p["decade"] for p in rich}) == 5
        assert all(p["title_type"] == "movie" and p["coverage_level"] == "rich" for p in rich)
        assert min(p["decade"] for p in rich) == 1930 and max(p["decade"] for p in rich) == 2010

    def test_tv_titles_are_never_picked(self):
        from pilot.shortlist import pick_review_anchors
        pool = self.pool() + [_p("tt900", 1990, "Comedy", "D900", level="sparse", n=4, title_type="tvSeries")]
        assert "tt900" not in {p["tconst"] for p in pick_review_anchors(pool)}

    def test_deterministic(self):
        from pilot.shortlist import pick_review_anchors
        assert pick_review_anchors(self.pool()) == pick_review_anchors(list(reversed(self.pool())))

    def test_a_pool_without_enough_rich_films_still_returns_what_exists(self):
        from pilot.shortlist import pick_review_anchors
        small = [_p("tt1", 1980, "Drama", "A"), _p("tt2", 1990, "Comedy", "B", level="partial", n=8)]
        assert {p["tconst"] for p in pick_review_anchors(small)} == {"tt1", "tt2"}


class TestTvShortlistOrdering:
    def test_series_then_miniseries_then_episodes(self):
        from pilot.shortlist import _tv_shortlist
        pool = [_p("e", 1964, "Drama", "x", title_type="tvEpisode"), _p("m", 1980, "Drama", "x", title_type="tvMiniSeries"),
                _p("s2", 2001, "Drama", "x", title_type="tvSeries"), _p("s1", 1990, "Drama", "x", title_type="tvSeries")]
        assert [p["tconst"] for p in _tv_shortlist(pool)] == ["s1", "s2", "m", "e"]

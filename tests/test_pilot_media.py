"""Films-versus-TV split from IMDb's canonical title type: classification, counts,
the filter applied before ranking/search, and the characteristic search following the view."""
import pytest

from pilot.characteristic_search import CharacteristicSearchError, search_titles
from pilot.media import (
    FILM_TYPES, FILMS, TV, TV_TYPES, MediaError, check_media, filter_tconsts_by_media, media_counts, media_of,
    type_label, types_for,
)
from tests.conftest import requires_pg


class TestClassification:
    def test_films_and_tv_never_overlap_and_tv_movies_are_films(self):
        assert not set(FILM_TYPES) & set(TV_TYPES)
        assert media_of("tvMovie") == FILMS and type_label("tvMovie") == "TV movie"
        assert media_of("movie") == FILMS and media_of("video") == FILMS and media_of("short") == FILMS

    def test_series_miniseries_and_episodes_are_tv_and_labelled_distinctly(self):
        assert {media_of(t) for t in ("tvSeries", "tvMiniSeries", "tvEpisode")} == {TV}
        assert len({type_label(t) for t in ("tvSeries", "tvMiniSeries", "tvEpisode")}) == 3

    def test_unknown_types_belong_to_neither_view(self):
        assert media_of("videoGame") is None

    def test_invalid_media_is_refused(self):
        with pytest.raises(MediaError):
            check_media("both")
        assert check_media("any", allow_any=True) == "any"
        with pytest.raises(MediaError):
            types_for("any")


FIXTURE = [("tt9000941", "movie", "Mediatest Film"), ("tt9000942", "tvMovie", "Mediatest TV Movie"),
           ("tt9000943", "tvSeries", "Mediatest Series"), ("tt9000944", "tvEpisode", "Mediatest Episode"),
           ("tt9000945", "tvMiniSeries", "Mediatest Mini")]


@pytest.fixture
def media_titles(pg_conn):
    cur = pg_conn.cursor()
    cur.executemany(
        "INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, start_year, snapshot_id) "
        "VALUES (%s, %s, %s, %s, false, 2000, 'fixture-snapshot')", [(t, tt, n, n) for t, tt, n in FIXTURE],
    )
    cur.executemany("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES (%s, 'Zzmediatest', 0)",
                    [(t,) for t, _tt, _n in FIXTURE])
    pg_conn.commit()
    yield cur
    pg_conn.rollback()
    cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", ([t for t, _a, _b in FIXTURE],))
    cur.execute("DELETE FROM core.titles WHERE tconst = ANY(%s)", ([t for t, _a, _b in FIXTURE],))
    pg_conn.commit()


@requires_pg
class TestFiltersAgainstTheDatabase:
    def test_filter_keeps_order_and_applies_the_view(self, media_titles):
        ordered = [t for t, _a, _b in FIXTURE][::-1]
        assert filter_tconsts_by_media(media_titles, ordered, FILMS) == ["tt9000942", "tt9000941"]
        assert filter_tconsts_by_media(media_titles, ordered, TV) == ["tt9000945", "tt9000944", "tt9000943"]

    def test_counts_reconcile_and_split_by_canonical_type(self, media_titles):
        c = media_counts(media_titles)
        assert c["films"]["total"] + c["tv"]["total"] + sum(v["total"] for v in c["other_types"].values()) == c["all_titles"]
        assert c["films"]["by_type"]["tvMovie"]["label"] == "TV movie" and c["films"]["by_type"]["tvMovie"]["plural"] == "TV movies"
        assert c["tv"]["by_type"]["tvSeries"]["plural"] == "TV series"
        assert {"tvSeries", "tvMiniSeries", "tvEpisode"} <= set(c["tv"]["by_type"])
        for view in ("films", "tv"):
            assert c[view]["watched"] + c[view]["unwatched"] == c[view]["total"]

    def test_characteristic_search_follows_the_selected_view(self, media_titles):
        films = search_titles(media_titles, imdb_genres=["Zzmediatest"], media=FILMS)
        tv = search_titles(media_titles, imdb_genres=["Zzmediatest"], media=TV)
        assert {r["tconst"] for r in films["results"]} == {"tt9000941", "tt9000942"}
        assert {r["tconst"] for r in tv["results"]} == {"tt9000943", "tt9000944", "tt9000945"}
        assert films["total_matched"] == 2 and tv["total_matched"] == 3 and films["media"] == FILMS and tv["media"] == TV
        labels = {r["tconst"]: r["title_type_label"] for r in films["results"] + tv["results"]}
        assert labels["tt9000942"] == "TV movie" and labels["tt9000943"] == "TV series"

    def test_default_search_view_is_films(self, media_titles):
        default = search_titles(media_titles, imdb_genres=["Zzmediatest"])
        assert {r["tconst"] for r in default["results"]} == {"tt9000941", "tt9000942"}

    def test_an_invalid_view_is_a_search_error(self, media_titles):
        with pytest.raises(CharacteristicSearchError):
            search_titles(media_titles, imdb_genres=["Zzmediatest"], media="everything")

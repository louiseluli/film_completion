from pipeline.postgres.imdb_diff import (
    diff_akas_count,
    diff_genre_set,
    diff_people_set,
    diff_rating,
    diff_title_record,
    summarize_diff_report,
)


class TestDiffTitleRecord:
    def test_new_title(self):
        r = diff_title_record(None, {"title_type": "movie"})
        assert r == {"is_new": True, "changed_fields": {}}

    def test_no_changes(self):
        rec = {"title_type": "movie", "primary_title": "X", "original_title": "X",
               "is_adult": False, "start_year": 2020, "end_year": None, "runtime_minutes": 90}
        r = diff_title_record(rec, dict(rec))
        assert r["is_new"] is False
        assert r["changed_fields"] == {}

    def test_detects_runtime_change(self):
        old = {"title_type": "movie", "primary_title": "X", "original_title": "X",
               "is_adult": False, "start_year": 2020, "end_year": None, "runtime_minutes": 90}
        new = dict(old, runtime_minutes=95)
        r = diff_title_record(old, new)
        assert r["changed_fields"] == {"runtime_minutes": (90, 95)}

    def test_detects_multiple_changes(self):
        old = {"title_type": "movie", "primary_title": "Old Title", "original_title": "X",
               "is_adult": False, "start_year": 2020, "end_year": None, "runtime_minutes": 90}
        new = dict(old, primary_title="New Title", start_year=2021)
        r = diff_title_record(old, new)
        assert r["changed_fields"] == {"primary_title": ("Old Title", "New Title"), "start_year": (2020, 2021)}


class TestDiffGenreSet:
    def test_no_change(self):
        assert diff_genre_set({"Drama"}, {"Drama"}) == {"added": [], "removed": []}

    def test_added_and_removed(self):
        r = diff_genre_set({"Drama", "Crime"}, {"Drama", "Thriller"})
        assert r == {"added": ["Thriller"], "removed": ["Crime"]}


class TestDiffRating:
    def test_unchanged_returns_none(self):
        assert diff_rating((8.0, 100), (8.0, 100)) is None

    def test_changed_returns_diff(self):
        assert diff_rating((8.0, 100), (8.1, 150)) == {"old": (8.0, 100), "new": (8.1, 150)}

    def test_both_none_returns_none(self):
        assert diff_rating(None, None) is None

    def test_newly_appeared_rating(self):
        assert diff_rating(None, (7.0, 50)) == {"old": None, "new": (7.0, 50)}


class TestDiffPeopleSet:
    def test_no_change(self):
        assert diff_people_set({"nm1"}, {"nm1"}) == {"added": [], "removed": []}

    def test_added_and_removed(self):
        r = diff_people_set({"nm1", "nm2"}, {"nm1", "nm3"})
        assert r == {"added": ["nm3"], "removed": ["nm2"]}


class TestDiffAkasCount:
    def test_unchanged(self):
        assert diff_akas_count(5, 5) is None

    def test_changed(self):
        assert diff_akas_count(5, 8) == {"old": 5, "new": 8}


class TestSummarizeDiffReport:
    def test_aggregates_across_titles(self):
        diffs = {
            "tt1": {
                "title": {"is_new": False, "changed_fields": {"runtime_minutes": (90, 95)}},
                "genres": {"added": [], "removed": []},
                "rating": None,
                "people": {"added": [], "removed": []},
                "akas_count": None,
            },
            "tt2": {
                "title": {"is_new": True, "changed_fields": {}},
                "genres": {"added": ["Drama"], "removed": []},
                "rating": {"old": None, "new": (7.0, 10)},
                "people": {"added": ["nm1"], "removed": []},
                "akas_count": {"old": 2, "new": 3},
            },
        }
        s = summarize_diff_report(diffs)
        assert s["new_titles"] == 1
        assert s["titles_with_field_changes"] == 1
        assert s["field_change_counts"] == {"runtime_minutes": 1}
        assert s["titles_with_genre_changes"] == 1
        assert s["titles_with_rating_changes"] == 1
        assert s["titles_with_people_changes"] == 1
        assert s["titles_with_akas_count_changes"] == 1

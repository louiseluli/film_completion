"""Tests for parse_user_csv.py's IMDb export column validation.

Regression coverage for: if IMDb renames/reorders the 'Const' column in its
ratings CSV export, row.get("Const", "") used to silently return "" for
every row — load_watched_tconsts returned an empty set with only an
INFO-level log line, and every title's isWatched ended up 0 with no error
anywhere in the pipeline. A missing 'Const' column should now fail loudly.
"""

from __future__ import annotations

import pytest

from parse_user_csv import load_watched_tconsts, load_watched_with_dates


def _write_csv(path, header: str, rows: list[str]) -> str:
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return str(path)


class TestLoadWatchedTconsts:
    def test_loads_valid_csv(self, tmp_path):
        csv_path = _write_csv(
            tmp_path / "ratings.csv",
            "Const,Your Rating,Date Rated,Title",
            ["tt0000001,8,2024-01-01,Alpha Movie", "tt0000002,7,2024-01-02,Beta Movie"],
        )
        watched = load_watched_tconsts(csv_path)
        assert watched == {"tt0000001", "tt0000002"}

    def test_missing_const_column_raises(self, tmp_path):
        csv_path = _write_csv(
            tmp_path / "ratings.csv",
            "Title ID,Your Rating,Date Rated,Title",  # IMDb renamed the column
            ["tt0000001,8,2024-01-01,Alpha Movie"],
        )
        with pytest.raises(ValueError, match="Const"):
            load_watched_tconsts(csv_path)

    def test_empty_watched_set_warns_but_does_not_raise(self, tmp_path, caplog):
        csv_path = _write_csv(
            tmp_path / "ratings.csv",
            "Const,Your Rating,Date Rated,Title",
            [",8,2024-01-01,Alpha Movie"],  # blank Const value on every row
        )
        with caplog.at_level("WARNING"):
            watched = load_watched_tconsts(csv_path)
        assert watched == set()
        assert any("zero watched tconsts" in r.message for r in caplog.records)


class TestLoadWatchedWithDates:
    def test_loads_valid_csv(self, tmp_path):
        csv_path = _write_csv(
            tmp_path / "ratings.csv",
            "Const,Your Rating,Date Rated,Title",
            ["tt0000001,8,2024-01-01,Alpha Movie"],
        )
        result = load_watched_with_dates(csv_path)
        assert result == {"tt0000001": "2024-01-01"}

    def test_missing_const_column_raises(self, tmp_path):
        csv_path = _write_csv(
            tmp_path / "ratings.csv",
            "Title ID,Your Rating,Date Rated,Title",
            ["tt0000001,8,2024-01-01,Alpha Movie"],
        )
        with pytest.raises(ValueError, match="Const"):
            load_watched_with_dates(csv_path)

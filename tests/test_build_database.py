"""Tests for 03_build_database.py's TSV parsing.

Regression coverage for: read_tsv_gz used Python's csv.DictReader with
default quoting on IMDb's TSV exports, which are raw tab-separated values
with no CSV-style escaping. A literal '"' in a title/character-name field
(common in alternate titles) made the csv module treat it as the start of
a quoted field and silently merge subsequent physical lines into one
corrupted row until it found a "closing" quote elsewhere in the data —
losing rows with no error. Confirmed against the real dataset: this
dropped 125,188 of 55,134,520 title_akas rows (0.23%) with one surviving
row's 'title' field ballooning to 549,168 characters. Fixed via
quoting=csv.QUOTE_NONE, which matches IMDb's actual documented format.
"""

from __future__ import annotations

import gzip
import importlib

build_database = importlib.import_module("03_build_database")


def _write_tsv_gz(path, header: str, rows: list[str]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(header + "\n")
        for row in rows:
            fh.write(row + "\n")


class TestReadTsvGz:
    def test_reads_all_rows_including_embedded_quotes(self, tmp_path, monkeypatch):
        monkeypatch.setattr(build_database, "RAW_DIR", str(tmp_path))
        _write_tsv_gz(
            tmp_path / "sample.tsv.gz",
            "titleId\tordering\ttitle\tregion",
            [
                'tt0000001\t1\tThe "Great" Escape\tUS',
                "tt0000002\t1\tA Normal Title\tGB",
                'tt0000003\t1\t"Quoted" from start\tFR',
            ],
        )

        rows = list(build_database.read_tsv_gz("sample.tsv.gz"))

        assert len(rows) == 3, (
            "Rows were merged/lost — a stray quote character corrupted parsing"
        )
        assert rows[0]["title"] == 'The "Great" Escape'
        assert rows[1]["title"] == "A Normal Title"
        assert rows[2]["title"] == '"Quoted" from start'

    def test_null_sentinel_becomes_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(build_database, "RAW_DIR", str(tmp_path))
        _write_tsv_gz(
            tmp_path / "sample.tsv.gz",
            "titleId\tregion",
            ["tt0000001\t\\N"],
        )

        rows = list(build_database.read_tsv_gz("sample.tsv.gz"))

        assert rows[0]["region"] is None

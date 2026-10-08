import gzip
import time

from pipeline.postgres.name_basics_index import build_index, lookup_nconst_index, search_index


def _write_name_basics(tmp_path, rows):
    path = tmp_path / "name.basics.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("nconst\tprimaryName\tbirthYear\tdeathYear\tprimaryProfession\tknownForTitles\n")
        for row in rows:
            f.write("\t".join(row) + "\n")
    return str(path)


class TestNameBasicsIndex:
    def test_build_then_search_returns_matching_candidates(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0000001", "Jane Fixture", "1920", "\\N", "actress", "tt0000001,tt0000002"),
            ("nm0000002", "John Other", "1930", "1990", "actor", "tt0000003"),
        ])
        index_path = str(tmp_path / "index.db")
        rows_written = build_index(name_basics_path, index_path)
        assert rows_written == 2

        results = search_index(index_path, name_basics_path, "Jane Fixture")
        assert len(results) == 1
        assert results[0]["nconst"] == "nm0000001"
        assert results[0]["birth_year"] == 1920
        assert results[0]["known_for_titles"] == ["tt0000001", "tt0000002"]

    def test_search_normalizes_accents_case_and_whitespace(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0000003", "Aimée Leigh", "\\N", "\\N", "actress", "tt0000005"),
        ])
        index_path = str(tmp_path / "index.db")
        build_index(name_basics_path, index_path)
        results = search_index(index_path, name_basics_path, "aimee  LEIGH")
        assert len(results) == 1
        assert results[0]["primary_name"] == "Aimée Leigh"

    def test_no_match_returns_empty_list(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0000001", "Jane Fixture", "1920", "\\N", "actress", "tt0000001"),
        ])
        index_path = str(tmp_path / "index.db")
        build_index(name_basics_path, index_path)
        assert search_index(index_path, name_basics_path, "Nobody Here") == []

    def test_search_builds_index_lazily_on_first_call(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0000001", "Jane Fixture", "1920", "\\N", "actress", "tt0000001"),
        ])
        index_path = str(tmp_path / "index.db")
        assert not (tmp_path / "index.db").exists()
        results = search_index(index_path, name_basics_path, "Jane Fixture")
        assert (tmp_path / "index.db").exists()
        assert len(results) == 1

    def test_lookup_nconst_finds_exact_person(self, tmp_path):
        name_basics_path = _write_name_basics(tmp_path, [
            ("nm0000001", "Jane Fixture", "1920", "\\N", "actress", "tt0000001"),
        ])
        index_path = str(tmp_path / "index.db")
        build_index(name_basics_path, index_path)
        identity = lookup_nconst_index(index_path, name_basics_path, "nm0000001")
        assert identity["primary_name"] == "Jane Fixture"
        assert lookup_nconst_index(index_path, name_basics_path, "nm9999999") is None

    def test_repeated_search_after_index_built_is_fast(self, tmp_path):
        # Build a larger synthetic catalog (2000 rows) to make the
        # unindexed-vs-indexed timing difference actually measurable,
        # rather than asserting against noise at a handful of rows.
        rows = [(f"nm{i:07d}", f"Fixture Person {i}", "1950", "\\N", "actor", "tt0000001") for i in range(2000)]
        name_basics_path = _write_name_basics(tmp_path, rows)
        index_path = str(tmp_path / "index.db")
        build_index(name_basics_path, index_path)   # one-time cost, not timed

        t0 = time.time()
        for _ in range(20):
            search_index(index_path, name_basics_path, "Fixture Person 1999")
        elapsed = time.time() - t0
        # 20 indexed lookups against 2000 rows must be comfortably
        # sub-second -- a real scan-per-call approach would instead
        # scale with catalog size on every single call.
        assert elapsed < 1.0

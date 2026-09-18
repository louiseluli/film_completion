import sqlite3

from pipeline.postgres.language_country_audit import (
    find_suspicious_spoken_languages,
    normalize_country_codes,
    normalize_language_code,
)


class TestNormalizeLanguageCode:
    def test_known_tmdb_quirk_cn_maps_to_zh(self):
        code, anomalies = normalize_language_code("cn")
        assert code == "zh"
        assert anomalies == ["tmdb_nonstandard_code:cn->zh"]

    def test_known_tmdb_quirk_xx_maps_to_none(self):
        code, anomalies = normalize_language_code("xx")
        assert code is None
        assert anomalies == ["tmdb_nonstandard_code:xx->None"]

    def test_well_formed_code_passes_through_clean(self):
        code, anomalies = normalize_language_code("en")
        assert code == "en"
        assert anomalies == []

    def test_missing_code_flagged(self):
        code, anomalies = normalize_language_code(None)
        assert code is None
        assert anomalies == ["missing_original_language"]

    def test_malformed_code_flagged_but_passed_through(self):
        code, anomalies = normalize_language_code("eng")
        assert code == "eng"
        assert anomalies == ["non_alpha2_language_code:eng"]


class TestNormalizeCountryCodes:
    def test_well_formed_codes_pass_through_clean(self):
        codes, anomalies = normalize_country_codes(["US", "GB"])
        assert codes == ["US", "GB"]
        assert anomalies == []

    def test_malformed_code_flagged(self):
        codes, anomalies = normalize_country_codes(["US", "us"])
        assert codes == ["US", "us"]
        assert anomalies == ["non_alpha2_country_code:us"]

    def test_empty_list(self):
        codes, anomalies = normalize_country_codes([])
        assert codes == []
        assert anomalies == []

    def test_none_input(self):
        codes, anomalies = normalize_country_codes(None)
        assert codes == []
        assert anomalies == []


class TestFindSuspiciousSpokenLanguages:
    def _conn(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, spoken_languages TEXT)")
        return conn

    def test_flags_titles_at_or_above_threshold(self):
        conn = self._conn()
        conn.execute("INSERT INTO title_enrichment VALUES ('tt1', ?)",
                     ['[{"iso":"en"},{"iso":"it"},{"iso":"la"},{"iso":"fr"},{"iso":"es"}]'])
        conn.execute("INSERT INTO title_enrichment VALUES ('tt2', ?)", ['[{"iso":"en"}]'])
        result = find_suspicious_spoken_languages(conn, ["tt1", "tt2"], threshold=5)
        assert result == [("tt1", 5)]

    def test_ignores_titles_outside_the_requested_set(self):
        conn = self._conn()
        conn.execute("INSERT INTO title_enrichment VALUES ('tt1', ?)",
                     ['[{"iso":"en"},{"iso":"it"},{"iso":"la"},{"iso":"fr"},{"iso":"es"}]'])
        result = find_suspicious_spoken_languages(conn, ["tt2"], threshold=5)
        assert result == []

    def test_sorted_descending_by_count(self):
        conn = self._conn()
        conn.execute("INSERT INTO title_enrichment VALUES ('tt1', ?)", [
            "[" + ",".join(['{"iso":"en"}'] * 6) + "]"])
        conn.execute("INSERT INTO title_enrichment VALUES ('tt2', ?)", [
            "[" + ",".join(['{"iso":"en"}'] * 9) + "]"])
        result = find_suspicious_spoken_languages(conn, ["tt1", "tt2"], threshold=5)
        assert result == [("tt2", 9), ("tt1", 6)]

    def test_null_spoken_languages_excluded(self):
        conn = self._conn()
        conn.execute("INSERT INTO title_enrichment VALUES ('tt1', NULL)")
        result = find_suspicious_spoken_languages(conn, ["tt1"], threshold=1)
        assert result == []

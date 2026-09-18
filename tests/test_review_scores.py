import sqlite3

from pipeline.postgres.review_scores import normalize_score, reconcile_review_scores


class TestNormalizeScore:
    def test_percent(self):
        r = normalize_score("80%")
        assert r.value == 80.0
        assert r.method == "percent_direct"

    def test_fraction_out_of_10(self):
        r = normalize_score("7.1/10")
        assert r.value == 71.0
        assert r.method == "x_of_10_scaled"

    def test_fraction_out_of_100(self):
        r = normalize_score("47/100")
        assert r.value == 47.0
        assert r.method == "x_of_100_scaled"

    def test_fraction_out_of_5(self):
        r = normalize_score("3.5/5")
        assert r.value == 70.0
        assert r.method == "x_of_5_scaled"

    def test_comma_decimal_fraction_out_of_10_fixed(self):
        # This is the bug found in pipeline.enrich._normalize_score:
        # float("8,5") raises ValueError there and silently returns None.
        r = normalize_score("8,5/10")
        assert r.value == 85.0
        assert r.method == "x_of_10_scaled"

    def test_comma_decimal_fraction_out_of_5_fixed(self):
        r = normalize_score("4,42/5")
        assert r.value == 88.4
        assert r.method == "x_of_5_scaled"

    def test_plain_number_assumed_out_of_10(self):
        r = normalize_score("8")
        assert r.value == 80.0
        assert r.method == "unscaled_assumed_out_of_10"

    def test_plain_number_assumed_out_of_100(self):
        r = normalize_score("85")
        assert r.value == 85.0
        assert r.method == "unscaled_assumed_out_of_100"

    def test_empty_string(self):
        r = normalize_score("")
        assert r.value is None
        assert r.method == "empty"

    def test_none(self):
        r = normalize_score(None)
        assert r.value is None
        assert r.method == "empty"

    def test_unparseable_fraction(self):
        r = normalize_score("N/A")
        assert r.value is None
        assert r.method == "unparseable_fraction"

    def test_zero_denominator(self):
        r = normalize_score("5/0")
        assert r.value is None
        assert r.method == "invalid_denominator"


class TestReconcileReviewScores:
    def _sconn(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("""
            CREATE TABLE title_review_scores (
                tconst TEXT, source_qid TEXT, source_name TEXT, score TEXT,
                score_normalized REAL, review_count INTEGER, determination_qid TEXT, retrieved_at TEXT
            )
        """)
        return conn

    def test_recomputes_normalized_value_ignoring_stale_cache(self):
        conn = self._sconn()
        # cached score_normalized is wrong/stale (None, from the comma bug) --
        # reconcile must recompute, not trust it.
        conn.execute(
            "INSERT INTO title_review_scores VALUES ('tt1', 'Q1', 'IMDb', '8,5/10', NULL, 100, NULL, '2026-01-01')"
        )
        rows = reconcile_review_scores(conn, None, ["tt1"])
        assert len(rows) == 1
        tconst, source_id, source_name, raw, normalized, review_count, score_type, retrieved_at, prov, method = rows[0]
        assert tconst == "tt1"
        assert raw == "8,5/10"
        assert normalized == 85.0
        assert method == "x_of_10_scaled"
        assert prov == "wikidata"

    def test_filters_to_requested_tconsts_only(self):
        conn = self._sconn()
        conn.execute("INSERT INTO title_review_scores VALUES ('tt1', 'Q1', 'X', '80%', 80.0, 1, NULL, NULL)")
        conn.execute("INSERT INTO title_review_scores VALUES ('tt2', 'Q1', 'X', '90%', 90.0, 1, NULL, NULL)")
        rows = reconcile_review_scores(conn, None, ["tt1"])
        assert len(rows) == 1
        assert rows[0][0] == "tt1"

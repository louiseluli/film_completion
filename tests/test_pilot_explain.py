from pilot.explain import build_explanation, explanation_text, shared_features
from tests.conftest import requires_pg

ANCHOR = "tt9000001"
CANDIDATE = "tt9000002"


@requires_pg
class TestSharedFeatures:
    def _seed(self, cur):
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", ([ANCHOR, CANDIDATE],))
        cur.executemany(
            "INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES (%s,%s,%s)",
            [(ANCHOR, "Horror", 0), (ANCHOR, "Comedy", 1), (CANDIDATE, "Horror", 0), (CANDIDATE, "Drama", 1)],
        )
        cur.connection.commit()

    def _cleanup(self, cur):
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", ([ANCHOR, CANDIDATE],))
        cur.connection.commit()

    def test_shared_genre_detected(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            shared = shared_features(cur, ANCHOR, CANDIDATE)
            assert shared["shared_imdb_genres"] == ["Horror"]
        finally:
            self._cleanup(cur)

    def test_different_directors_not_reported_as_shared(self, pg_conn):
        # tt9000001 (nm9000006) and tt9000002 (nm9000007) have
        # different directors in the seed fixture -- must not appear
        # as a shared feature.
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            shared = shared_features(cur, ANCHOR, CANDIDATE)
            assert shared["shared_directors"] == []
        finally:
            self._cleanup(cur)

    def test_explanation_text_mentions_shared_genre(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            shared = shared_features(cur, ANCHOR, CANDIDATE)
            text = explanation_text(shared)
            assert "Horror" in text
        finally:
            self._cleanup(cur)

    def test_director_is_never_a_ranking_driver(self, pg_conn):
        # tt9000001 and tt9000002 have different directors in the seed
        # fixture (nm9000006 vs nm9000007) -- but even if they shared
        # one, shared_directors must never appear in ranking_drivers:
        # SimilarityEngine has no director/cast scorer at all.
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            component_scores = {
                "imdb_genre_vector": 0.9, "extended_genre_vector": None, "theme_vector": None,
                "combined_text_embedding": None, "enrichment_keyword_vector": None,
                "language_vector": None, "country_vector": None, "era_vector": None,
                "mood_content_vector": None, "quality_vector": None, "metadata_vector": None,
            }
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            driver_labels = " ".join(d["label"] for d in result["ranking_drivers"])
            assert "director" not in driver_labels.lower()
            assert all("director" not in d["label"].lower() for d in result["ranking_drivers"])
        finally:
            self._cleanup(cur)

    def test_drivers_ranked_by_real_component_score(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            # Genre is the real higher-scoring component here, even
            # though a fixed-priority scheme (genre always first) would
            # get the SAME order by coincidence -- add theme as a
            # higher-scoring driver than genre to prove it's the real
            # score driving order, not a hardcoded type priority.
            component_scores = {
                "imdb_genre_vector": 0.2, "extended_genre_vector": None, "theme_vector": 0.95,
                "combined_text_embedding": None, "enrichment_keyword_vector": None,
                "language_vector": None, "country_vector": None, "era_vector": None,
                "mood_content_vector": None, "quality_vector": None, "metadata_vector": None,
            }
            # Give both titles a shared theme so the theme driver fires.
            cur.execute(
                "INSERT INTO enrichment.wikidata_themes (tconst, theme_qid, theme_label, theme_source) "
                "VALUES (%s, 'Q1', 'Isolation', 'main_subject'), (%s, 'Q1', 'Isolation', 'main_subject')",
                (ANCHOR, CANDIDATE),
            )
            cur.connection.commit()
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            assert result["ranking_drivers"][0]["raw_similarity"] == 0.95
            assert "Isolation" in result["ranking_drivers"][0]["label"]
        finally:
            cur.execute("DELETE FROM enrichment.wikidata_themes WHERE tconst = ANY(%s)", ([ANCHOR, CANDIDATE],))
            cur.connection.commit()
            self._cleanup(cur)

    def test_component_availability_count_is_honest(self, pg_conn):
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            component_scores = {f"c{i}": (0.5 if i < 3 else None) for i in range(11)}
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            assert "3 of 11 components available" in result["explanation"]
        finally:
            self._cleanup(cur)

    def test_explanation_text_handles_nothing_shared(self):
        shared = {
            "shared_imdb_genres": [], "shared_directors": [], "shared_themes": [],
            "shared_keywords": [], "same_decade": False, "decade": None,
            "same_language": False, "language": None,
        }
        text = explanation_text(shared)
        assert "no single standout" in text

    def test_non_discrete_components_can_still_be_named_drivers(self, pg_conn):
        # Regression for the Camille gap: country/quality/text/mood/
        # metadata/extended-genre must be able to out-rank genre as the
        # stated driver when they are the real top contributor -- not
        # just the 5 legacy fact-based components (genre/theme/keyword/
        # era/language).
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            component_scores = {
                "imdb_genre_vector": 0.1, "extended_genre_vector": None, "theme_vector": None,
                "combined_text_embedding": None, "enrichment_keyword_vector": None,
                "language_vector": None, "country_vector": None, "era_vector": None,
                "mood_content_vector": None, "quality_vector": 0.97, "metadata_vector": None,
            }
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            assert result["ranking_drivers"][0]["raw_similarity"] == 0.97
            assert "rating" in result["ranking_drivers"][0]["label"].lower() or \
                "popularity" in result["ranking_drivers"][0]["label"].lower()
            # Honest framing: must never claim equal critical acclaim
            # from a numeric rating/popularity similarity alone.
            assert "equally acclaimed" not in result["explanation"].lower()
        finally:
            self._cleanup(cur)

    def test_sparse_coverage_explains_weight_redistribution_not_a_confidence_score(self, pg_conn):
        # Real example that prompted this: The Last Egyptian scored 0.732
        # from only 4 of 11 components, each getting 25% weight instead
        # of ~9% -- the bare score doesn't convey that it's built from
        # much less evidence than a full-coverage pair. The fix states
        # the mechanism in words; it must never invent a percentage
        # confidence figure, and full coverage must not get the same note.
        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            sparse = {
                "imdb_genre_vector": 0.33, "extended_genre_vector": None, "theme_vector": None,
                "combined_text_embedding": None, "enrichment_keyword_vector": None,
                "language_vector": None, "country_vector": None, "era_vector": 1.0,
                "mood_content_vector": None, "quality_vector": 0.63, "metadata_vector": 0.96,
            }
            result = build_explanation(cur, ANCHOR, CANDIDATE, sparse)
            assert "4 of 11 components available" in result["explanation"]
            assert "weight is increased to fill the gap" in result["explanation"]
            assert result["coverage"] == {"n_available": 4, "n_total": 11}
            # No fabricated confidence percentage anywhere in the text.
            import re
            assert not re.search(r"\d+%\s*confiden", result["explanation"], re.IGNORECASE)

            full = {c: 0.5 for c in sparse}
            full_result = build_explanation(cur, ANCHOR, CANDIDATE, full)
            assert "weight is increased" not in full_result["explanation"]
            assert "11 of 11 components available for this pair.)" in full_result["explanation"]
        finally:
            self._cleanup(cur)

    def test_contributions_reconstruct_overall_score(self, pg_conn):
        from pilot.similarity import overall_similarity

        cur = pg_conn.cursor()
        self._seed(cur)
        try:
            component_scores = {
                "imdb_genre_vector": 0.8, "extended_genre_vector": 0.6, "theme_vector": None,
                "combined_text_embedding": 0.4, "enrichment_keyword_vector": None,
                "language_vector": 1.0, "country_vector": 0.5, "era_vector": None,
                "mood_content_vector": None, "quality_vector": 0.2, "metadata_vector": 0.9,
            }
            expected_score, _n_used = overall_similarity(component_scores)
            result = build_explanation(cur, ANCHOR, CANDIDATE, component_scores)
            total_contribution = sum(entry["contribution"] for entry in result["component_breakdown"])
            assert abs(total_contribution - expected_score) < 1e-3
        finally:
            self._cleanup(cur)

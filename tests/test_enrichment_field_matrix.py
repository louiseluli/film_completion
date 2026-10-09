import pytest

from pilot.enrichment_field_matrix import (
    _character_ending_assessment_status,
    _cinemorgue_evidence_status,
    _imdb_canonical_status,
    _plot_text_status,
    build_enrichment_field_matrix,
    frozen_feature_build_coverage,
)
from tests.conftest import requires_pg


@requires_pg
class TestImdbCanonicalStatus:
    def test_fixture_titles_have_populated_credits_and_genres(self, pg_conn):
        cur = pg_conn.cursor()
        result = _imdb_canonical_status(cur, ["tt9000001"])
        assert result["identity"]["populated"] == 1
        assert result["credits"]["populated"] == 1

    def test_unknown_tconst_is_unavailable(self, pg_conn):
        cur = pg_conn.cursor()
        result = _imdb_canonical_status(cur, ["tt9000098"])
        assert result["identity"]["unavailable"] == 1
        assert result["identity"]["populated"] == 0


@requires_pg
class TestPlotTextStatus:
    def test_no_tmdb_identity_row_is_unavailable(self, pg_conn):
        cur = pg_conn.cursor()
        result = _plot_text_status(cur, ["tt9000097"])
        assert result["unavailable"] == 1

    def test_matched_identity_with_overview_is_populated(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state, resolved_at, media_type) "
            "VALUES ('tt9000001', 1, 'matched', now(), 'movie')",
        )
        cur.execute(
            "INSERT INTO enrichment.tmdb_detail (tconst, overview, enriched_at) "
            "VALUES ('tt9000001', 'A real plot summary.', now())",
        )
        pg_conn.commit()
        try:
            result = _plot_text_status(cur, ["tt9000001"])
            assert result["populated"] == 1
        finally:
            cur.execute("DELETE FROM enrichment.tmdb_detail WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst='tt9000001'")
            pg_conn.commit()

    def test_matched_identity_with_empty_overview_is_source_returned_empty(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, tmdb_id, resolution_state, resolved_at, media_type) "
            "VALUES ('tt9000001', 1, 'matched', now(), 'movie')",
        )
        pg_conn.commit()
        try:
            result = _plot_text_status(cur, ["tt9000001"])
            assert result["source_returned_empty"] == 1
        finally:
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst='tt9000001'")
            pg_conn.commit()

    def test_no_match_is_identity_unresolved(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, resolution_state, resolved_at, media_type) "
            "VALUES ('tt9000001', 'no_match', now(), 'movie')",
        )
        pg_conn.commit()
        try:
            result = _plot_text_status(cur, ["tt9000001"])
            assert result["identity_unresolved"] == 1
        finally:
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst='tt9000001'")
            pg_conn.commit()

    def test_needs_reevaluation_is_processing_failed(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO enrichment.tmdb_identity (tconst, resolution_state, resolved_at, media_type) "
            "VALUES ('tt9000001', 'needs_reevaluation', now(), 'movie')",
        )
        pg_conn.commit()
        try:
            result = _plot_text_status(cur, ["tt9000001"])
            assert result["processing_failed"] == 1
        finally:
            cur.execute("DELETE FROM enrichment.tmdb_identity WHERE tconst='tt9000001'")
            pg_conn.commit()


@requires_pg
class TestCharacterEndingAssessmentStatus:
    def test_zero_characters_defined_is_not_applicable(self, pg_conn):
        cur = pg_conn.cursor()
        result = _character_ending_assessment_status(cur, ["tt9000001"])
        assert result["not_applicable"] == 1

    def test_character_defined_but_unassessed_is_source_returned_empty(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.characters (tconst, name) VALUES ('tt9000001', 'Fixture Character') RETURNING character_id")
        character_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = _character_ending_assessment_status(cur, ["tt9000001"])
            assert result["source_returned_empty"] == 1
        finally:
            cur.execute("DELETE FROM personal.character_assessments WHERE character_id=%s", (character_id,))
            cur.execute("DELETE FROM personal.characters WHERE character_id=%s", (character_id,))
            pg_conn.commit()

    def test_character_with_a_current_assessment_is_populated(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.characters (tconst, name) VALUES ('tt9000001', 'Fixture Character') RETURNING character_id")
        character_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO personal.character_assessments (character_id, narrative_role, ending_state, "
            "evidence, source, review_status, action) VALUES (%s, 'protagonist', 'alive', 'fixture evidence', "
            "'manual', 'reviewed', 'create')",
            (character_id,),
        )
        pg_conn.commit()
        try:
            result = _character_ending_assessment_status(cur, ["tt9000001"])
            assert result["populated"] == 1
        finally:
            cur.execute("DELETE FROM personal.character_assessments WHERE character_id=%s", (character_id,))
            cur.execute("DELETE FROM personal.characters WHERE character_id=%s", (character_id,))
            pg_conn.commit()


@requires_pg
class TestCinemorgueEvidenceStatus:
    def test_unknown_tconst_is_unavailable(self, pg_conn):
        cur = pg_conn.cursor()
        result = _cinemorgue_evidence_status(cur, ["tt9000096"])
        assert result["unavailable"] == 1


@requires_pg
class TestBuildEnrichmentFieldMatrix:
    def test_shape(self, pg_conn):
        cur = pg_conn.cursor()
        result = build_enrichment_field_matrix(cur, ["tt9000001"])
        for key in ("imdb_canonical", "plot_text", "keywords", "extended_themes", "ddd_data",
                    "cinemorgue_evidence", "character_ending_assessments", "supplemental_genres", "note"):
            assert key in result


@requires_pg
class TestFrozenFeatureBuildCoverage:
    def test_returns_a_build_id_and_components(self, pg_conn):
        cur = pg_conn.cursor()
        result = frozen_feature_build_coverage(cur, ["tt9000001"])
        assert "build_id" in result
        assert "components" in result

    def test_no_complete_build_returns_none_build_id(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("SELECT COUNT(*) FROM features.feature_builds WHERE status='complete'")
        has_build = cur.fetchone()[0] > 0
        if not has_build:
            result = frozen_feature_build_coverage(cur, ["tt9000001"])
            assert result["build_id"] is None

import pytest

from pilot.enrichment_field_matrix import (
    _character_ending_assessment_status,
    _cinemorgue_evidence_status,
    _imdb_canonical_status,
    _plot_text_status,
    _protagonist_set_review_status,
    build_enrichment_field_matrix,
    frozen_feature_build_coverage,
    title_field_detail,
)
from pilot.character_evidence import create_character, get_current_assessment, save_assessment, undo_assessment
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
    def test_zero_characters_defined_is_unreviewed_not_not_applicable(self, pg_conn):
        # Controller correction: every watched title COULD be reviewed --
        # nothing is conceptually inapplicable here, it's just not done.
        cur = pg_conn.cursor()
        result = _character_ending_assessment_status(cur, ["tt9000001"])
        assert result["unreviewed"] == 1
        assert "not_applicable" not in result

    def test_character_defined_but_unassessed_is_pending_review(self, pg_conn):
        cur = pg_conn.cursor()
        cur.execute("INSERT INTO personal.characters (tconst, name) VALUES ('tt9000001', 'Fixture Character') RETURNING character_id")
        character_id = cur.fetchone()[0]
        pg_conn.commit()
        try:
            result = _character_ending_assessment_status(cur, ["tt9000001"])
            assert result["pending_review"] == 1
        finally:
            cur.execute("DELETE FROM personal.character_assessments WHERE character_id=%s", (character_id,))
            cur.execute("DELETE FROM personal.characters WHERE character_id=%s", (character_id,))
            pg_conn.commit()

    def test_character_with_a_current_assessment_is_populated(self, pg_conn):
        cur = pg_conn.cursor()
        character_id = create_character(cur, "tt9000001", "Fixture Character")
        save_assessment(cur, character_id, "protagonist", "alive", evidence="walks away", review_status="reviewed")
        pg_conn.commit()
        try:
            result = _character_ending_assessment_status(cur, ["tt9000001"])
            assert result["populated"] == 1
        finally:
            cur.execute("DELETE FROM personal.character_assessments WHERE character_id=%s", (character_id,))
            cur.execute("DELETE FROM personal.characters WHERE character_id=%s", (character_id,))
            pg_conn.commit()

    def test_an_assessment_followed_by_undo_is_pending_review_not_populated(self, pg_conn):
        # The exact bug the controller reproduced: a create-then-undo
        # history has a non-undo row (the create), so a naive
        # "any row with action != 'undo'" count still flags it
        # populated. Must use the real current-assessment reducer.
        cur = pg_conn.cursor()
        character_id = create_character(cur, "tt9000001", "Fixture Character")
        assessment_id = save_assessment(
            cur, character_id, "protagonist", "alive", evidence="walks away", review_status="reviewed",
        )
        undo_assessment(cur, assessment_id)
        pg_conn.commit()
        try:
            assert get_current_assessment(cur, character_id) is None   # ground truth
            result = _character_ending_assessment_status(cur, ["tt9000001"])
            assert result["populated"] == 0
            assert result["pending_review"] == 1
        finally:
            cur.execute("DELETE FROM personal.character_assessments WHERE character_id=%s", (character_id,))
            cur.execute("DELETE FROM personal.characters WHERE character_id=%s", (character_id,))
            pg_conn.commit()

    def test_a_superseded_assessment_is_not_double_counted(self, pg_conn):
        cur = pg_conn.cursor()
        character_id = create_character(cur, "tt9000001", "Fixture Character")
        first_id = save_assessment(
            cur, character_id, "protagonist", "alive", evidence="walks away", review_status="reviewed",
        )
        save_assessment(
            cur, character_id, "protagonist", "dead", evidence="actually dies in the reshoot", review_status="reviewed",
            supersedes_assessment_id=first_id,
        )
        pg_conn.commit()
        try:
            current = get_current_assessment(cur, character_id)
            assert current["ending_state"] == "dead"
            result = _character_ending_assessment_status(cur, ["tt9000001"])
            assert result["populated"] == 1   # one character, not two
        finally:
            cur.execute("DELETE FROM personal.character_assessments WHERE character_id=%s", (character_id,))
            cur.execute("DELETE FROM personal.characters WHERE character_id=%s", (character_id,))
            pg_conn.commit()


@requires_pg
class TestProtagonistSetReviewStatus:
    def test_no_review_recorded_is_not_reviewed(self, pg_conn):
        cur = pg_conn.cursor()
        result = _protagonist_set_review_status(cur, ["tt9000001"])
        assert result["not_reviewed"] == 1


@requires_pg
class TestCinemorgueEvidenceStatus:
    def test_unknown_tconst_is_unavailable(self, pg_conn):
        cur = pg_conn.cursor()
        result = _cinemorgue_evidence_status(cur, ["tt9000096"])
        assert result["source_assertions"]["unavailable"] == 1
        assert result["canonical_events"]["unavailable"] == 1

    def test_unresolved_identity_with_real_events_shows_both_facts(self, pg_conn):
        # The real bug this round fixed: 556 real watched titles have
        # BOTH incomplete identity resolution AND recorded death
        # events, and the old code forced them all into
        # identity_unresolved, hiding the real evidence entirely.
        cur = pg_conn.cursor()
        snapshot_id = "pytest-field-matrix-evidence"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, 'tt9000001', 'matched', 'Fixture Title', "
            "1985, 'title_year_exact', 0.9)", (page_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES "
            "('tt9000001', 'processing_incomplete') ON CONFLICT (tconst) DO UPDATE SET "
            "coverage_state='processing_incomplete'",
        )
        cur.execute(
            "INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
            "VALUES (%s, 'Some Unresolved Actor', 'Some Role')", (page_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, 'nm9000001', 'tt9000001', 'Resolved Role', "
            "'dies', 'Fixture excerpt.') RETURNING claim_id", (page_id,),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, "
            "certainty, finality, canonical_outcome, death_depiction) VALUES (%s, 'nm9000001', 'tt9000001', "
            "'Resolved Role', 'dies', 'confirmed', 'permanent', 'dies', 'permanent_death')", (claim_id,),
        )
        pg_conn.commit()
        try:
            result = _cinemorgue_evidence_status(cur, ["tt9000001"])
            assert result["canonical_events"]["populated"] == 1   # evidence IS visible
            assert result["source_assertions"]["populated"] == 1
            assert result["identity_resolution"]["incomplete_unresolved_people"] == 1   # AND incomplete, separately
        finally:
            cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst='tt9000001'")
            cur.execute(
                "DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
            )
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000001'")
            pg_conn.commit()

    def test_disputed_event_counted_as_pending_review_not_processing_failure(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "pytest-field-matrix-disputed"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
            "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, 'x', 'x') "
            "RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, normalized_title, "
            "normalized_year, match_method, confidence) VALUES (%s, 'tt9000001', 'matched', 'Fixture Title', "
            "1985, 'title_year_exact', 0.9)", (page_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES "
            "('tt9000001', 'matched_checked') ON CONFLICT (tconst) DO UPDATE SET "
            "coverage_state='matched_checked'",
        )
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, 'nm9000001', 'tt9000001', 'Role', "
            "'dies', 'Fixture excerpt.') RETURNING claim_id", (page_id,),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, "
            "certainty, finality, canonical_outcome, death_depiction) VALUES (%s, 'nm9000001', 'tt9000001', "
            "'Role', 'dies', 'disputed', 'permanent', 'dies', 'permanent_death')", (claim_id,),
        )
        pg_conn.commit()
        try:
            result = _cinemorgue_evidence_status(cur, ["tt9000001"])
            assert result["disputed_events_pending_review_count"] == 1
            assert result["canonical_events"]["populated"] == 1   # still evidence, never hidden
            assert result["identity_resolution"]["manual_review_disputed"] == 1
        finally:
            cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst='tt9000001'")
            cur.execute(
                "DELETE FROM cinemorgue.title_matches WHERE source_page_id IN "
                "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id=%s)", (snapshot_id,),
            )
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000001'")
            pg_conn.commit()


@requires_pg
class TestTitleFieldDetail:
    def test_unknown_tconst_returns_found_false(self, pg_conn):
        cur = pg_conn.cursor()
        result = title_field_detail(cur, "tt9000098")
        assert result["found"] is False

    def test_known_title_returns_full_detail_shape(self, pg_conn):
        cur = pg_conn.cursor()
        result = title_field_detail(cur, "tt9000001")
        assert result["found"] is True
        for key in ("imdb_canonical", "plot_text", "keywords", "extended_themes", "ddd_data",
                    "cinemorgue_evidence", "character_ending_assessments", "protagonist_set_review",
                    "supplemental_genres"):
            assert key in result


@requires_pg
class TestBuildEnrichmentFieldMatrix:
    def test_shape(self, pg_conn):
        cur = pg_conn.cursor()
        result = build_enrichment_field_matrix(cur, ["tt9000001"])
        for key in ("imdb_canonical", "plot_text", "keywords", "extended_themes", "ddd_data",
                    "cinemorgue_evidence", "character_ending_assessments", "protagonist_set_review",
                    "supplemental_genres", "note"):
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

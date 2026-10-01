"""Runs the REAL feature builder (pipeline.postgres.build_features.
build_watched_features) against fixture data and proves the Cinemorgue
evidence-selection contract (reporting.cinemorgue_feature_evidence)
actually reaches its output -- not just that the view itself computes
settled/disputed correctly (test_cinemorgue_feature_evidence.py already
covers that), but that build_features.py reads through it and a
disputed event is excluded from death_content_vector while the title
otherwise builds normally.
"""
import pytest

from pipeline.postgres.build_features import build_watched_features
from tests.conftest import requires_pg

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"


@requires_pg
class TestBuildWatchedFeaturesReadsSettledEvidence:
    def _cleanup(self, cur, build_id, snapshot_id, original_coverage_state):
        cur.execute("DELETE FROM features.title_person_sets WHERE build_id = %s", (build_id,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (build_id,))
        cur.execute("DELETE FROM features.title_vectors WHERE build_id = %s", (build_id,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (build_id,))
        cur.execute(
            "DELETE FROM cinemorgue.death_events WHERE claim_id IN (SELECT claim_id FROM "
            "cinemorgue.outcome_claims WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s))", (snapshot_id,),
        )
        cur.execute(
            "DELETE FROM cinemorgue.outcome_claims WHERE source_page_id IN "
            "(SELECT id FROM cinemorgue.source_pages WHERE snapshot_id = %s)", (snapshot_id,),
        )
        cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id = %s", (snapshot_id,))
        cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id = %s", (snapshot_id,))
        # Restore whatever state this shared seed title was actually in
        # before this test touched it -- another test earlier in the
        # same suite run may already have committed it to something
        # other than the seed's original 'not_attempted', and assuming
        # a fixed baseline here would silently clobber that.
        cur.execute(
            "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = %s WHERE tconst = 'tt9000001'",
            (original_coverage_state,),
        )
        cur.connection.commit()

    def test_disputed_event_excluded_from_death_content_vector_output(self, pg_conn):
        cur = pg_conn.cursor()
        build_id = "pytest-feature-build-quarantine"
        snapshot_id = "feature-build-fixture"
        cur.execute("SELECT coverage_state FROM cinemorgue.title_snapshot_attempts WHERE tconst = 'tt9000001'")
        original_coverage_state = cur.fetchone()[0]
        try:
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = 'matched_checked' "
                "WHERE tconst = 'tt9000001'",
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Feature One', 'title', 0, "
                "'x', 'x') RETURNING id", (snapshot_id,),
            )
            page_id = cur.fetchone()[0]

            def insert_event(nconst, character, certainty):
                cur.execute(
                    "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
                    "outcome_claimed, original_text_excerpt) VALUES (%s, 'tt9000001', %s, %s, 'dies', 'x') "
                    "RETURNING claim_id", (page_id, nconst, character),
                )
                claim_id = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
                    "canonical_outcome) VALUES (%s, %s, 'tt9000001', %s, %s, 'dies')",
                    (claim_id, nconst, character, certainty),
                )

            insert_event("nm9000001", "Confirmed Character", "confirmed")
            insert_event("nm9000002", "Disputed Character", "disputed")
            pg_conn.commit()

            build_watched_features(
                pg_conn, build_id, sentence_model_name=MODEL_NAME,
                sentence_model_revision="main", normalize_embeddings=True,
            )

            cur.execute(
                "SELECT vector FROM features.title_vectors WHERE build_id = %s AND tconst = 'tt9000001' "
                "AND component = 'death_content_vector'", (build_id,),
            )
            vector = cur.fetchone()[0]
            # [total, male, female, unknown_sex, film_sourced, artist_sourced]
            # -- total must count only the settled (confirmed) event.
            assert vector[0] == 1.0

            cur.execute(
                "SELECT available FROM features.coverage_masks WHERE build_id = %s AND tconst = 'tt9000001' "
                "AND component = 'death_content_vector'", (build_id,),
            )
            assert cur.fetchone()[0] is True

            # The title's other features build normally regardless --
            # quarantine is this one component, not the whole title.
            cur.execute(
                "SELECT count(*) FROM features.title_vectors WHERE build_id = %s AND tconst = 'tt9000001' "
                "AND component = 'metadata_vector'", (build_id,),
            )
            assert cur.fetchone()[0] == 1
        finally:
            self._cleanup(cur, build_id, snapshot_id, original_coverage_state)

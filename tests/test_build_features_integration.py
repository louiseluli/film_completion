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
    def _cleanup(self, cur, build_id, snapshot_id, original_coverage_state, tconst="tt9000001"):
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
            "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = %s WHERE tconst = %s",
            (original_coverage_state, tconst),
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

            def insert_event(nconst, character, certainty, canonical_outcome="dies"):
                cur.execute(
                    "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
                    "outcome_claimed, original_text_excerpt) VALUES (%s, 'tt9000001', %s, %s, 'dies', 'x') "
                    "RETURNING claim_id", (page_id, nconst, character),
                )
                claim_id = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
                    "canonical_outcome) VALUES (%s, %s, 'tt9000001', %s, %s, %s)",
                    (claim_id, nconst, character, certainty, canonical_outcome),
                )

            # Every scenario this evidence policy must handle correctly,
            # on one title, verified against the REAL persisted output:
            insert_event("nm9000001", "Confirmed Character", "confirmed")                              # settled death: counts
            insert_event("nm9000002", "Disputed Character", "disputed")                                 # disputed: excluded
            insert_event("nm9000003", "Possible Unresolved Character", "possible", "unresolved")        # BTTF regression: excluded
            insert_event("nm9000004", "Survivor Character", "confirmed", "survives")                    # settled survives: excluded from death count
            insert_event("nm9000005", "Multi Event Actor", "confirmed")                                 # settled death #2
            insert_event("nm9000005", "Multi Event Actor Doppelganger", "confirmed")                    # same actor, settled death #3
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
            # -- total must count exactly the 3 settled deaths (Confirmed
            # Character + Multi Event Actor's two events), excluding the
            # disputed, unresolved, and survives records entirely.
            assert vector[0] == 3.0

            # The multi-event actor's two events must both be counted
            # (event-level), while a films-with-death query for that
            # same actor still sees exactly one film (title-level) --
            # the same distinction test_cinemorgue_feature_evidence.py
            # proves at the view level, now checked post-build too.
            cur.execute(
                "SELECT count(*) FROM reporting.cinemorgue_feature_evidence "
                "WHERE nconst = 'nm9000005' AND evidence_class = 'settled_death'",
            )
            assert cur.fetchone()[0] == 2
            cur.execute(
                "SELECT count(DISTINCT tconst) FROM reporting.cinemorgue_feature_evidence "
                "WHERE nconst = 'nm9000005' AND evidence_class = 'settled_death'",
            )
            assert cur.fetchone()[0] == 1

            cur.execute(
                "SELECT available FROM features.coverage_masks WHERE build_id = %s AND tconst = 'tt9000001' "
                "AND component = 'death_content_vector'", (build_id,),
            )
            assert cur.fetchone()[0] is True

            # Missing evidence (a title with zero Cinemorgue engagement
            # at all, e.g. tt9000009 in the seed, left untouched by this
            # test) must come back unavailable, never a fabricated zero
            # vector implying "checked, confirmed no deaths".
            cur.execute(
                "SELECT available, reason FROM features.coverage_masks WHERE build_id = %s "
                "AND tconst = 'tt9000009' AND component = 'death_content_vector'", (build_id,),
            )
            available, reason = cur.fetchone()
            assert available is False
            assert reason == "cinemorgue_not_matched_or_not_yet_processed"

            # The title's other features build normally regardless --
            # quarantine is this one component, not the whole title.
            cur.execute(
                "SELECT count(*) FROM features.title_vectors WHERE build_id = %s AND tconst = 'tt9000001' "
                "AND component = 'metadata_vector'", (build_id,),
            )
            assert cur.fetchone()[0] == 1
        finally:
            self._cleanup(cur, build_id, snapshot_id, original_coverage_state)

    def test_disputed_and_uncertain_only_title_is_unavailable_not_a_fabricated_zero(self, pg_conn):
        # The exact real Back to the Future shape (3 disputed + 2
        # possible/unresolved, zero settled) must come back
        # UNAVAILABLE for death_content_vector, not an available
        # [0,...] -- a confirmed zero and "we don't actually know" are
        # different facts, and only title_cinemorgue_status's
        # page_matched_no_death_information state (truly zero claims
        # for anyone) earns the former.
        cur = pg_conn.cursor()
        build_id = "pytest-feature-build-unknowns"
        snapshot_id = "feature-build-fixture-unknowns"
        cur.execute("SELECT coverage_state FROM cinemorgue.title_snapshot_attempts WHERE tconst = 'tt9000002'")
        original_coverage_state = cur.fetchone()[0]
        try:
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = 'matched_checked' "
                "WHERE tconst = 'tt9000002'",
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Feature Two', 'title', 0, "
                "'x', 'x') RETURNING id", (snapshot_id,),
            )
            page_id = cur.fetchone()[0]

            def insert_event(nconst, character, certainty, canonical_outcome):
                cur.execute(
                    "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
                    "outcome_claimed, original_text_excerpt) VALUES (%s, 'tt9000002', %s, %s, 'dies', 'x') "
                    "RETURNING claim_id", (page_id, nconst, character),
                )
                claim_id = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
                    "canonical_outcome) VALUES (%s, %s, 'tt9000002', %s, %s, %s)",
                    (claim_id, nconst, character, certainty, canonical_outcome),
                )

            insert_event("nm9000001", "Disputed Character", "disputed", "dies")
            insert_event("nm9000002", "Possible Unresolved Character", "possible", "unresolved")
            pg_conn.commit()

            build_watched_features(
                pg_conn, build_id, sentence_model_name=MODEL_NAME,
                sentence_model_revision="main", normalize_embeddings=True,
            )
            cur.execute(
                "SELECT available, reason FROM features.coverage_masks WHERE build_id = %s "
                "AND tconst = 'tt9000002' AND component = 'death_content_vector'", (build_id,),
            )
            available, reason = cur.fetchone()
            assert available is False
            assert reason == "only_disputed_or_uncertain_evidence_no_settled_death"
            cur.execute(
                "SELECT count(*) FROM features.title_vectors WHERE build_id = %s AND tconst = 'tt9000002' "
                "AND component = 'death_content_vector'", (build_id,),
            )
            assert cur.fetchone()[0] == 0   # genuinely absent, not a zero vector
        finally:
            self._cleanup(cur, build_id, snapshot_id, original_coverage_state, tconst="tt9000002")

    def test_survival_only_title_does_not_imply_zero_deaths(self, pg_conn):
        # "Explicit actor survival must not imply that the entire film
        # contains no deaths" -- a title whose only Cinemorgue evidence
        # is one actor surviving must not read as a confirmed zero
        # death count either; other characters' fates are simply
        # unknown from this evidence alone.
        cur = pg_conn.cursor()
        build_id = "pytest-feature-build-survival-only"
        snapshot_id = "feature-build-fixture-survival-only"
        cur.execute("SELECT coverage_state FROM cinemorgue.title_snapshot_attempts WHERE tconst = 'tt9000003'")
        original_coverage_state = cur.fetchone()[0]
        try:
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = 'matched_checked' "
                "WHERE tconst = 'tt9000003'",
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Feature Three', 'title', 0, "
                "'x', 'x') RETURNING id", (snapshot_id,),
            )
            page_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
                "outcome_claimed, original_text_excerpt) VALUES (%s, 'tt9000003', 'nm9000001', 'Survivor', "
                "'survives', 'x') RETURNING claim_id", (page_id,),
            )
            claim_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
                "canonical_outcome) VALUES (%s, 'nm9000001', 'tt9000003', 'Survivor', 'confirmed', 'survives')",
                (claim_id,),
            )
            pg_conn.commit()

            build_watched_features(
                pg_conn, build_id, sentence_model_name=MODEL_NAME,
                sentence_model_revision="main", normalize_embeddings=True,
            )
            cur.execute(
                "SELECT available, reason FROM features.coverage_masks WHERE build_id = %s "
                "AND tconst = 'tt9000003' AND component = 'death_content_vector'", (build_id,),
            )
            available, reason = cur.fetchone()
            assert available is False
            assert reason == "only_disputed_or_uncertain_evidence_no_settled_death"
        finally:
            self._cleanup(cur, build_id, snapshot_id, original_coverage_state, tconst="tt9000003")

    def test_unresolved_cast_with_zero_evidence_is_unavailable_not_a_confirmed_zero(self, pg_conn):
        # A title whose Cinemorgue coverage_state is 'processing_incomplete'
        # (title_cinemorgue_status: 'incomplete_unresolved_people') has NOT
        # had its own page fully checked -- the cast still isn't fully
        # matched. Zero death_events rows here means "nothing found so
        # far", not "checked everyone, found nothing": only a title whose
        # own page reached 'matched_checked' (status 'complete' or
        # 'page_matched_no_death_information') earns a genuine confirmed
        # zero. This was a real bug (16 real watched titles affected),
        # not just a wording issue -- verified directly against v5's
        # persisted output before this fix.
        cur = pg_conn.cursor()
        build_id = "pytest-feature-build-unresolved-cast"
        cur.execute("SELECT coverage_state FROM cinemorgue.title_snapshot_attempts WHERE tconst = 'tt9000004'")
        original_coverage_state = cur.fetchone()[0]
        try:
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = 'processing_incomplete' "
                "WHERE tconst = 'tt9000004'",
            )
            pg_conn.commit()

            build_watched_features(
                pg_conn, build_id, sentence_model_name=MODEL_NAME,
                sentence_model_revision="main", normalize_embeddings=True,
            )
            cur.execute(
                "SELECT available, reason FROM features.coverage_masks WHERE build_id = %s "
                "AND tconst = 'tt9000004' AND component = 'death_content_vector'", (build_id,),
            )
            available, reason = cur.fetchone()
            assert available is False
            assert reason == "cinemorgue_page_not_fully_checked_no_evidence_yet"
            cur.execute(
                "SELECT count(*) FROM features.title_vectors WHERE build_id = %s "
                "AND tconst = 'tt9000004' AND component = 'death_content_vector'", (build_id,),
            )
            assert cur.fetchone()[0] == 0
        finally:
            cur.execute("DELETE FROM features.title_person_sets WHERE build_id = %s", (build_id,))
            cur.execute("DELETE FROM features.coverage_masks WHERE build_id = %s", (build_id,))
            cur.execute("DELETE FROM features.title_vectors WHERE build_id = %s", (build_id,))
            cur.execute("DELETE FROM features.feature_builds WHERE build_id = %s", (build_id,))
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state = %s WHERE tconst = 'tt9000004'",
                (original_coverage_state,),
            )
            pg_conn.commit()

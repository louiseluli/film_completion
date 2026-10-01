"""reporting.cinemorgue_feature_evidence is the one evidence-selection
contract feature generation, statistics, filters, and explanations
should all read through -- settled excludes disputed events without
excluding anything else about the title, and event-level vs film-level
counts are kept distinct so a dual-role actor's two events in one film
can't silently inflate a "films where this actor dies" count.
"""
import pytest

from tests.conftest import requires_pg


@requires_pg
class TestCinemorgueFeatureEvidence:
    def _cleanup(self, cur, snapshot_id):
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
        cur.connection.commit()

    def _insert_event(self, cur, page_id, nconst, tconst, character, certainty, outcome="dies"):
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, %s, %s, 'x') RETURNING claim_id",
            (page_id, tconst, nconst, character, outcome),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
            "canonical_outcome) VALUES (%s, %s, %s, %s, %s, %s)",
            (claim_id, nconst, tconst, character, certainty, outcome),
        )

    def test_settled_excludes_disputed_but_not_other_claims_on_the_same_title(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture"
        try:
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', 'Fixture Feature One', 'title', 0, "
                "'x', 'x') RETURNING id", (snapshot_id,),
            )
            page_id = cur.fetchone()[0]
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Confirmed", "confirmed")
            self._insert_event(cur, page_id, "nm9000002", "tt9000001", "Disputed", "disputed")
            pg_conn.commit()

            cur.execute(
                "SELECT character_name FROM reporting.cinemorgue_feature_evidence "
                "WHERE tconst = 'tt9000001' AND settled",
            )
            assert {r[0] for r in cur.fetchall()} == {"Confirmed"}

            cur.execute(
                "SELECT character_name FROM reporting.cinemorgue_feature_evidence WHERE tconst = 'tt9000001'",
            )
            assert {r[0] for r in cur.fetchall()} == {"Confirmed", "Disputed"}
        finally:
            self._cleanup(cur, snapshot_id)

    def test_evidence_source_type_maps_page_type_to_legacy_vocabulary(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-2"
        try:
            cur.execute(
                "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
                "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
            )
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Feature One', 'title', 0, "
                "'x', 'x') RETURNING id", (snapshot_id,),
            )
            title_page_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
                "namespace, raw_wikitext, content_sha256) VALUES (%s, 'p1', 'Fixture Actor', 'person', 0, "
                "'x', 'x') RETURNING id", (snapshot_id,),
            )
            person_page_id = cur.fetchone()[0]
            self._insert_event(cur, title_page_id, "nm9000001", "tt9000001", "From Title Page", "confirmed")
            self._insert_event(cur, person_page_id, "nm9000002", "tt9000002", "From Person Page", "confirmed")
            pg_conn.commit()

            cur.execute(
                "SELECT character_name, evidence_source_type FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name IN ('From Title Page', 'From Person Page')",
            )
            assert dict(cur.fetchall()) == {"From Title Page": "film", "From Person Page": "artist"}
        finally:
            self._cleanup(cur, snapshot_id)

    def test_event_count_and_distinct_film_count_stay_separate(self, pg_conn):
        # A dual-role/doppelganger actor can have two genuine death
        # events in the SAME film (e.g. a composite character split
        # into two claims). The event count must reflect both; a
        # "films containing a qualifying death" count must still see
        # exactly one film, not two.
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-3"
        try:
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
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Character A", "confirmed")
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Character A Doppelganger", "confirmed")
            pg_conn.commit()

            cur.execute(
                "SELECT count(*) FROM reporting.cinemorgue_feature_evidence "
                "WHERE nconst = 'nm9000001' AND settled",
            )
            event_count = cur.fetchone()[0]
            cur.execute(
                "SELECT count(DISTINCT tconst) FROM reporting.cinemorgue_feature_evidence "
                "WHERE nconst = 'nm9000001' AND settled",
            )
            film_count = cur.fetchone()[0]
            assert event_count == 2
            assert film_count == 1
        finally:
            self._cleanup(cur, snapshot_id)

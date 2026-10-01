"""reporting.cinemorgue_feature_evidence is the one evidence-selection
contract feature generation, statistics, filters, and explanations
should all read through. evidence_class (migration 037) is the
authoritative field -- settled_death / settled_survives / uncertain /
disputed / identity_unresolved are mutually exclusive, so a death count
can never be inflated by a survival, an unresolved claim, or a
disputed one, no matter how undisputed that unresolved claim happens
to be. Event-level vs film-level counts are also kept distinct so a
dual-role actor's two events in one film can't silently inflate a
"films where this actor dies" count.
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

    def _insert_event(self, cur, page_id, nconst, tconst, character, certainty,
                       outcome="dies", canonical_outcome=None):
        if canonical_outcome is None:
            canonical_outcome = outcome
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, tconst, nconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, %s, %s, %s, %s, 'x') RETURNING claim_id",
            (page_id, tconst, nconst, character, outcome),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, certainty, "
            "canonical_outcome) VALUES (%s, %s, %s, %s, %s, %s)",
            (claim_id, nconst, tconst, character, certainty, canonical_outcome),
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

    def test_back_to_the_future_regression_unresolved_possible_is_not_settled(self, pg_conn):
        # The real bug this migration fixes: Back to the Future's
        # "Libyan Terrorist" and "Terrorist Van Driver" -- certainty=
        # possible, canonical_outcome=unresolved ("possibly killed...
        # we learn they crash later" with no resolution ever given) --
        # were counted as settled deaths purely because nothing
        # disputed them. There is no dispute because there is no
        # settled claim to dispute in the first place.
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-bttf"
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
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Libyan Terrorist",
                                "possible", outcome="dies", canonical_outcome="unresolved")
            pg_conn.commit()

            cur.execute(
                "SELECT evidence_class, settled FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'Libyan Terrorist'",
            )
            assert cur.fetchone() == ("possible", False)
        finally:
            self._cleanup(cur, snapshot_id)

    def test_possible_dies_is_not_settled_purely_because_outcome_says_dies(self, pg_conn):
        # Second correction: certainty='possible' must never settle
        # regardless of canonical_outcome -- 34 real rows exist where
        # outcome='dies' but certainty is only 'possible'. A merely
        # possible death is not a resolved one.
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-possible-dies"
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
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Possibly Dead",
                                "possible", outcome="dies", canonical_outcome="dies")
            pg_conn.commit()
            cur.execute(
                "SELECT evidence_class, settled FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'Possibly Dead'",
            )
            assert cur.fetchone() == ("possible", False)
        finally:
            self._cleanup(cur, snapshot_id)

    def test_probable_dies_still_settles(self, pg_conn):
        # Confirms the policy didn't over-tighten: 'probable' (a real,
        # reasonably confident classification, distinct from 'possible')
        # must still settle -- only 'disputed' and 'possible' are
        # excluded by certainty.
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-probable"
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
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Probably Dead",
                                "probable", outcome="dies", canonical_outcome="dies")
            pg_conn.commit()
            cur.execute(
                "SELECT evidence_class, settled FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'Probably Dead'",
            )
            assert cur.fetchone() == ("settled_death", True)
        finally:
            self._cleanup(cur, snapshot_id)

    def test_disputed_dies_is_not_settled_regardless_of_outcome(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-disputed"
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
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Disputed Death",
                                "disputed", outcome="dies", canonical_outcome="dies")
            pg_conn.commit()
            cur.execute(
                "SELECT evidence_class, settled FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'Disputed Death'",
            )
            assert cur.fetchone() == ("disputed", False)
        finally:
            self._cleanup(cur, snapshot_id)

    def test_confirmed_survival_is_its_own_class_not_a_death(self, pg_conn):
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-survives"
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
            self._insert_event(cur, page_id, "nm9000001", "tt9000001", "Survivor",
                                "confirmed", outcome="survives", canonical_outcome="survives")
            pg_conn.commit()
            cur.execute(
                "SELECT evidence_class, settled FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'Survivor'",
            )
            assert cur.fetchone() == ("settled_survives", True)
            # And critically: this must never be counted by a query
            # scoped to settled_death specifically.
            cur.execute(
                "SELECT count(*) FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'Survivor' AND evidence_class = 'settled_death'",
            )
            assert cur.fetchone()[0] == 0
        finally:
            self._cleanup(cur, snapshot_id)

    def test_identity_unresolved_event_is_its_own_class(self, pg_conn):
        # A quarantined direct-link conflict (e.g. the Helen Eigenberg/
        # Brian Sites case) stores nconst=NULL -- that must be its own
        # evidence_class, never silently merged into "uncertain" or
        # "settled".
        cur = pg_conn.cursor()
        snapshot_id = "evidence-fixture-noident"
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
            self._insert_event(cur, page_id, None, "tt9000001", "No Identity",
                                "confirmed", outcome="dies", canonical_outcome="dies")
            pg_conn.commit()
            cur.execute(
                "SELECT evidence_class, settled FROM reporting.cinemorgue_feature_evidence "
                "WHERE character_name = 'No Identity'",
            )
            assert cur.fetchone() == ("identity_unresolved", False)
        finally:
            self._cleanup(cur, snapshot_id)

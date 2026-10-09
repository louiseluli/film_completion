import json

import pytest

from pipeline.postgres.run_watched_first_batch import (
    _claim_snapshot,
    _diff_accounting,
    _event_snapshot,
    _previously_processed_tconsts,
    _unresolved_mention_keys,
    before_state,
    select_manifest,
)
from tests.conftest import requires_pg


class TestPreviouslyProcessedTconsts:
    def test_reads_every_manifest_in_the_directory(self, tmp_path, monkeypatch):
        (tmp_path / "watched_first_batchA_manifest.json").write_text(json.dumps([{"tconst": "tt1"}, {"tconst": "tt2"}]))
        (tmp_path / "watched_first_batchB_manifest.json").write_text(json.dumps([{"tconst": "tt3"}]))
        (tmp_path / "watched_first_batchB_report.json").write_text(json.dumps({"ignored": True}))  # not a manifest
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        assert _previously_processed_tconsts() == {"tt1", "tt2", "tt3"}

    def test_a_non_batch_prefixed_label_is_still_excluded(self, tmp_path, monkeypatch):
        # Real bug this round: the glob used to require the literal
        # substring "batch" right after "watched_first_", so a label
        # like "watched_identity_13" (chosen specifically to avoid
        # confusion with the paused full-catalog Batch 13) silently
        # stopped being excluded from the next run at all.
        (tmp_path / "watched_first_watched_identity_13_manifest.json").write_text(
            json.dumps([{"tconst": "tt4"}]),
        )
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        assert _previously_processed_tconsts() == {"tt4"}

    def test_empty_directory_returns_empty_set(self, tmp_path, monkeypatch):
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        assert _previously_processed_tconsts() == set()


@requires_pg
class TestSelectManifest:
    def test_excludes_previously_processed_tconsts(self, pg_conn, tmp_path, monkeypatch):
        cur = pg_conn.cursor()
        (tmp_path / "watched_first_batchfixture_manifest.json").write_text(json.dumps([{"tconst": "tt9000001"}]))
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))

        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES ('tt9000001', 'processing_incomplete') "
            "ON CONFLICT (tconst) DO UPDATE SET coverage_state='processing_incomplete'",
        )
        cur.execute("INSERT INTO personal.users (user_id, email, external_id) OVERRIDING SYSTEM VALUE "
                    "VALUES (1, 'x@example.com', gen_random_uuid()) ON CONFLICT (user_id) DO NOTHING")
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (1, 'tt9000001', now(), 'watched', 'pytest-fixture')",
        )
        pg_conn.commit()
        try:
            result = select_manifest(cur, 50)
            assert "tt9000001" not in {m["tconst"] for m in result}
        finally:
            cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=1")
            cur.execute("DELETE FROM personal.users WHERE user_id=1")
            cur.execute(
                "UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000001'",
            )
            pg_conn.commit()

    def test_respects_size_limit(self, tmp_path, monkeypatch, pg_conn):
        import pipeline.postgres.run_watched_first_batch as mod

        monkeypatch.setattr(mod, "MANIFEST_DIR", str(tmp_path))
        cur = pg_conn.cursor()
        result = select_manifest(cur, 1)
        assert len(result) <= 1


@requires_pg
class TestBeforeState:
    def test_counts_unresolved_mentions_and_status_for_an_explicit_tconst_list(self, pg_conn):
        cur = pg_conn.cursor()
        result = before_state(cur, ["tt9000001"])
        assert "unresolved_mentions" in result
        assert "status_distribution" in result
        assert isinstance(result["unresolved_mentions"], int)

    def test_empty_tconst_list_returns_zero(self, pg_conn):
        cur = pg_conn.cursor()
        result = before_state(cur, [])
        assert result["unresolved_mentions"] == 0
        assert result["status_distribution"] == {}


def _fact(depiction="permanent_death", finality="permanent", certainty="confirmed", outcome="dies"):
    return {"death_depiction": depiction, "finality": finality, "certainty": certainty, "canonical_outcome": outcome}


class TestDiffAccounting:
    """Unit tests against hand-built snapshots -- no DB needed. Point 3
    of this round's second correction: (nconst, tconst, character_name)
    alone cannot distinguish two separate incidents for the same
    character (event_sequence can), and a claims_inserted/
    death_events_inserted GROSS count conflates three different kinds
    of change (a brand-new source assertion, an existing one just now
    attributable to a resolved identity, and a reclassification of an
    already-known event) that must be reported separately."""

    def test_two_distinct_events_for_the_same_character_are_both_tracked_independently(self):
        # The exact fixture the controller asked for: one character,
        # two SEPARATE incidents (event_sequence 1 and 2). Reclassifying
        # #1 must not overwrite or hide #2, and #2 being added anew
        # must not be mistaken for #1 changing.
        before_events = {("nm1", "tt1", "Ghost", 1): _fact(depiction="temporary_or_reversed_death",
                                                             finality="reversed", outcome="survives")}
        after_events = {
            ("nm1", "tt1", "Ghost", 1): _fact(depiction="temporary_or_reversed_death",
                                               finality="reversed", outcome="survives"),  # unchanged
            ("nm1", "tt1", "Ghost", 2): _fact(),  # a second, later, distinct incident -- newly added
        }
        diff = _diff_accounting(set(), {}, {}, before_events, after_events)
        assert diff["canonical_events_added_count"] == 1
        assert diff["canonical_events_added"][0]["event_sequence"] == 2
        assert diff["reclassified_events_count"] == 0
        assert diff["events_rewritten_unchanged_count"] == 1   # event_sequence=1, untouched

    def test_reclassifying_one_event_does_not_touch_the_others_count(self):
        before_events = {
            ("nm1", "tt1", "Ghost", 1): _fact(depiction="apparent_death", certainty="possible"),
            ("nm1", "tt1", "Ghost", 2): _fact(),
        }
        after_events = {
            ("nm1", "tt1", "Ghost", 1): _fact(depiction="permanent_death", certainty="confirmed"),  # reclassified
            ("nm1", "tt1", "Ghost", 2): _fact(),  # unchanged
        }
        diff = _diff_accounting(set(), {}, {}, before_events, after_events)
        assert diff["reclassified_events_count"] == 1
        assert diff["reclassified_events"][0]["event_sequence"] == 1
        assert diff["events_rewritten_unchanged_count"] == 1
        assert diff["canonical_events_added_count"] == 0

    def test_a_claim_whose_page_character_was_already_an_unresolved_mention_is_newly_attributable(self):
        before_unresolved = {(101, "Jane Mentioned", "Ghost")}   # (source_page_id, mentioned_name, character_name)
        after_claims = {(101, "nm1", "Ghost", "some excerpt"): {"tconst": "tt1", "outcome_claimed": "dies"}}
        diff = _diff_accounting(before_unresolved, {}, after_claims, {}, {})
        assert diff["newly_attributable_existing_source_assertions_count"] == 1
        assert diff["new_source_assertions_acquired_count"] == 0

    def test_a_claim_whose_page_was_never_seen_before_is_a_new_source_assertion(self):
        before_unresolved = set()   # nothing about this page/character was ever queued before
        after_claims = {(202, "nm2", "Bystander", "some other excerpt"): {"tconst": "tt1", "outcome_claimed": "dies"}}
        diff = _diff_accounting(before_unresolved, {}, after_claims, {}, {})
        assert diff["new_source_assertions_acquired_count"] == 1
        assert diff["newly_attributable_existing_source_assertions_count"] == 0

    def test_corroboration_from_a_film_page_and_an_actor_page_are_two_separate_claim_keys(self):
        # Same character, same resolved nconst, same tconst -- but two
        # DIFFERENT source pages (a title page and a person page) each
        # asserting it. Both must remain visible as distinct source
        # assertions, neither collapsing into or overwriting the other.
        after_claims = {
            (1, "nm1", "Ghost", "terse title-page bullet"): {"tconst": "tt1", "outcome_claimed": "dies"},
            (2, "nm1", "Ghost", "detailed person-page paragraph"): {"tconst": "tt1", "outcome_claimed": "dies"},
        }
        diff = _diff_accounting(set(), {}, after_claims, {}, {})
        assert diff["new_source_assertions_acquired_count"] == 2
        source_pages = {e["source_page_id"] for e in diff["new_source_assertions_acquired"]}
        assert source_pages == {1, 2}

    @requires_pg
    def test_snapshots_read_real_tables_for_the_given_tconsts(self, pg_conn):
        cur = pg_conn.cursor()
        assert _unresolved_mention_keys(cur, []) == set()
        assert _claim_snapshot(cur, []) == {}
        assert _event_snapshot(cur, []) == {}
        assert isinstance(_event_snapshot(cur, ["tt9000099"]), dict)

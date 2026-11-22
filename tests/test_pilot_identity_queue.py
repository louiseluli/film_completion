"""Cohort-wide identity queue: tiering is a pure function of evidence,
every mention is classified exactly once, and only actionable tiers are
proposed. Database-backed cases run against the *_test database only."""
import pytest

from pilot.identity_queue import (
    ALL_TIERS, assess_candidate, build_identity_queue, classify_identity_queue, select_actionable, summarize,
    tier_for,
)
from tests.conftest import requires_pg


def cand(nconst="nm1", birth=1950, death=None, professions=("actor",)):
    return {"nconst": nconst, "primary_name": "X", "birth_year": birth, "death_year": death,
            "professions": list(professions)}


class TestAssessCandidate:
    def test_actor_whose_birth_year_fits_is_verified_plausible(self):
        a = assess_candidate(cand(birth=1950), 1990)
        assert a["plausible"] and a["verified_age"]

    def test_born_after_the_film_is_implausible(self):
        a = assess_candidate(cand(birth=1995), 1990)
        assert not a["plausible"] and a["age_status"] == "implausible"

    def test_died_well_before_the_film_is_implausible(self):
        assert not assess_candidate(cand(birth=1900, death=1930), 1990)["plausible"]

    def test_a_non_actor_namesake_is_not_plausible(self):
        a = assess_candidate(cand(professions=("art_director",)), 1990)
        assert not a["plausible"] and not a["profession_ok"]

    def test_an_empty_imdb_stub_is_not_plausible(self):
        assert not assess_candidate(cand(birth=None, professions=()), 1990)["plausible"]

    def test_unknown_birth_year_is_plausible_but_not_verified(self):
        a = assess_candidate(cand(birth=None), 1990)
        assert a["plausible"] and not a["verified_age"]


class TestTierFor:
    def tier(self, candidates, film_year=1990, corroborated=(), character=None, correction=None):
        assessments = [assess_candidate(c, film_year) for c in candidates]
        return tier_for(candidates, assessments, set(corroborated), character, correction)[0]

    def test_no_candidates(self):
        assert self.tier([]) == "no_name_candidate"

    def test_one_verified_plausible_actor_is_actionable(self):
        assert self.tier([cand()]) == "actionable_unique_plausible"

    def test_wikidata_corroboration_upgrades_it(self):
        assert self.tier([cand("nm7")], corroborated={"nm7"}) == "actionable_corroborated"

    def test_corroboration_of_a_different_person_does_not_upgrade(self):
        assert self.tier([cand("nm7")], corroborated={"nm8"}) == "actionable_unique_plausible"

    def test_two_plausible_namesakes_need_a_human_choice(self):
        assert self.tier([cand("nm1"), cand("nm2", birth=1960)]) == "multiple_plausible_candidates"

    def test_a_plausible_actor_plus_an_implausible_namesake_is_still_unique(self):
        assert self.tier([cand("nm1"), cand("nm2", professions=("editor",))]) == "actionable_unique_plausible"

    def test_unknown_birth_year_is_not_actionable(self):
        assert self.tier([cand(birth=None)]) == "candidate_age_unverifiable"

    def test_namesakes_none_plausible(self):
        assert self.tier([cand(birth=2001)]) == "no_plausible_candidate"

    def test_multi_character_claim_is_never_actionable(self):
        assert self.tier([cand()], character="A / B") == "ambiguous_character_attribution"

    def test_an_existing_human_decision_wins(self):
        assert self.tier([cand()], correction={"resolution": "confirmed"}) == "reviewed_confirmed"
        assert self.tier([cand()], correction={"resolution": "left_unresolved"}) == "reviewed_left_unresolved"


class TestSelectActionable:
    def row(self, tier, tconst, name):
        return {"tier": tier, "tconst": tconst, "mentioned_name": name}

    def test_corroborated_first_one_per_film_and_limited(self):
        rows = [self.row("actionable_unique_plausible", "tt1", "A"), self.row("actionable_unique_plausible", "tt1", "B"),
                self.row("actionable_corroborated", "tt2", "C"), self.row("multiple_plausible_candidates", "tt3", "D"),
                self.row("actionable_unique_plausible", "tt3", "E")]
        picked = select_actionable(rows, limit=10)
        assert [r["mentioned_name"] for r in picked] == ["C", "A", "E"]
        assert [r["mentioned_name"] for r in select_actionable(rows, limit=2)] == ["C", "A"]

    def test_every_corroborated_case_is_shown_even_beyond_the_limit(self):
        rows = [self.row("actionable_corroborated", f"tt{i}", f"N{i}") for i in range(5)]
        rows.append(self.row("actionable_unique_plausible", "tt9", "Z"))
        assert len(select_actionable(rows, limit=2)) == 5
        assert [r["mentioned_name"] for r in select_actionable(rows, limit=7)][-1] == "Z"


NAME = "Pytest Queue Actor"
PERSON = "nm9000901"
NAMESAKE = "nm9000902"
FILM = "tt9000002"          # fixture film, 1994, in the cohort via the browser fixture / seeded below
SNAP = "pytest-identity-queue"


def seed_queue_case(pg_conn, *, with_watch=True, birth=1950):
    """One unresolved Cinemorgue mention on a fixture film, with exactly one
    plausible same-named actor in core.persons. Returns ids for cleanup."""
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO core.persons (nconst, primary_name, birth_year, snapshot_id) "
                "VALUES (%s, %s, %s, 'fixture-snapshot') ON CONFLICT DO NOTHING", (PERSON, NAME, birth))
    cur.execute("INSERT INTO core.person_professions (nconst, profession, rank) VALUES (%s, 'actor', 1) "
                "ON CONFLICT DO NOTHING", (PERSON,))
    # A same-named editor makes the name ambiguous in core.persons, as real unresolved mentions are: reconciliation
    # cannot resolve it by name alone, only through a confirmed identity. (Implausible, so the queue tier is unchanged.)
    cur.execute("INSERT INTO core.persons (nconst, primary_name, birth_year, snapshot_id) "
                "VALUES (%s, %s, 1980, 'fixture-snapshot') ON CONFLICT DO NOTHING", (NAMESAKE, NAME))
    cur.execute("INSERT INTO core.person_professions (nconst, profession, rank) VALUES (%s, 'editor', 1) "
                "ON CONFLICT DO NOTHING", (NAMESAKE,))
    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now()) ON CONFLICT DO NOTHING", (SNAP,),
    )
    cur.execute(
        "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, namespace, "
        "raw_wikitext, content_sha256) VALUES (%s, 'iq1', 'Fixture Feature Two (1994)', 'title', 0, %s, 'x') RETURNING id",
        (SNAP, f"== Male Deaths ==\n* [[{NAME}]] [''Test Role'']: Shot by a stranger.\n"),
    )
    page_id = cur.fetchone()[0]
    cur.execute("INSERT INTO cinemorgue.title_matches (source_page_id, tconst, match_status, match_method) "
                "VALUES (%s, %s, 'matched', 'title_year_exact')", (page_id, FILM))
    cur.execute("INSERT INTO cinemorgue.unresolved_mentions (source_page_id, mentioned_name, character_name) "
                "VALUES (%s, %s, 'Test Role') RETURNING id", (page_id, NAME))
    mention_id = cur.fetchone()[0]
    user_id = None
    if with_watch:
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-iq@example.com') RETURNING user_id")
        user_id = cur.fetchone()[0]
        cur.execute("INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
                    "VALUES (%s, %s, now(), 'watched', 'fixture')", (user_id, FILM))
    pg_conn.commit()
    return {"page_id": page_id, "mention_id": mention_id, "user_id": user_id}


def cleanup_queue_case(pg_conn, ids):
    cur = pg_conn.cursor()
    pg_conn.rollback()
    cur.execute("DELETE FROM personal.identity_corrections WHERE mentioned_name=%s", (NAME,))
    cur.execute("DELETE FROM cinemorgue.person_identity_candidates WHERE mentioned_name=%s", (NAME,))
    # a reconciliation run for the fixture film derives claims/events/coverage -- remove them
    cur.execute("DELETE FROM cinemorgue.death_event_sources WHERE claim_id IN "
                "(SELECT claim_id FROM cinemorgue.outcome_claims WHERE tconst=%s)", (FILM,))
    cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst=%s", (FILM,))
    cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst=%s", (FILM,))
    cur.execute("DELETE FROM cinemorgue.page_categories WHERE source_page_id=%s", (ids["page_id"],))
    cur.execute("DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id=%s", (ids["page_id"],))
    cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst=%s", (FILM,))
    cur.execute("DELETE FROM cinemorgue.unresolved_mentions WHERE source_page_id=%s", (ids["page_id"],))
    cur.execute("DELETE FROM cinemorgue.title_matches WHERE source_page_id=%s", (ids["page_id"],))
    cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (SNAP,))
    cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (SNAP,))
    if ids["user_id"]:
        cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (ids["user_id"],))
        cur.execute("DELETE FROM personal.users WHERE user_id=%s", (ids["user_id"],))
    cur.execute("DELETE FROM core.person_professions WHERE nconst = ANY(%s)", ([PERSON, NAMESAKE],))
    cur.execute("DELETE FROM core.persons WHERE nconst = ANY(%s)", ([PERSON, NAMESAKE],))
    pg_conn.commit()


def no_catalog(_name):
    return []


@requires_pg
class TestQueueAgainstTheDatabase:
    def test_the_mention_is_classified_once_and_proposed_with_evidence(self, pg_conn):
        ids = seed_queue_case(pg_conn)
        try:
            cur = pg_conn.cursor()
            rows = [r for r in classify_identity_queue(cur, no_catalog) if r["mentioned_name"] == NAME]
            assert len(rows) == 1 and rows[0]["tier"] == "actionable_unique_plausible"
            summary = summarize(classify_identity_queue(cur, no_catalog))
            assert set(summary["counts_by_tier"]) == set(ALL_TIERS)
            assert sum(summary["counts_by_tier"].values()) == summary["total"]

            queue = build_identity_queue(cur, no_catalog, limit=25)
            case = next(c for c in queue["cases"] if c["mentioned_name"] == NAME)
            assert case["primary_title"] == "Fixture Feature Two"
            assert NAME in case["film_page_excerpt"]
            assert case["candidates"][0]["nconst"] == PERSON
            assert case["candidates"][0]["assessment"]["plausible"] is True
            assert case["current_correction"] is None
        finally:
            cleanup_queue_case(pg_conn, ids)

    def test_a_film_outside_the_watched_cohort_is_not_in_the_queue(self, pg_conn):
        ids = seed_queue_case(pg_conn, with_watch=False)
        try:
            cur = pg_conn.cursor()
            cur.execute("SELECT count(*) FROM personal.watch_sessions WHERE tconst=%s", (FILM,))
            if cur.fetchone()[0]:
                pytest.skip("fixture film is already watched by another fixture in this database")
            assert not [r for r in classify_identity_queue(cur, no_catalog) if r["mentioned_name"] == NAME]
        finally:
            cleanup_queue_case(pg_conn, ids)

    def test_a_human_decision_moves_the_mention_out_of_the_actionable_tiers(self, pg_conn):
        from pilot.identity_review import leave_unresolved
        ids = seed_queue_case(pg_conn)
        try:
            cur = pg_conn.cursor()
            leave_unresolved(cur, NAME, FILM, note="not sure")
            pg_conn.commit()
            row = next(r for r in classify_identity_queue(cur, no_catalog) if r["mentioned_name"] == NAME)
            assert row["tier"] == "reviewed_left_unresolved"
        finally:
            cleanup_queue_case(pg_conn, ids)

    def test_an_actor_page_that_links_the_candidates_imdb_id_is_shown_as_evidence(self, pg_conn):
        ids = seed_queue_case(pg_conn)
        cur = pg_conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, namespace, "
            "raw_wikitext, content_sha256) VALUES (%s, 'iq2', %s, 'person', 0, %s, 'x')",
            (SNAP, NAME, f"[http://www.imdb.com/name/{PERSON}/ {NAME}] (1950 - )\n== Film Deaths ==\n"),
        )
        pg_conn.commit()
        try:
            case = next(c for c in build_identity_queue(cur, no_catalog, limit=25)["cases"] if c["mentioned_name"] == NAME)
            assert case["candidates"][0]["actor_page_links_this_imdb_id"] is True
            assert case["actor_page_found"] is True
        finally:
            cleanup_queue_case(pg_conn, ids)


@requires_pg
class TestCurrentDecisions:
    def test_a_confirmed_decision_is_listed_with_its_film_and_person_and_undo_removes_it(self, pg_conn):
        from pilot.identity_queue import list_current_decisions
        from pilot.identity_review import confirm_identity, undo_correction
        ids = seed_queue_case(pg_conn)
        try:
            cur = pg_conn.cursor()
            cid = confirm_identity(cur, NAME, FILM, PERSON)
            pg_conn.commit()
            row = next(d for d in list_current_decisions(cur) if d["mentioned_name"] == NAME)
            assert row["resolution"] == "confirmed" and row["person"]["nconst"] == PERSON
            assert row["primary_title"] == "Fixture Feature Two" and row["correction_id"] == cid
            undo_correction(cur, cid)
            pg_conn.commit()
            assert not [d for d in list_current_decisions(cur) if d["mentioned_name"] == NAME]
        finally:
            cleanup_queue_case(pg_conn, ids)


@requires_pg
class TestLedgerStats:
    def test_ledger_rows_are_explained_as_standing_plus_superseded_plus_undo_markers(self, pg_conn):
        from pilot.identity_queue import decision_ledger_stats
        from pilot.identity_review import confirm_identity, leave_unresolved, undo_correction
        ids = seed_queue_case(pg_conn)
        try:
            cur = pg_conn.cursor()
            before = decision_ledger_stats(cur)
            first = leave_unresolved(cur, NAME, FILM, note="unsure")
            edited = confirm_identity(cur, NAME, FILM, PERSON, supersedes_correction_id=first)     # edit: supersedes the deferral
            pg_conn.commit()
            mid = decision_ledger_stats(cur)
            assert mid["ledger_rows"] == before["ledger_rows"] + 2
            assert mid["standing_decisions"] == before["standing_decisions"] + 1 and mid["confirmed"] == before["confirmed"] + 1
            assert mid["superseded_rows"] == before["superseded_rows"] + 1
            undo_correction(cur, edited)
            pg_conn.commit()
            after = decision_ledger_stats(cur)
            assert after["ledger_rows"] == before["ledger_rows"] + 3 and after["undo_markers"] == before["undo_markers"] + 1
            assert after["standing_decisions"] == before["standing_decisions"]       # the pair is no longer a standing decision
        finally:
            cleanup_queue_case(pg_conn, ids)

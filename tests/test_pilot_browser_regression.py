"""Browser regression checks for the Recommendation Pilot frontend
(pilot/static/index.html), covering the specific defects an
interactive audit found and this session fixed: stale results after a
pool/Include-Planned-Canceled control change, a crash on overlapping
recommendation runs, no six-anchor enforcement, no failure/retry UI,
and unescaped sourced text in innerHTML.

Runs the REAL pilot app as a subprocess against film_completion_v2_test
on a free local port -- never production, never a mocked frontend.
Skipped entirely (not failed) when Playwright/Chromium or the test
database aren't available, exactly like the requires_pg pattern the
rest of this suite already uses, so a normal `pytest` run never
requires a browser to be installed.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import time

import psycopg2
import pytest

from tests.conftest import EXPECTED_TEST_ROLE, TEST_DATABASE_ENV_VAR, _require_test_database, pg_available

playwright_sync_api = pytest.importorskip(
    "playwright.sync_api", reason="playwright not installed -- browser regression tests are optional",
)

try:
    with playwright_sync_api.sync_playwright() as _p:
        _b = _p.chromium.launch()
        _b.close()
    _CHROMIUM_AVAILABLE = True
except Exception:
    _CHROMIUM_AVAILABLE = False

requires_browser = pytest.mark.skipif(
    not (pg_available and _CHROMIUM_AVAILABLE),
    reason="requires both FILM_COMPLETION_TEST_DATABASE_URL and a working Playwright/Chromium install",
)

BUILD_ID = "pytest-browser-regression"
# tt9000001..07 watched -- SEVEN, deliberately one more than the
# six-anchor cap, so there's an actual 7th checkbox available to click
# and confirm gets rejected (six available checkboxes can only ever
# prove "I clicked everything and 6 ended up checked," never that a
# 7th attempt is refused). 08 unwatched+released (so pool switching
# can be checked by actual membership, not just the displayed count);
# 09 Planned (and carries the XSS payload title); 10 Canceled.
WATCHED = [f"tt900000{i}" for i in range(1, 8)]
UNWATCHED_RELEASED = ["tt9000008"]
PLANNED = "tt9000009"
CANCELED = "tt9000010"
ALL_TCONSTS = WATCHED + UNWATCHED_RELEASED + [PLANNED, CANCELED]
XSS_TITLE = '<img src=x onerror="window.__xss_fired=true">XSS Fixture'


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_server(base_url: str, timeout: float = 15.0) -> None:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"{base_url}/", timeout=1).read()
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"pilot app never became reachable at {base_url}")


@contextlib.contextmanager
def _seeded_fixture(conn):
    cur = conn.cursor()
    _require_test_database(os.environ[TEST_DATABASE_ENV_VAR])
    cur.execute("SELECT current_user")
    if cur.fetchone()[0] != EXPECTED_TEST_ROLE:
        raise RuntimeError("refusing to seed browser-regression fixtures: not connected as the test role")

    cur.execute(
        "INSERT INTO personal.users (user_id, email, external_id) OVERRIDING SYSTEM VALUE "
        "VALUES (1, 'browser-regression@example.com', gen_random_uuid()) ON CONFLICT (user_id) DO NOTHING",
    )
    cur.execute(
        "INSERT INTO features.feature_builds (build_id, status, builder_contract_id, completed_at, manifest) "
        "VALUES (%s, 'complete', 'browser-regression-fixture', now(), '{}') "
        "ON CONFLICT (build_id) DO NOTHING", (BUILD_ID,),
    )
    from pilot.similarity import SIMILARITY_COMPONENTS

    vectors = [(BUILD_ID, t, "imdb_genre_vector", [1.0, 0.0]) for t in ALL_TCONSTS]
    cur.executemany(
        "INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT DO NOTHING", vectors,
    )
    masks = [
        (BUILD_ID, t, component, component in ("imdb_genre_vector", "quality_vector"))
        for t in ALL_TCONSTS for component in SIMILARITY_COMPONENTS
    ]
    cur.executemany(
        "INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT DO NOTHING", masks,
    )
    for t in WATCHED:
        cur.execute(
            "INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) "
            "VALUES (1, %s, now(), 'watched', 'browser-regression-fixture') RETURNING session_id", (t,),
        )
    cur.execute(
        "INSERT INTO enrichment.tmdb_detail (tconst, release_status) VALUES (%s, 'Planned') "
        "ON CONFLICT (tconst) DO UPDATE SET release_status=EXCLUDED.release_status", (PLANNED,),
    )
    cur.execute(
        "INSERT INTO enrichment.tmdb_detail (tconst, release_status) VALUES (%s, 'Canceled') "
        "ON CONFLICT (tconst) DO UPDATE SET release_status=EXCLUDED.release_status", (CANCELED,),
    )
    cur.execute("SELECT primary_title FROM core.titles WHERE tconst=%s", (PLANNED,))
    original_planned_title = cur.fetchone()[0]
    cur.execute("UPDATE core.titles SET primary_title=%s WHERE tconst=%s", (XSS_TITLE, PLANNED))
    conn.commit()
    try:
        yield
    finally:
        cur.execute(
            "DELETE FROM personal.watch_events WHERE session_id IN "
            "(SELECT session_id FROM personal.watch_sessions WHERE user_id=1)",
        )
        cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=1")
        cur.execute("DELETE FROM personal.users WHERE user_id=1")
        cur.execute("DELETE FROM features.title_vectors WHERE build_id=%s", (BUILD_ID,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s", (BUILD_ID,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id=%s", (BUILD_ID,))
        cur.execute("UPDATE core.titles SET primary_title=%s WHERE tconst=%s", (original_planned_title, PLANNED))
        cur.execute(
            "UPDATE enrichment.tmdb_detail SET release_status=NULL WHERE tconst IN (%s, %s)", (PLANNED, CANCELED),
        )
        conn.commit()


@pytest.fixture(scope="module")
def browser_pilot(request):
    """Module-scoped: one seeded fixture + one subprocess server + one
    browser, reused across every test function below so this file
    doesn't pay the ~2s app-startup cost per test."""
    if not (pg_available and _CHROMIUM_AVAILABLE):
        pytest.skip("requires both the test database and a working Playwright/Chromium install")

    conninfo = os.environ[TEST_DATABASE_ENV_VAR]
    conn = psycopg2.connect(conninfo)
    with _seeded_fixture(conn):
        port = _free_port()
        env = dict(os.environ)
        env["FILM_COMPLETION_PG_DATABASE_URL"] = conninfo
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "pilot.app:app", "--port", str(port), "--host", "127.0.0.1"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            _wait_for_server(base_url)
            with playwright_sync_api.sync_playwright() as p:
                browser = p.chromium.launch()
                try:
                    yield base_url, browser
                finally:
                    browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    conn.close()


@pytest.fixture
def page(browser_pilot):
    base_url, browser = browser_pilot
    pg = browser.new_page(viewport={"width": 1280, "height": 1100})
    page_errors = []
    pg.on("pageerror", lambda exc: page_errors.append(str(exc)))
    pg.goto(base_url + "/", wait_until="networkidle")
    # The product shows a few (5) recommendations per anchor; these pool/membership
    # checks need every fixture candidate visible, so widen the page's list size.
    pg.evaluate("REC_TOP_N = 10")
    pg.page_errors = page_errors  # type: ignore[attr-defined]
    yield pg
    pg.close()


@requires_browser
class TestPoolRefresh:
    def test_switching_pool_status_refreshes_without_a_second_click(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        checkboxes[0].click()
        page.click("#show-recs")
        page.wait_for_selector("#anchors .anchor-block")
        page.wait_for_timeout(400)

        page.click('input[name="pool-status"][value="unwatched"]')
        page.wait_for_timeout(600)
        unwatched_text = page.text_content("#anchors")
        assert "Pool: unwatched" in unwatched_text

        page.click('input[name="pool-status"][value="all"]')
        page.wait_for_timeout(600)
        all_text = page.text_content("#anchors")
        assert "Pool: all" in all_text
        # Not just a different label -- the released-unwatched fixture
        # must actually be present as real result membership once the
        # pool includes unwatched titles.
        assert "Fixture Feature Eight" in all_text
        assert page.page_errors == []

    def test_include_unreleased_toggle_changes_result_membership(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        checkboxes[0].click()
        page.click('input[name="pool-status"][value="all"]')
        page.click("#show-recs")
        page.wait_for_selector("#anchors .anchor-block")
        page.wait_for_timeout(500)
        before_text = page.text_content("#anchors")
        assert "Fixture Feature Ten" not in before_text  # Canceled, excluded by default

        page.check("#include-unreleased-box")
        page.wait_for_timeout(600)
        after_text = page.text_content("#anchors")
        assert "UNRELEASED (Canceled)" in after_text
        assert page.page_errors == []


@requires_browser
class TestAnchorLimit:
    def test_seventh_anchor_rejected_with_a_clear_message(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        for cb in checkboxes:
            cb.click()
            page.wait_for_timeout(20)
        checked_count = sum(1 for cb in checkboxes if cb.is_checked())
        assert checked_count == 6
        assert "up to 6 anchors" in page.text_content("#shortlist-msg")

    def test_zero_anchors_shows_a_clear_message_not_a_blank_panel(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        page.click("#show-recs")
        page.wait_for_timeout(300)
        assert "pick at least one" in page.text_content("#anchors").lower()


@requires_browser
class TestOverlappingRuns:
    def test_rapid_pool_switches_and_reruns_never_crash(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        checkboxes[0].click()
        checkboxes[1].click()
        page.click("#show-recs")
        page.click('input[name="pool-status"][value="watched"]')
        page.click('input[name="pool-status"][value="all"]')
        page.click("#show-recs")
        page.wait_for_timeout(1200)
        assert page.page_errors == []
        # The page must have settled on real content, not be stuck mid-render.
        assert "Pool: all" in page.text_content("#anchors")


@requires_browser
class TestFailureAndRetry:
    def test_a_failed_request_shows_an_error_with_a_working_retry(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        checkboxes[0].click()

        should_fail = {"value": True}

        def _maybe_abort(route):
            if should_fail["value"]:
                route.abort("failed")
            else:
                route.continue_()

        page.route("**/api/recommendations/**", _maybe_abort)
        page.click("#show-recs")
        page.wait_for_timeout(800)
        error_text = page.text_content(".death-box")
        assert "Could not load recommendations" in error_text
        assert page.query_selector("button:has-text('Retry')") is not None

        should_fail["value"] = False
        page.click("button:has-text('Retry')")
        page.wait_for_timeout(800)
        assert "Could not load" not in page.text_content("#anchors")
        page.unroute("**/api/recommendations/**")


@requires_browser
class TestInertRenderingOfSourcedText:
    def test_html_like_catalog_title_renders_as_text_not_markup(self, page):
        checkboxes = page.query_selector_all("#shortlist input[type=checkbox]")
        for cb in checkboxes:
            if cb.is_checked():
                cb.click()
        checkboxes[0].click()
        page.click('input[name="pool-status"][value="all"]')
        page.check("#include-unreleased-box")
        page.click("#show-recs")
        page.wait_for_timeout(800)

        rendered_text = page.text_content("#anchors")
        assert "XSS Fixture" in rendered_text
        # The onerror handler must never have run, and no stray <img>
        # element from the payload should exist in the live DOM.
        fired = page.evaluate("() => window.__xss_fired === true")
        assert fired is False
        assert page.query_selector('img[src="x"]') is None
        assert page.page_errors == []


@requires_browser
class TestActorFilmographyFilters:
    """Point 2 of the actor-view checkpoint: membership in the
    filmography must not require a documented death, and the filters
    must actually narrow real result membership, not just change a
    label. Seeds its own small fixture directly in the test DB
    (independent of the module-scoped recommendation fixtures above)
    and tears it down itself."""

    def test_no_death_record_film_is_visible_and_filterable(self, browser_pilot):
        base_url, browser = browser_pilot
        conninfo = os.environ[TEST_DATABASE_ENV_VAR]
        conn = psycopg2.connect(conninfo)
        cur = conn.cursor()
        # tt9000001's fixture principals already include nm9000001
        # ("Fixture Actor One") with no death_events row at all --
        # exercises the no-death-info path directly. Add a second
        # film reachable ONLY via an identifier-verified Wikidata cast
        # statement (no title.principals row, no death event either).
        cur.execute(
            "INSERT INTO enrichment.wikidata_cast_statements "
            "(tconst, film_qid, person_qid, person_label, nconst, statement_rank, query_label, raw_binding) "
            "VALUES ('tt9000002', 'Q_fixture_browser_test', 'Q_fixture_person', 'Fixture Actor One', "
            "'nm9000001', 'normal', 'pytest-browser-regression', '{}'::jsonb)",
        )
        conn.commit()
        pg = browser.new_page(viewport={"width": 1280, "height": 1100})
        page_errors = []
        pg.on("pageerror", lambda exc: page_errors.append(str(exc)))
        try:
            pg.goto(base_url + "/", wait_until="networkidle")
            pg.evaluate("renderActorPage('nm9000001')")
            pg.wait_for_timeout(600)
            pg.click("button:has-text('Show catalogued filmography')")
            pg.wait_for_timeout(600)

            results_text = pg.inner_text("div[id^='filmo-'][id$='-results']")
            assert "Fixture Feature One" in results_text    # title.principals, no death event
            assert "Fixture Feature Two" in results_text     # wikidata_cast_statement only, no death event

            # Filtering for a documented-death outcome must correctly
            # EXCLUDE both (neither has any death_events row) --
            # confirms the filter narrows real membership.
            pg.select_option("select[id^='filmo-outcome-']", "documented_death")
            pg.click("button:has-text('Apply filters')")
            pg.wait_for_timeout(600)
            filtered_text = pg.inner_text("div[id^='filmo-'][id$='-results']")
            assert "Fixture Feature One" not in filtered_text
            assert "Fixture Feature Two" not in filtered_text

            assert page_errors == []
        finally:
            pg.close()
            cur.execute(
                "DELETE FROM enrichment.wikidata_cast_statements WHERE tconst='tt9000002' AND nconst='nm9000001'",
            )
            conn.commit()
            conn.close()


@requires_browser
class TestFilmDeathDetailReadsCurrentEvidence:
    """Point 1 of this round's fourth correction: /api/title/{tconst}/deaths
    (and the 'Reveal death details' button's own visibility, gated in
    title_display) must read LIVE Cinemorgue evidence, never gated on
    or mixed with the frozen feature build's own coverage_masks row --
    which the module-scoped browser_pilot fixture above seeds as
    UNAVAILABLE for death_content_vector on every fixture title (only
    imdb_genre_vector/quality_vector are seeded available), so this
    class exercises the real "frozen mask unavailable" case directly,
    with real assertions on visible page text, not just an absent-
    console-errors check."""

    def test_frozen_mask_unavailable_does_not_suppress_current_evidence(self, browser_pilot):
        base_url, browser = browser_pilot
        conninfo = os.environ[TEST_DATABASE_ENV_VAR]
        conn = psycopg2.connect(conninfo)
        cur = conn.cursor()
        snapshot_id = "pytest-deaths-live"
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
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, "
            "outcome_claimed, original_text_excerpt) VALUES (%s, 'nm9000001', 'tt9000001', 'Fixture Victim', "
            "'dies', 'Fixture excerpt: shot to death.') RETURNING claim_id", (page_id,),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, "
            "certainty, finality, canonical_outcome, death_depiction) VALUES (%s, 'nm9000001', 'tt9000001', "
            "'Fixture Victim', 'dies', 'confirmed', 'permanent', 'dies', 'permanent_death')", (claim_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES "
            "('tt9000001', 'processing_incomplete') ON CONFLICT (tconst) DO UPDATE SET "
            "coverage_state='processing_incomplete'",
        )
        conn.commit()
        try:
            cur.execute(
                "SELECT available FROM features.coverage_masks WHERE build_id=%s AND tconst='tt9000001' "
                "AND component='death_content_vector'", (BUILD_ID,),
            )
            # death_content_vector isn't in SIMILARITY_COMPONENTS, so the
            # fixture never seeds a row for it at all -- the real
            # "no_coverage_mask_row" case, not merely available=False.
            assert cur.fetchone() is None, "fixture precondition: frozen mask row must not exist"

            pg = browser.new_page(viewport={"width": 1280, "height": 1100})
            page_errors = []
            pg.on("pageerror", lambda exc: page_errors.append(str(exc)))
            try:
                pg.goto(base_url + "/", wait_until="networkidle")
                pg.evaluate("renderStandaloneFilm('tt9000001')")
                pg.wait_for_timeout(600)
                assert pg.query_selector("button:has-text('Reveal death details')") is not None, (
                    "the reveal button must appear even though the frozen feature-build mask is unavailable"
                )
                pg.click("button:has-text('Reveal death details')")
                pg.wait_for_timeout(600)
                visible = pg.inner_text("#standalone-films")
                assert "Fixture Victim" in visible
                assert "documented death" in visible
                assert "unavailable (no_coverage_mask_row)" in visible or "unavailable" in visible
                assert page_errors == []
            finally:
                pg.close()
        finally:
            cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000001'")
            conn.commit()
            conn.close()

    def test_category_only_page_reports_no_death_information_not_survival(self, browser_pilot):
        base_url, browser = browser_pilot
        conninfo = os.environ[TEST_DATABASE_ENV_VAR]
        conn = psycopg2.connect(conninfo)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES "
            "('tt9000003', 'matched_checked') ON CONFLICT (tconst) DO UPDATE SET coverage_state='matched_checked'",
        )
        conn.commit()
        try:
            pg = browser.new_page(viewport={"width": 1280, "height": 900})
            page_errors = []
            pg.on("pageerror", lambda exc: page_errors.append(str(exc)))
            try:
                pg.goto(base_url + "/", wait_until="networkidle")
                pg.evaluate("renderStandaloneFilm('tt9000003')")
                pg.wait_for_timeout(600)
                pg.click("button:has-text('Reveal death details')")
                pg.wait_for_timeout(600)
                death_box_text = pg.inner_text(".death-box")
                assert "No death information documented" in death_box_text
                # The box explicitly disclaims the two wrong readings
                # of a zero/empty result -- never silently just empty.
                assert "does not mean nobody dies" in death_box_text
                assert "protagonists survive" in death_box_text   # only inside the disclaimer sentence
                assert page_errors == []
            finally:
                pg.close()
        finally:
            cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000003'")
            conn.commit()
            conn.close()

    def test_normal_navigation_via_search_keeps_the_spoiler_gate_then_shows_current_evidence(self, browser_pilot):
        # Same behavior as above, but reached the way a person reaches it
        # (Find a film -> result -> Reveal), not by calling a render
        # function directly: nothing about deaths is visible until the
        # reveal button is clicked, and after it the page says so.
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES "
            "('tt9000003', 'matched_checked') ON CONFLICT (tconst) DO UPDATE SET coverage_state='matched_checked'",
        )
        conn.commit()
        try:
            pg = browser.new_page(viewport={"width": 1280, "height": 900})
            try:
                pg.goto(base_url + "/", wait_until="networkidle")
                pg.fill("#find-film-input", "Fixture Feature Three")
                pg.click("#find-film-btn")
                pg.wait_for_selector("#find-film-results >> text=Fixture Feature Three")
                pg.locator("#find-film-results").get_by_text("(2001)").first.click()
                pg.wait_for_selector("button:has-text('Reveal death details')")
                assert "No death information documented" not in pg.inner_text("#standalone-films")
                pg.click("button:has-text('Reveal death details')")
                pg.wait_for_selector(".death-box")
                assert "No death information documented" in pg.inner_text("#standalone-films")
            finally:
                pg.close()
        finally:
            cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000003'")
            conn.commit()
            conn.close()


@requires_browser
class TestIdentityQueue:
    """The cohort-wide identity queue, driven the way a person drives it:
    load it, read the excerpts and candidate evidence, then confirm, undo,
    defer and correct -- with every edit checked in the TEST database."""

    def _rows(self, cur):
        from tests.test_pilot_identity_queue import NAME
        cur.execute("SELECT action, resolution, nconst, supersedes_correction_id FROM personal.identity_corrections "
                    "WHERE mentioned_name=%s ORDER BY correction_id", (NAME,))
        return cur.fetchall()

    def test_confirm_undo_defer_and_correct_with_visible_state_and_durable_rows(self, browser_pilot):
        from tests.test_pilot_identity_queue import NAME, PERSON, cleanup_queue_case, seed_queue_case
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        ids = seed_queue_case(conn)
        cur = conn.cursor()
        # A real, already-catalogued person to "correct" to (looked up in the pinned snapshot).
        cur.execute("INSERT INTO core.persons (nconst, primary_name, birth_year, snapshot_id) "
                    "VALUES ('nm0000001', 'Fred Astaire', 1899, 'fixture-snapshot') ON CONFLICT DO NOTHING")
        conn.commit()
        pg = browser.new_page(viewport={"width": 1280, "height": 1400})
        errors = []
        pg.on("pageerror", lambda exc: errors.append(str(exc)))
        try:
            pg.goto(base_url + "/", wait_until="networkidle")
            pg.click("#identity-queue-btn")
            pg.wait_for_selector(".iq-case")
            card = pg.locator(".iq-case", has_text=NAME)
            text = card.inner_text()
            # excerpts and candidate evidence are on the card
            assert "Fixture Feature Two" in text and "Test Role" in text
            assert "Film page:" in text and "Shot by a stranger" in text
            assert PERSON in text and "born 1950" in text and "credited as actor/actress on IMDb" in text
            summary = pg.inner_text("#identity-queue-results")
            assert "unresolved mentions" in summary and "all classified" in summary

            # Confirm the candidate
            card.get_by_role("button", name="Confirm " + NAME).click()
            pg.wait_for_selector(".iq-case:has-text('Reconciled')")
            assert f"confirmed {PERSON}" in pg.locator(".iq-case", has_text=NAME).inner_text()
            assert self._rows(cur) == [("create", "confirmed", PERSON, None)]

            # Undo it
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Undo").click()
            pg.wait_for_selector(".iq-case:has-text('Decision undone'):has-text('Reconciled')")
            assert "Your decision" not in pg.locator(".iq-case", has_text=NAME).inner_text()
            conn.commit()
            assert [r[0] for r in self._rows(cur)] == ["create", "undo"]

            # Defer with a note
            card = pg.locator(".iq-case", has_text=NAME)
            card.locator("input[id^=iq-note-]").fill("cannot tell")
            card.get_by_role("button", name="Defer").click()
            pg.wait_for_selector(".iq-case:has-text('deferred')")
            assert "cannot tell" in pg.locator(".iq-case", has_text=NAME).inner_text()
            conn.commit()
            assert self._rows(cur)[-1][:2] == ("create", "left_unresolved")

            # Correct: look up another IMDb id (real pinned snapshot), then confirm it
            card = pg.locator(".iq-case", has_text=NAME)
            card.locator("input[id^=iq-nconst-]").fill("nm0000001")
            card.get_by_role("button", name="Look up").click()
            pg.wait_for_selector(".iq-case:has-text('Confirm this person')")
            assert "Fred Astaire" in pg.locator(".iq-case", has_text=NAME).inner_text()
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Confirm this person").click()
            pg.wait_for_selector(".iq-case:has-text('confirmed nm0000001'):has-text('Reconciled')")
            conn.commit()
            last = self._rows(cur)[-1]
            assert last[:3] == ("edit", "confirmed", "nm0000001") and last[3] is not None   # supersedes the deferral

            # A malformed id is refused client-side, nothing is written
            before = len(self._rows(cur))
            card = pg.locator(".iq-case", has_text=NAME)
            card.locator("input[id^=iq-nconst-]").fill("not-an-id")
            card.get_by_role("button", name="Look up").click()
            pg.wait_for_selector(".iq-case:has-text('Enter an IMDb person id')")
            conn.commit()
            assert len(self._rows(cur)) == before
            assert errors == []
        finally:
            pg.close()
            conn.rollback()
            cur.execute("DELETE FROM personal.identity_corrections WHERE mentioned_name=%s", (NAME,))
            conn.commit()
            cleanup_queue_case(conn, ids)
            cur.execute("DELETE FROM core.persons WHERE nconst='nm0000001'")
            conn.commit()
            conn.close()

    def _claims(self, cur):
        from tests.test_pilot_identity_queue import FILM
        cur.execute("SELECT count(*) FROM cinemorgue.outcome_claims WHERE tconst=%s AND nconst IS NOT NULL", (FILM,))
        return cur.fetchone()[0]

    def test_confirming_reconciles_the_film_and_refreshes_open_film_and_actor_views(self, browser_pilot):
        from tests.test_pilot_identity_queue import FILM, NAME, PERSON, cleanup_queue_case, seed_queue_case
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        ids = seed_queue_case(conn)
        cur = conn.cursor()
        pg = browser.new_page(viewport={"width": 1280, "height": 1600})
        errors = []
        pg.on("pageerror", lambda exc: errors.append(str(exc)))
        try:
            pg.goto(base_url + "/#identity-queue", wait_until="networkidle")    # the direct route opens the queue
            pg.wait_for_selector(".iq-case")
            card = pg.locator(".iq-case", has_text=NAME)
            card.get_by_role("button", name="Open film").click()
            pg.wait_for_selector("#standalone-films [data-view='film:%s']" % FILM)
            pg.evaluate("renderActorPage('%s')" % PERSON)
            pg.wait_for_selector("#standalone-films [data-view='actor:%s']" % PERSON)
            film_block = pg.locator("#standalone-films [data-view='film:%s']" % FILM)
            pg.evaluate("document.querySelector(\"[data-view='film:%s']\").dataset.stale = '1'" % FILM)
            assert self._claims(cur) == 0

            card.get_by_role("button", name="Confirm " + NAME).click()
            pg.wait_for_selector(".iq-case:has-text('Reconciled')")
            conn.commit()
            assert self._claims(cur) == 1                       # reconciliation really derived the claim
            # both open views were re-rendered (the stale marker is gone) and are still open exactly once
            pg.wait_for_selector("#standalone-films [data-view='film:%s'][data-stale]" % FILM, state="detached")
            pg.wait_for_selector("#standalone-films [data-view='actor:%s']" % PERSON)
            assert pg.locator("#standalone-films [data-view='film:%s']" % FILM).count() == 1
            assert pg.locator("#standalone-films [data-view='actor:%s']" % PERSON).count() == 1

            # Undo withdraws the identity AND reconciles: the derived claim is gone again
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Undo").click()
            pg.wait_for_selector(".iq-case:has-text('Decision undone'):has-text('Reconciled')")
            conn.commit()
            assert self._claims(cur) == 0
            assert errors == []
        finally:
            pg.close()
            conn.rollback()
            cleanup_queue_case(conn, ids)
            conn.close()

    def test_a_failed_reconciliation_keeps_the_decision_and_offers_a_retry(self, browser_pilot):
        from tests.test_pilot_identity_queue import NAME, PERSON, cleanup_queue_case, seed_queue_case
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        ids = seed_queue_case(conn)
        cur = conn.cursor()
        pg = browser.new_page(viewport={"width": 1280, "height": 1600})
        try:
            pg.goto(base_url + "/", wait_until="networkidle")
            pg.click("#identity-queue-btn")
            pg.wait_for_selector(".iq-case")
            pg.route("**/api/identity-review/title/*/reconcile",
                     lambda route: route.fulfill(status=500, content_type="application/json", body='{"detail": "boom"}'))
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Confirm " + NAME).click()
            pg.wait_for_selector(".iq-reconcile-failed")
            text = pg.locator(".iq-case", has_text=NAME).inner_text()
            assert "Your decision was saved, but reconciling this film failed: boom" in text
            assert f"confirmed {PERSON}" in text                      # the decision is shown as saved
            conn.commit()
            cur.execute("SELECT resolution, nconst FROM personal.identity_corrections WHERE mentioned_name=%s", (NAME,))
            assert cur.fetchall() == [("confirmed", PERSON)]

            pg.unroute("**/api/identity-review/title/*/reconcile")
            pg.get_by_role("button", name="Retry reconciliation").click()
            pg.wait_for_selector(".iq-case:has-text('Reconciled')")
            assert pg.locator(".iq-reconcile-failed").count() == 0
        finally:
            pg.close()
            conn.rollback()
            cleanup_queue_case(conn, ids)
            conn.close()


@requires_browser
class TestReviewSet:
    def test_strongest_reasons_use_real_contributions_and_surface_content_reasons(self, page):
        html = page.evaluate("""() => renderTopReasons({
            score: 0.5, n_components_used: 6, component_breakdown: [1,2,3,4,5,6,7],
            ranking_drivers: [
              {label: 'Same original language (en)', contribution: 0.12, component: 'language_vector'},
              {label: 'From the same decade (1970s)', contribution: 0.11, component: 'era_vector'},
              {label: 'Same origin country (US)', contribution: 0.10, component: 'country_vector'},
              {label: 'Shares the genre(s) Horror', contribution: 0.08, component: 'imdb_genre_vector'},
              {label: 'Some overlap in plot/overview text', contribution: 0.05, component: 'combined_text_embedding'},
              {label: 'ignored, zero contribution', contribution: 0, component: 'theme_vector'}]})""")
        page.set_content("<div id='x'>" + html + "</div>")
        text = page.inner_text("#x")
        assert text.count("% of the score") == 3                      # top three overall, each with its share
        assert "24% of the score" in text                             # 0.12 / 0.5
        assert "Strongest content reasons" in text                    # metadata crowded the top three
        assert "Shares the genre(s) Horror (16%)" in text and "plot/overview text (10%)" in text
        assert "ignored, zero contribution" not in text
        assert "6 of 7 components had data for this pair" in text
        none = page.evaluate("""() => renderTopReasons({score: 0.3, n_components_used: 2, component_breakdown: [1,2],
            ranking_drivers: [{label: 'From the same decade (1970s)', contribution: 0.3, component: 'era_vector'}]})""")
        page.set_content("<div id='y'>" + none + "</div>")
        assert "No content-based reason" in page.inner_text("#y")

    def test_discovery_presets_use_the_chosen_pool_and_rerun_when_it_changes(self, page):
        page.click('input[name="cs-status"][value="watched"]')
        page.click("#cs-preset-horror-survives")
        page.wait_for_function("document.querySelector('#cs-results').innerText.includes('pool: watched')")
        # the visible form equals the search that ran
        assert page.input_value("#cs-genre-input") == "Horror"
        assert page.is_checked("#cs-ending-survives-box")
        # changing the pool re-runs the same search without another click on Search
        page.click('input[name="cs-status"][value="unwatched"]')
        page.wait_for_function("document.querySelector('#cs-results').innerText.includes('pool: unwatched')")
        # endings not yet assessed are listed apart from confirmed matches
        text = page.inner_text("#cs-results")
        assert "Endings not yet assessed" in text and "possibilities, not matches" in text
        assert page.page_errors == []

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
# Media-view fixtures (canonical IMDb title types): three watched TV titles of different
# kinds, a watched TV movie (a FILM, labelled as a TV movie) and an unwatched TV movie.
TV_SERIES, TV_MINISERIES, TV_EPISODE = "tt9000931", "tt9000932", "tt9000933"
TV_MOVIE_WATCHED, TV_MOVIE_UNWATCHED = "tt9000934", "tt9000935"
MEDIA_FIXTURES = [
    (TV_SERIES, "tvSeries", "Fixture Series One", 2001),
    (TV_MINISERIES, "tvMiniSeries", "Fixture Miniseries Two", 2003),
    (TV_EPISODE, "tvEpisode", "Fixture Episode Three", 1999),
    (TV_MOVIE_WATCHED, "tvMovie", "Fixture TV Movie Watched", 2005),
    (TV_MOVIE_UNWATCHED, "tvMovie", "Fixture TV Movie Unwatched", 2006),
]
MEDIA_TCONSTS = [m[0] for m in MEDIA_FIXTURES]
MEDIA_WATCHED = [TV_SERIES, TV_MINISERIES, TV_EPISODE, TV_MOVIE_WATCHED]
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

    cur.executemany(
        "INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, start_year, "
        "snapshot_id) VALUES (%s, %s, %s, %s, false, %s, 'fixture-snapshot') ON CONFLICT DO NOTHING",
        [(t, ttype, title, title, year) for t, ttype, title, year in MEDIA_FIXTURES],
    )
    vectors = [(BUILD_ID, t, "imdb_genre_vector", [1.0, 0.0]) for t in ALL_TCONSTS + MEDIA_TCONSTS]
    cur.executemany(
        "INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT DO NOTHING", vectors,
    )
    masks = [
        (BUILD_ID, t, component, component in ("imdb_genre_vector", "quality_vector"))
        for t in ALL_TCONSTS + MEDIA_TCONSTS for component in SIMILARITY_COMPONENTS
    ]
    cur.executemany(
        "INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT DO NOTHING", masks,
    )
    for t in WATCHED + MEDIA_WATCHED:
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
        cur.execute("DELETE FROM core.titles WHERE tconst = ANY(%s)", (MEDIA_TCONSTS,))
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
    # The product shows a few (5) recommendations per anchor; these pool/membership checks need EVERY fixture
    # candidate visible. The fixture titles have identical vectors (all tie at the same score), so which ones fall
    # inside a small top-N varies between runs -- show them all.
    pg.evaluate("REC_TOP_N = 50")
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
        # the RECOMMENDATIONS (not the pool explanation, which names the excluded title on purpose)
        before_text = " ".join(page.locator("#anchors .rec-card").all_text_contents())
        assert "Fixture Feature Ten" not in before_text  # Canceled, excluded by default
        assert "Fixture Feature Ten" in page.text_content("#anchors .pool-breakdown")

        page.check("#include-unreleased-box")
        page.wait_for_timeout(600)
        after_text = " ".join(page.locator("#anchors .rec-card").all_text_contents())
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
        page.wait_for_function("document.querySelector('#anchors') && document.querySelector('#anchors').innerText.includes('XSS Fixture')",
                               timeout=15000)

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


def _clear_selection_and_pick(page, *titles):
    for cb in page.query_selector_all("#shortlist input[type=checkbox]"):
        if cb.is_checked():
            cb.click()
    for title in titles:
        page.locator("#shortlist .card", has_text=title).locator("input[type=checkbox]").check()


def _run_recs(page, expected_blocks=None):
    page.click("#show-recs")
    page.wait_for_selector("#anchors .anchor-block")
    page.wait_for_timeout(900)


@requires_browser
class TestMediaView:
    def test_default_view_is_films_only_with_tv_movies_labelled(self, page):
        assert page.is_checked('input[name="media-view"][value="films"]')
        shortlist = page.inner_text("#shortlist")
        assert "Fixture TV Movie Watched" in shortlist                      # a TV movie is a FILM...
        assert page.locator("#shortlist .card", has_text="Fixture TV Movie Watched").inner_text().count("TV movie") == 1   # ...and says so
        for tv_title in ("Fixture Series One", "Fixture Miniseries Two", "Fixture Episode Three"):
            assert tv_title not in shortlist
        # recommendations in the default view never contain a TV series, miniseries or episode
        page.click('input[name="pool-status"][value="all"]')
        _clear_selection_and_pick(page, "Fixture Feature One")
        _run_recs(page)
        text = page.inner_text("#anchors")
        assert "Fixture Series One" not in text and "Fixture Miniseries Two" not in text and "Fixture Episode Three" not in text
        assert "Fixture TV Movie Unwatched" in text and "TV movie" in text   # unwatched TV movie ranks among films, labelled
        assert "Films view" in text
        assert page.page_errors == []

    def test_tv_view_lists_series_miniseries_and_episodes_separately(self, page):
        page.click('input[name="media-view"][value="tv"]')
        page.wait_for_selector("#shortlist h3.type-group")
        headings = page.locator("#shortlist h3.type-group").all_inner_texts()
        assert headings == ["TV series", "TV miniseries", "TV episodes"]
        shortlist = page.inner_text("#shortlist")
        assert "Fixture Series One" in shortlist and "Fixture Miniseries Two" in shortlist and "Fixture Episode Three" in shortlist
        assert "Fixture Feature One" not in shortlist and "Fixture TV Movie" not in shortlist
        assert page.locator("#shortlist .card", has_text="Fixture Series One").inner_text().count("TV series") == 1
        assert page.locator("#shortlist .card", has_text="Fixture Episode Three").inner_text().count("TV episode") == 1
        assert "0 / 6 selected" in page.inner_text("#shortlist-msg")      # nothing preselected in the TV view
        counts = page.inner_text("#media-counts")
        assert "TV: 3 titles (3 watched, 0 unwatched)" in counts
        assert "In the TV view: 1 TV series, 1 TV miniseries, 1 TV episode." in counts
        assert page.page_errors == []

    def test_watch_status_filters_work_inside_each_view(self, page):
        # TV view: watched pool ranks TV titles only; unwatched is honestly empty
        page.click('input[name="media-view"][value="tv"]')
        page.wait_for_selector("#shortlist h3.type-group")
        _clear_selection_and_pick(page, "Fixture Series One")
        page.click('input[name="pool-status"][value="watched"]')
        _run_recs(page)
        watched = page.inner_text("#anchors")
        assert "Fixture Miniseries Two" in watched and "Fixture Episode Three" in watched
        assert "Fixture Feature" not in watched and "TV movie" not in watched.replace("TV movies", "")
        assert "Watched TV" in page.inner_text("#pool-banner")
        page.click('input[name="pool-status"][value="unwatched"]')
        page.wait_for_selector("#anchors .death-box")
        assert "No unwatched TV titles are in the catalog" in page.inner_text("#anchors")
        page.click('input[name="pool-status"][value="all"]')
        page.wait_for_timeout(900)
        assert "Fixture Miniseries Two" in page.inner_text("#anchors")      # all = every watch status WITHIN TV

        # back to Films: unwatched pool holds films only (including the unwatched TV movie)
        page.click('input[name="media-view"][value="films"]')
        page.wait_for_selector("#shortlist .card")
        assert page.inner_text("#anchors") == ""                            # the old view's results are gone
        _clear_selection_and_pick(page, "Fixture Feature One")
        page.click('input[name="pool-status"][value="unwatched"]')
        _run_recs(page)
        text = page.inner_text("#anchors")
        assert "Fixture Feature Eight" in text and "Fixture TV Movie Unwatched" in text
        assert "Fixture Series One" not in text
        assert page.page_errors == []

    def test_find_labels_every_result_and_the_catalog_wide_scope(self, page):
        page.fill("#find-film-input", "Fixture")
        page.click("#find-film-btn")
        page.wait_for_selector("#find-film-results .result-row")
        within = page.inner_text("#find-film-results")
        assert "Fixture Series One" not in within and "Fixture Feature One" in within
        assert "Searching the Films view" in within
        assert "TV movie" in page.locator("#find-film-results .result-row", has_text="Fixture TV Movie Watched").inner_text()
        page.select_option("#find-scope", "any")
        page.click("#find-film-btn")
        page.wait_for_function("document.querySelector('#find-film-results').innerText.includes('Whole catalog')")
        wide = page.inner_text("#find-film-results")
        assert "Whole catalog -- films and TV together" in wide
        for title, label in (("Fixture Series One", "TV series"), ("Fixture Miniseries Two", "TV miniseries"),
                             ("Fixture Episode Three", "TV episode"), ("Fixture Feature One", "Film")):
            assert label in page.locator("#find-film-results .result-row", has_text=title).inner_text()
        assert page.page_errors == []

    def test_discovery_search_and_counts_follow_the_view(self, page):
        page.click("#cs-preset-horror-survives")
        page.wait_for_function("document.querySelector('#cs-results').innerText.includes('view: Films')")
        page.click('input[name="media-view"][value="tv"]')                  # discovery re-runs in the TV view
        page.wait_for_function("document.querySelector('#cs-results').innerText.includes('view: TV')")
        assert "view: Films" not in page.inner_text("#cs-results")
        assert page.page_errors == []


@requires_browser
class TestExpandAllDetails:
    def test_expand_and_collapse_all_open_only_ordinary_details_and_keep_spoilers_hidden(self, browser_pilot):
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        cur = conn.cursor()
        snapshot_id = "pytest-expand-all"
        cur.execute(
            "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
            "downloaded_at) VALUES (%s, 'x.xml', 'deadbeef', 'https://example.com', now())", (snapshot_id,),
        )
        cur.execute(
            "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, namespace, "
            "raw_wikitext, content_sha256) VALUES (%s, 't1', 'Fixture Title', 'title', 0, 'x', 'x') RETURNING id", (snapshot_id,),
        )
        page_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.outcome_claims (source_page_id, nconst, tconst, character_name, outcome_claimed, "
            "original_text_excerpt) VALUES (%s, 'nm9000001', 'tt9000001', 'Spoiler Victim', 'dies', 'x') RETURNING claim_id",
            (page_id,),
        )
        claim_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO cinemorgue.death_events (claim_id, nconst, tconst, character_name, death_description, certainty, "
            "finality, canonical_outcome, death_depiction) VALUES (%s, 'nm9000001', 'tt9000001', 'Spoiler Victim', 'dies', "
            "'confirmed', 'permanent', 'dies', 'permanent_death')", (claim_id,),
        )
        cur.execute("INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state) VALUES ('tt9000001', "
                    "'processing_incomplete') ON CONFLICT (tconst) DO UPDATE SET coverage_state='processing_incomplete'")
        conn.commit()
        pg = browser.new_page(viewport={"width": 1280, "height": 1600})
        errors, api_requests = [], []
        pg.on("pageerror", lambda exc: errors.append(str(exc)))
        try:
            pg.goto(base_url + "/", wait_until="networkidle")
            pg.evaluate("REC_TOP_N = 3")
            assert pg.locator("#details-toolbar").is_hidden()               # nothing to expand yet
            _clear_selection_and_pick(pg, "Fixture Feature One", "Fixture Feature Two")
            pg.click('input[name="pool-status"][value="all"]')
            _run_recs(pg)
            assert pg.locator("#details-toolbar").is_visible()
            # the toolbar sits above the results
            tool_y = pg.locator("#details-toolbar").bounding_box()["y"]
            assert tool_y < pg.locator("#anchors").bounding_box()["y"]

            details = pg.locator("#anchors details.rec-detail")
            total = details.count()
            assert total >= 2 * (1 + 3)                                     # per anchor: coverage + 3 sections per recommendation
            assert pg.locator("#anchors details.rec-detail[open]").count() == 0

            before = pg.locator("#anchors .rec-card").count()
            pg.on("request", lambda req: api_requests.append(req.url) if "/api/" in req.url else None)
            pg.click("#expand-all-details")
            assert pg.locator("#anchors details.rec-detail[open]").count() == total
            assert "Expanded %d detail sections" % total in pg.inner_text("#details-toolbar-msg")
            opened = pg.inner_text("#anchors")
            for wanted in ("All ranking reasons", "Component contributions", "Sources", "Anchor coverage"):
                assert wanted in opened
            assert "IMDb (canonical)" in opened and "similarity" in opened
            # expanding did not rerun recommendations or load any film page
            assert api_requests == []
            assert pg.locator("#anchors .rec-card").count() == before
            assert pg.locator("#standalone-films .anchor-block").count() == 0
            # spoilers stay behind their reveal buttons
            assert "Spoiler Victim" not in opened and "documented death" not in opened and "Current settled deaths" not in opened
            assert pg.locator("#anchors .reveal-btn", has_text="Reveal death details").count() >= 1
            for hidden in pg.locator("#anchors [id^='cm-']").all():
                assert not hidden.is_visible()
            assert pg.locator("#anchors .char-editor:visible, #anchors .identity-review:visible").count() == 0

            pg.click("#collapse-all-details")
            assert pg.locator("#anchors details.rec-detail[open]").count() == 0
            assert errors == []
        finally:
            pg.close()
            conn.rollback()
            cur.execute("DELETE FROM cinemorgue.death_events WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM cinemorgue.outcome_claims WHERE tconst='tt9000001'")
            cur.execute("DELETE FROM cinemorgue.source_pages WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("DELETE FROM cinemorgue.source_snapshots WHERE snapshot_id=%s", (snapshot_id,))
            cur.execute("UPDATE cinemorgue.title_snapshot_attempts SET coverage_state='not_attempted' WHERE tconst='tt9000001'")
            conn.commit()
            conn.close()


@requires_browser
class TestClarity:
    def test_the_pool_breakdown_names_every_excluded_title_and_its_stored_reason(self, page):
        _clear_selection_and_pick(page, "Fixture Feature One")
        page.click('input[name="pool-status"][value="unwatched"]')
        _run_recs(page)
        note = page.inner_text("#anchors .pool-breakdown")
        # catalog count -> exclusions (named, with TMDB's stored status) -> eligible
        assert "are in the catalog" in note and "2 are left out" in note
        assert "Planned" in note and "Canceled" in note and "TMDB reports" in note and "TMDB status:" in note
        assert "That leaves" in note and "eligible candidates" in note
        # the sourced title containing HTML renders as text, not markup
        assert "XSS Fixture" in note
        # the number really is catalog count minus exclusions
        import re
        catalog, left = (int(x.replace(",", "")) for x in re.search(r"([\d,]+) unwatched films are in the catalog; (\d+) are", note).groups())
        assert int(re.search(r"leaves ([\d,]+) eligible", note).group(1).replace(",", "")) == catalog - left
        assert f"{catalog - left} eligible candidate" in page.inner_text("#anchors .pool-note:not(.pool-breakdown)")
        # including Planned/Canceled changes the explanation along with the pool
        page.check("#include-unreleased-box")
        page.wait_for_function("document.querySelector('#anchors .pool-breakdown') && document.querySelector('#anchors .pool-breakdown').innerText.includes('Planned/Canceled projects included')")
        assert "left out" not in page.inner_text("#anchors .pool-breakdown")
        assert page.page_errors == []

    def test_find_copy_and_the_component_legend(self, page):
        find = page.inner_text("#find-film-input >> xpath=../../*[contains(@class,'pool-note')]")
        assert "selected media view" in find and "Whole catalog" in find and "title type" in find
        assert "always searches every title" not in page.inner_text("body")
        legend = page.inner_text("#shortlist .components-note")
        assert "feature components" in legend and "similarity score" in legend


@requires_browser
class TestDiscoveryPaging:
    @pytest.fixture
    def sixty_titles(self):
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        cur = conn.cursor()
        tconsts = [f"tt91{i:05d}" for i in range(1, 61)]
        cur.executemany(
            "INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, start_year, snapshot_id) "
            "VALUES (%s, 'movie', %s, %s, false, 2000, 'fixture-snapshot')",
            [(t, f"Pagetest Film {i:02d}", f"Pagetest Film {i:02d}") for i, t in enumerate(tconsts, 1)],
        )
        cur.executemany("INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES (%s, 'Zzpage', 0)", [(t,) for t in tconsts])
        conn.commit()
        yield tconsts
        cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (tconsts,))
        cur.execute("DELETE FROM core.titles WHERE tconst = ANY(%s)", (tconsts,))
        conn.commit()
        conn.close()

    def test_load_more_reaches_every_result_with_distinct_titles_and_the_same_filters(self, page, sixty_titles):
        urls = []
        page.on("request", lambda r: urls.append(r.url) if "characteristic-search" in r.url else None)
        page.fill("#cs-genre-input", "Zzpage")
        page.click("#cs-search-btn")
        page.wait_for_selector("#cs-results .cs-range")
        assert "Showing 1–50 of 60" in page.inner_text("#cs-results .cs-range")
        assert page.locator('#cs-results .cs-list[data-section="matches"] .rec-card').count() == 50
        # editing the form after the search must not change what "Load more" pages
        page.fill("#cs-genre-input", "Comedy")
        page.click("#cs-results button.cs-load-more")
        page.wait_for_function("document.querySelectorAll('#cs-results .cs-list .rec-card').length === 60")
        assert "Showing 1–60 of 60" in page.inner_text("#cs-results .cs-range")
        titles = page.locator('#cs-results .cs-list[data-section="matches"] .rec-head strong').all_inner_texts()
        assert len(titles) == 60 and len(set(titles)) == 60                  # distinct, nothing repeated
        assert page.locator("#cs-results button.cs-load-more").count() == 0  # nothing left to load
        more = [u for u in urls if "offset=50" in u][0]
        assert "imdb_genres=Zzpage" in more and "media=films" in more and "status=all" in more
        assert "reveal_spoilers" not in " ".join(urls)                       # the spoiler gate is never opened
        # a new search starts over
        page.fill("#cs-genre-input", "Zzpage")
        page.click("#cs-search-btn")
        page.wait_for_function("document.querySelector('#cs-results .cs-range') && document.querySelector('#cs-results .cs-range').innerText.includes('1–50 of 60')")
        assert page.page_errors == []

    def test_confirmed_non_matches_and_unassessed_have_their_own_totals_and_controls(self, page, sixty_titles):
        page.fill("#cs-genre-input", "Zzpage")
        page.check("#cs-ending-survives-box")
        page.click("#cs-search-btn")
        page.wait_for_selector("#cs-results .cs-range")
        text = page.inner_text("#cs-results")
        assert "0 matched" in text and "Documented non-matches (0 total)" in text
        assert "Endings not yet assessed -- possibilities, not matches (60 total)" in text
        assert page.locator('#cs-results .cs-range[data-section="unresolved"]').inner_text() == "Showing 1–50 of 60"
        assert page.locator('#cs-results .cs-load-more[data-section="unresolved"]').count() == 1
        assert page.locator('#cs-results .cs-load-more[data-section="matches"]').count() == 0
        page.click('#cs-results .cs-load-more[data-section="unresolved"]')
        page.wait_for_function("document.querySelector('.cs-range[data-section=unresolved]').innerText.includes('1–60 of 60')")
        titles = page.locator('#cs-results .cs-list[data-section="unresolved"] .rec-head strong').all_inner_texts()
        assert len(set(titles)) == 60
        assert "Matched because" in page.inner_text("#cs-results")
        assert page.page_errors == []

    def test_changing_the_pool_resets_paging(self, page, sixty_titles):
        page.fill("#cs-genre-input", "Zzpage")
        page.click("#cs-search-btn")
        page.wait_for_selector("#cs-results .cs-load-more")
        page.click("#cs-results .cs-load-more")
        page.wait_for_function("document.querySelectorAll('#cs-results .cs-list .rec-card').length === 60")
        page.click('input[name="cs-status"][value="unwatched"]')           # re-runs the search from the form
        page.wait_for_function("document.querySelector('#cs-results .cs-range') && document.querySelector('#cs-results .cs-range').innerText.includes('1–50 of 60')")
        assert page.locator('#cs-results .cs-list .rec-card').count() == 50


@requires_browser
class TestBlindReviewUI:
    SET = "pytest-blind-ui"
    ANCHOR_T, STRONG, GENRES_ONLY_T = "tt9000001", "tt9000008", "tt9000935"

    @pytest.fixture
    def blind_build(self):
        from pilot.similarity import SIMILARITY_COMPONENTS
        build = "pytest-blind-ui-build"
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        cur = conn.cursor()
        cur.execute("INSERT INTO features.feature_builds (build_id, status, builder_contract_id, completed_at, manifest) "
                    "VALUES (%s, 'complete', 'blind-ui-fixture', now() + interval '3 days', '{}')", (build,))
        plan = {
            "imdb_genre_vector": {self.ANCHOR_T: [1, 0], self.STRONG: [0.9, 0.4], self.GENRES_ONLY_T: [1, 0]},
            "combined_text_embedding": {self.ANCHOR_T: [1, 0, 0], self.STRONG: [0.7, 0.7, 0]},
            "enrichment_keyword_vector": {self.ANCHOR_T: [1, 0], self.STRONG: [0.9, 0.4]},
        }
        for component in SIMILARITY_COMPONENTS:
            for t in (self.ANCHOR_T, self.STRONG, self.GENRES_ONLY_T):
                vec = plan.get(component, {}).get(t)
                cur.execute("INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s)",
                            (build, t, component, vec is not None))
                if vec is not None:
                    cur.execute("INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s)",
                                (build, t, component, vec))
        conn.commit()
        yield conn, cur
        conn.rollback()
        cur.execute("DELETE FROM personal.ranking_review_labels WHERE item_id IN "
                    "(SELECT item_id FROM personal.ranking_review_items WHERE review_set=%s)", (self.SET,))
        cur.execute("DELETE FROM personal.ranking_review_items WHERE review_set=%s", (self.SET,))
        cur.execute("DELETE FROM features.title_vectors WHERE build_id=%s", (build,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s", (build,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id=%s", (build,))
        conn.commit()
        conn.close()

    def test_blind_then_label_then_reveal_then_locked_and_persistent(self, page, blind_build):
        conn, cur = blind_build
        opts = '{review_set: "%s", anchors: ["%s"]}' % (self.SET, self.ANCHOR_T)
        page.evaluate("startBlindReview(%s)" % opts)
        page.wait_for_selector("#blind-review-body .br-item")
        before = page.inner_text("#blind-review-body")
        # blind: nothing says which ranking surfaced a title, and no ranks/scores/reasons are shown
        for leaked in ("Surfaced by", "Live ranking", "Content-focused", "score", "Strongest reasons"):
            assert leaked not in before
        assert page.locator(".br-item").count() == 2
        assert page.locator(".br-reveal-btn").is_disabled()                 # cannot reveal before marking everything
        buttons = page.locator(".br-item").first.locator("button.br-label").all_inner_texts()
        assert buttons == ["Good match", "Maybe", "Poor match", "Not sure"]

        items = page.locator(".br-item")
        items.nth(0).get_by_role("button", name="Good match").click()
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('1 of 2')")
        assert page.locator(".br-reveal-btn").is_disabled()
        items.nth(1).get_by_role("button", name="Poor match").click()
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('2 of 2')")
        assert page.locator(".br-reveal-btn").is_enabled()
        conn.commit()
        cur.execute("SELECT label FROM personal.ranking_review_labels l JOIN personal.ranking_review_items i USING(item_id) "
                    "WHERE i.review_set=%s ORDER BY label_id", (self.SET,))
        assert [r[0] for r in cur.fetchall()] == ["good_match", "poor_match"]

        page.click(".br-reveal-btn")
        page.wait_for_function("document.querySelector('#blind-review-body').innerText.includes('marks locked') "
                               "&& document.querySelectorAll('#blind-review-body .br-reveal .obs-item').length === 2 "
                               "&& document.querySelector('#br-outcomes').innerText.length > 0")
        revealed = page.inner_text("#blind-review-body")
        assert "Surfaced by:" in revealed and "Live ranking:" in revealed and "Content-focused ranking:" in revealed
        assert "live ranking only" in revealed and "not eligible" in revealed       # the genres-only film fails the rule
        assert "<em>missing</em>" in page.inner_html("#blind-review-body") or "missing" in revealed
        assert "marks locked" in revealed
        assert page.locator("button.br-label:not([disabled])").count() == 0         # locked
        assert "What you marked, by the ranking that surfaced it" in revealed

        # reloading restores the revealed state from the server, with the same reasons
        page.reload(wait_until="networkidle")
        page.evaluate("startBlindReview(%s)" % opts)
        page.wait_for_selector("#blind-review-body .br-reveal .obs-item")
        assert "Surfaced by:" in page.inner_text("#blind-review-body")
        assert page.page_errors == []

    def test_the_second_review_has_its_own_link_and_is_independent_of_the_first(self, page, blind_build):
        conn, cur = blind_build
        assert page.locator("#blind-banner-link-2").get_attribute("href") == "#blind-review-2"
        page.evaluate("startBlindReview(%s)" % ('{review_set: "%s", anchors: ["%s"]}' % (self.SET, self.ANCHOR_T)))
        page.wait_for_selector("#blind-review-body .br-item")
        assert page.locator("#blind-which").inner_text() == "Showing a custom review set."
        page.locator(".br-item").first.get_by_role("button", name="Maybe").click()
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('1 of')")
        # the built-in Review 2 id is a different set: nothing carried over from the one just marked
        assert page.evaluate("BLIND_SET_2") == "blind-2026-11-b"
        assert page.evaluate("BR.opts.review_set") == self.SET

    # -- ordinary pointer clicks and keyboard, never element.click(): the dead-button report must be tested the way a person clicks --

    def _open_two_item_review(self, page):
        opts = '{review_set: "%s", anchors: ["%s"]}' % (self.SET, self.ANCHOR_T)
        page.evaluate("startBlindReview(%s)" % opts)
        page.wait_for_selector("#blind-review-body .br-item")

    def test_a_disabled_reveal_explains_itself_and_a_pointer_click_works_once_everything_is_marked(self, page, blind_build):
        self._open_two_item_review(page)
        reveal = page.locator(".br-reveal-btn")
        assert reveal.is_disabled()
        hint = page.inner_text(".br-reveal-hint")
        assert "on purpose" in hint and "mark all 2 titles" in hint and "2 left" in hint
        page.locator(".br-item").nth(0).get_by_role("button", name="Good match").click()
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('1 of 2')")
        assert "1 left" in page.inner_text(".br-reveal-hint")
        page.locator(".br-item").nth(1).get_by_role("button", name="Poor match").click()
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('2 of 2')")
        assert page.locator(".br-reveal-hint").count() == 0
        # nothing covers the button, and nothing keeps moving it (Playwright's own actionability checks are strict)
        box = reveal.bounding_box()
        at_centre = page.evaluate("([x, y]) => document.elementFromPoint(x, y).className",
                                  [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])
        assert "br-reveal-btn" in at_centre
        reveal.click(timeout=5000)                                           # ordinary pointer click
        page.wait_for_function("document.querySelector('#blind-review-body').innerText.includes('marks locked')")
        assert "(locked after reveal)" in page.inner_text("#blind-review-body")

    def test_the_whole_review_can_be_done_from_the_keyboard_and_focus_is_not_lost(self, page, blind_build):
        self._open_two_item_review(page)
        active = "() => { const a = document.activeElement; return a && a.dataset ? [a.tagName, a.dataset.item, a.dataset.label] : [a && a.tagName] }"
        maybe = page.locator(".br-item").nth(0).locator("button.br-label").nth(1)
        maybe.focus()
        page.keyboard.press("Space")
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('1 of 2')")
        tag, item, label = page.evaluate(active)
        assert (tag, label) == ("BUTTON", "maybe")                            # focus stayed on the button just used, not <body>
        assert page.locator("button.br-label[data-label='maybe'][aria-pressed='true']").count() == 1
        second = page.locator(".br-item").nth(1).locator("button.br-label").nth(0)
        second.focus()
        page.keyboard.press("Enter")
        page.wait_for_function("document.querySelector('.br-progress').innerText.startsWith('2 of 2')")
        assert page.evaluate(active)[0] == "BUTTON"
        page.locator(".br-reveal-btn").focus()
        page.keyboard.press("Enter")
        page.wait_for_function("document.querySelector('#blind-review-body').innerText.includes('marks locked')")
        page.wait_for_function("document.activeElement && document.activeElement.className.startsWith('meta br-progress')",
                               timeout=5000)                                  # focus lands on the status, not <body>
        assert page.page_errors == []

    def test_nothing_keeps_re_rendering_while_idle(self, page, blind_build):
        self._open_two_item_review(page)
        page.evaluate("window.__m = 0; new MutationObserver(m => { window.__m += m.length }).observe(document.body, "
                      "{childList: true, subtree: true, attributes: true, characterData: true})")
        page.wait_for_timeout(1500)
        assert page.evaluate("window.__m") == 0

    def test_the_review_explains_how_to_mark_and_shows_facts_that_help_with_unfamiliar_films(self, page, blind_build):
        conn, cur = blind_build
        cur.execute("INSERT INTO enrichment.tmdb_detail (tconst, tagline, original_language, origin_country) VALUES ('tt9000008', "
                    "'Zz tagline here', 'fr', '[\"FR\"]') ON CONFLICT (tconst) DO UPDATE SET tagline='Zz tagline here', "
                    "original_language='fr', origin_country='[\"FR\"]'")
        cur.execute("INSERT INTO enrichment.tmdb_keywords (tconst, keyword) VALUES ('tt9000008', 'zzkeyword')")
        conn.commit()
        try:
            self._open_two_item_review(page)
            body = page.inner_text("#blind-review-body")
            assert "How to mark these" in body and "you do not need to know the films" in body
            assert "would you want to watch this film next" in body and "Not sure" in body and "Ratings are left out on purpose" in body
            card = page.locator(".br-item", has_text="Fixture Feature Eight")
            text = card.inner_text()
            assert "Zz tagline here" in text and "zzkeyword" in text and "language: fr" in text and "country: FR" in text
            link = card.get_by_role("link", name="See its IMDb page (poster, trailer, reviews)")
            assert link.get_attribute("href") == "https://www.imdb.com/title/tt9000008/"
            assert link.get_attribute("target") == "_blank" and "noopener" in link.get_attribute("rel")
            for leaked in ("Surfaced by", "Live ranking", "Content-focused", "rating", "popularity"):
                assert leaked not in page.inner_text("#blind-review-body")
        finally:
            conn.rollback()
            cur.execute("DELETE FROM enrichment.tmdb_keywords WHERE tconst='tt9000008' AND keyword='zzkeyword'")
            cur.execute("DELETE FROM enrichment.tmdb_detail WHERE tconst='tt9000008'")
            conn.commit()


def _in_view(pg, selector):
    """True once the first match's top edge is inside the visible window (smooth scroll finished)."""
    pg.wait_for_function(
        "(sel) => { const e = document.querySelector(sel); if (!e) return false; const r = e.getBoundingClientRect(); "
        "return r.top >= -2 && r.top < window.innerHeight - 40; }", arg=selector, timeout=8000,
    )
    return True


@requires_browser
class TestPanelNavigation:
    """Regression: 'Open film' / 'Open actor page' worked (the API answered) but the panel opens near the
    bottom of a very long page, so from the identity queue it looked like nothing happened."""

    def test_open_film_and_open_actor_page_scroll_their_panel_into_view_from_the_real_buttons(self, browser_pilot):
        from tests.test_pilot_identity_queue import FILM, NAME, PERSON, cleanup_queue_case, seed_queue_case
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        ids = seed_queue_case(conn)
        cur = conn.cursor()
        pg = browser.new_page(viewport={"width": 1280, "height": 800})
        try:
            pg.goto(base_url + "/#identity-queue", wait_until="networkidle")
            pg.wait_for_selector(".iq-case")
            card = pg.locator(".iq-case", has_text=NAME)
            # the page is long: the destination really is far from the button
            far = pg.evaluate("document.getElementById('standalone-films').getBoundingClientRect().top + window.scrollY")
            assert far > 1500

            card.get_by_role("button", name="Open film").click()
            pg.wait_for_selector("#standalone-films [data-view='film:%s'] h2" % FILM)
            _in_view(pg, "#standalone-films [data-view='film:%s']" % FILM)
            assert "Fixture Feature Two" in pg.inner_text("#standalone-films [data-view='film:%s'] h2" % FILM)
            assert "scrolled to it" in pg.inner_text("#iq-msg-%s" % card.get_attribute("data-mention"))
            # spoilers stay hidden: the reveal button exists, nothing death-related is shown
            panel = pg.inner_text("#standalone-films [data-view='film:%s']" % FILM)
            assert "Reveal death details" in panel or "death info unavailable" in panel
            assert "documented death" not in panel and "Current settled deaths" not in panel

            # confirm, then use the real Open actor page button
            card.get_by_role("button", name="Confirm " + NAME).click()
            pg.wait_for_selector(".iq-case:has-text('Reconciled')")
            conn.commit()
            cur.execute("SELECT count(*) FROM personal.identity_corrections WHERE mentioned_name=%s", (NAME,))
            before = cur.fetchone()[0]
            pg.evaluate("window.scrollTo(0, 0)")
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Open actor page").click()
            pg.wait_for_selector("#standalone-films [data-view='actor:%s'] h2" % PERSON)
            _in_view(pg, "#standalone-films [data-view='actor:%s']" % PERSON)
            assert NAME in pg.inner_text("#standalone-films [data-view='actor:%s'] h2" % PERSON)
            # opening views never touches an identity decision
            conn.commit()
            cur.execute("SELECT count(*) FROM personal.identity_corrections WHERE mentioned_name=%s", (NAME,))
            assert cur.fetchone()[0] == before == 1

            # reopening an already-open view brings it back instead of stacking a duplicate
            pg.evaluate("window.scrollTo(0, 0)")
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Open film").click()
            _in_view(pg, "#standalone-films [data-view='film:%s']" % FILM)
            assert pg.locator("#standalone-films [data-view='film:%s']" % FILM).count() == 1
        finally:
            pg.close()
            conn.rollback()
            cleanup_queue_case(conn, ids)
            conn.close()

    def test_a_failed_open_shows_an_inline_error_next_to_the_button(self, browser_pilot):
        from tests.test_pilot_identity_queue import FILM, NAME, cleanup_queue_case, seed_queue_case
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        ids = seed_queue_case(conn)
        pg = browser.new_page(viewport={"width": 1280, "height": 800})
        try:
            pg.goto(base_url + "/#identity-queue", wait_until="networkidle")
            pg.wait_for_selector(".iq-case")
            pg.route("**/api/title/%s" % FILM, lambda route: route.fulfill(status=500, content_type="application/json",
                                                                            body='{"detail": "boom"}'))
            card = pg.locator(".iq-case", has_text=NAME)
            card.get_by_role("button", name="Open film").click()
            pg.wait_for_function("document.querySelector('.iq-case .meta[id^=iq-msg]').innerText.includes('Could not open')")
            assert "boom" in card.inner_text()
            assert "Could not load this film: boom" in pg.inner_text("#standalone-films")     # and in the panel, with Retry
            _in_view(pg, "#standalone-films [data-view='film:%s']" % FILM)
        finally:
            pg.close()
            cleanup_queue_case(conn, ids)
            conn.close()

    def test_decided_cases_stay_reachable_after_a_reload(self, browser_pilot):
        from tests.test_pilot_identity_queue import FILM, NAME, PERSON, cleanup_queue_case, seed_queue_case
        base_url, browser = browser_pilot
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        ids = seed_queue_case(conn)
        cur = conn.cursor()
        pg = browser.new_page(viewport={"width": 1280, "height": 800})
        try:
            pg.goto(base_url + "/#identity-queue", wait_until="networkidle")
            pg.wait_for_selector(".iq-case")
            pg.locator(".iq-case", has_text=NAME).get_by_role("button", name="Confirm " + NAME).click()
            pg.wait_for_selector(".iq-case:has-text('Reconciled')")
            pg.reload(wait_until="networkidle")                              # the reconciled case has left the queue...
            pg.wait_for_selector("#iq-decisions .iq-decision-row")
            assert pg.locator(".iq-case", has_text=NAME).count() == 0
            ledger_note = pg.inner_text("#iq-decisions")
            assert "decisions currently stand" in ledger_note and "append-only" in ledger_note and "not a mismatch" in ledger_note
            row = pg.locator("#iq-decisions .iq-decision-row", has_text=NAME)  # ...but the decision is still listed
            assert "confirmed" in row.inner_text() and PERSON in row.inner_text()
            row.get_by_role("button", name="Open film").click()
            _in_view(pg, "#standalone-films [data-view='film:%s']" % FILM)
            row.get_by_role("button", name="Open actor page").click()
            _in_view(pg, "#standalone-films [data-view='actor:%s']" % PERSON)
            conn.commit()
            cur.execute("SELECT resolution, nconst FROM personal.identity_corrections WHERE mentioned_name=%s", (NAME,))
            assert cur.fetchall() == [("confirmed", PERSON)]                  # opening changed nothing
            row.get_by_role("button", name="Undo").click()
            pg.wait_for_function("document.querySelector('#iq-decisions .iq-dec-msg').innerText.includes('reconciled')")
            conn.commit()
            cur.execute("SELECT action FROM personal.identity_corrections WHERE mentioned_name=%s ORDER BY correction_id", (NAME,))
            assert [r[0] for r in cur.fetchall()] == ["create", "undo"]
        finally:
            pg.close()
            conn.rollback()
            cleanup_queue_case(conn, ids)
            conn.close()

    def test_clicking_a_title_in_find_opens_its_film_page_in_view(self, page):
        page.fill("#find-film-input", "Fixture Feature Three")
        page.click("#find-film-btn")
        page.wait_for_selector("#find-film-results .result-row")
        page.evaluate("window.scrollTo(0, 0)")
        page.locator("#find-film-results .result-row", has_text="Fixture Feature Three").click()
        page.wait_for_selector("#standalone-films [data-view='film:tt9000003'] h2")
        _in_view(page, "#standalone-films [data-view='film:tt9000003']")
        assert "Fixture Feature Three" in page.inner_text("#standalone-films [data-view='film:tt9000003'] h2")
        assert "documented death" not in page.inner_text("#standalone-films")
        assert page.page_errors == []


@requires_browser
class TestFindAndLoadMoreByPointerAndKeyboard:
    def test_find_search_works_with_an_ordinary_click_enter_and_space(self, page):
        page.fill("#find-film-input", "Fixture Feature")
        box = page.locator("#find-film-btn").bounding_box()
        assert "find-film-btn" in page.evaluate("([x, y]) => document.elementFromPoint(x, y).id",
                                                [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])
        page.locator("#find-film-btn").click(timeout=5000)                     # ordinary pointer click
        page.wait_for_selector("#find-film-results .result-row")
        page.evaluate("document.getElementById('find-film-results').innerHTML = ''")
        page.focus("#find-film-input")
        page.keyboard.press("Tab"); page.keyboard.press("Tab")                 # text box -> scope -> Search
        assert page.evaluate("document.activeElement.id") == "find-film-btn"
        page.keyboard.press("Enter")
        page.wait_for_selector("#find-film-results .result-row")
        page.evaluate("document.getElementById('find-film-results').innerHTML = ''")
        page.keyboard.press("Space")
        page.wait_for_selector("#find-film-results .result-row")
        page.evaluate("document.getElementById('find-film-results').innerHTML = ''")
        page.focus("#find-film-input")
        page.keyboard.press("Enter")                                           # Enter inside the text box searches too
        page.wait_for_selector("#find-film-results .result-row")
        assert page.page_errors == []

    def test_the_page_does_not_shift_under_the_cursor_after_it_loads(self, browser_pilot):
        base_url, browser = browser_pilot
        pg = browser.new_page(viewport={"width": 1280, "height": 800})
        try:
            pg.add_init_script("window.__shifts = []; new PerformanceObserver(l => { for (const e of l.getEntries()) "
                               "window.__shifts.push(e.value) }).observe({type: 'layout-shift', buffered: true});")
            pg.goto(base_url + "/", wait_until="networkidle")
            pg.wait_for_timeout(1500)
            total = pg.evaluate("window.__shifts.reduce((a, b) => a + b, 0)")
            assert total < 0.01, f"layout shifted after load (CLS {total})"       # was 0.014: the media-count line filled in late
        finally:
            pg.close()


@requires_browser
class TestOffsetExplanation:
    def test_shares_over_100_percent_are_explained_when_a_component_subtracts(self, page):
        html = page.evaluate("""() => renderTopReasons({
            score: 0.185, n_components_used: 8,
            component_breakdown: [
              {label: 'IMDb genres', contribution: 0.125}, {label: 'TMDB/Wikidata genres', contribution: 0.1083},
              {label: 'plot/overview text', contribution: 0.0359}, {label: 'original language', contribution: 0},
              {label: 'ratings/popularity', contribution: -0.0051}, {label: 'runtime/title type', contribution: -0.0791}],
            ranking_drivers: [
              {label: 'Shares the genre(s) Comedy, Romance', contribution: 0.125, component: 'imdb_genre_vector'},
              {label: 'Shares the extended classification(s) Comedy', contribution: 0.1083, component: 'extended_genre_vector'},
              {label: 'Some overlap in plot/overview text', contribution: 0.0359, component: 'combined_text_embedding'}]})""")
        page.set_content("<div id='x'>" + html + "</div>")
        text = page.inner_text("#x")
        assert "68% of the score" in text and "59% of the score" in text and "19% of the score" in text   # the real Countess figures
        assert "of the net score" in text and "can exceed 100%" in text
        assert "runtime/title type subtracts 43%" in text and "ratings/popularity subtracts 3%" in text
        ok = page.evaluate("""() => renderTopReasons({score: 0.5, n_components_used: 3,
            component_breakdown: [{label: 'a', contribution: 0.3}, {label: 'b', contribution: 0.2}],
            ranking_drivers: [{label: 'x', contribution: 0.3, component: 'era_vector'}, {label: 'y', contribution: 0.2, component: 'language_vector'}]})""")
        page.set_content("<div id='y'>" + ok + "</div>")
        assert "net score" not in page.inner_text("#y")                                                      # no note when nothing subtracts


@requires_browser
class TestNeverSilent:
    """'When I click, nothing happens' must always have a visible reason: slow, failed, or superseded."""

    def test_an_uncaught_script_error_or_rejected_promise_shows_a_visible_bar_with_details(self, page):
        assert page.locator("#error-bar").is_hidden()
        page.evaluate("setTimeout(() => { throw new Error('qa script boom') }, 0)")
        page.wait_for_selector("#error-bar", state="visible")
        bar = page.inner_text("#error-bar")
        assert "a click may have done nothing" in bar and "qa script boom" in bar
        assert "Copy details" in bar and "Dismiss" in bar and "Browser:" in bar and "Page:" in bar
        page.click("#error-dismiss")
        assert page.locator("#error-bar").is_hidden()
        page.evaluate("setTimeout(() => { Promise.reject(new Error('qa rejected promise')) }, 0)")
        page.wait_for_function("document.querySelector('#error-bar').innerText.includes('qa rejected promise')")
        # a request cancelled on purpose is NOT an error
        page.click("#error-dismiss")
        page.evaluate("setTimeout(() => { Promise.reject(new DOMException('cancelled', 'AbortError')) }, 0)")
        page.wait_for_timeout(400)
        assert page.locator("#error-bar").is_hidden()

    def test_a_slow_request_shows_a_working_note_that_names_it_and_then_goes_away(self, page):
        held = []
        page.route("**/api/search/titles*", lambda route: held.append(route))     # hold the request: the server is "slow"
        page.fill("#find-film-input", "Fixture")
        page.click("#find-film-btn")
        page.wait_for_function("document.querySelector('#busy-pill').style.display === 'block'", timeout=3000)
        assert "Working" in page.inner_text("#busy-pill")
        page.wait_for_function("document.querySelector('#busy-pill').innerText.includes('Still working')", timeout=9000)
        assert "/api/search/titles" in page.inner_text("#busy-pill") and "not frozen" in page.inner_text("#busy-pill")
        held[0].continue_()                                                          # the server finally answers
        page.wait_for_selector("#find-film-results .result-row", timeout=8000)
        page.wait_for_function("document.querySelector('#busy-pill').style.display === 'none'", timeout=3000)

    def test_superseded_recommendation_runs_are_cancelled_so_the_latest_click_wins(self, page):
        failed, held = [], []
        page.on("requestfailed", lambda r: failed.append(r.url) if "/api/recommendations/" in r.url else None)
        page.route("**/api/recommendations/*", lambda route: held.append(route))    # every recommendation request hangs
        for cb in page.query_selector_all("#shortlist input[type=checkbox]"):
            if cb.is_checked():
                cb.click()
        page.locator("#shortlist .card").nth(0).locator("input[type=checkbox]").check()
        page.click("#show-recs")
        page.wait_for_timeout(400)
        page.click('input[name="pool-status"][value="watched"]')
        page.wait_for_timeout(400)
        page.click('input[name="pool-status"][value="all"]')
        page.wait_for_timeout(600)
        assert len(failed) >= 2                                                      # the two superseded runs were cancelled on the wire
        for route in held[-1:]:                                                     # only the latest run's request is still wanted
            try:
                route.continue_()
            except Exception:
                pass
        page.wait_for_function("document.querySelector('#anchors').innerText.includes('Pool: all')", timeout=15000)
        text = page.inner_text("#anchors")
        assert "Pool: watched" not in text and "Pool: unwatched" not in text
        assert page.locator("#anchors .anchor-block").count() == 1                  # no stale duplicates
        assert page.locator("#error-bar").is_hidden()


@requires_browser
class TestDecadeRoundUI:
    """The live-vs-without-decade round: invisible until built, never created from the page, blind until reveal."""

    BUILD = "pytest-decade-ui"
    ANCHOR_T = "tt9000800"
    CANDS = [f"tt90008{n:02d}" for n in range(1, 10)]          # own titles: the shared browser fixture marks most tt9000xxx as watched

    @pytest.fixture
    def decade_build(self):
        import math

        from pilot import decade_round as dr
        from pilot.similarity import SIMILARITY_COMPONENTS
        conn = psycopg2.connect(os.environ[TEST_DATABASE_ENV_VAR])
        cur = conn.cursor()
        cur.executemany("INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, start_year, snapshot_id) "
                        "VALUES (%s, 'movie', %s, %s, false, %s, 'fixture-snapshot') ON CONFLICT DO NOTHING",
                        [(t, f"Decade Fixture {t[-3:]}", f"Decade Fixture {t[-3:]}", 1950 + i) for i, t in enumerate([self.ANCHOR_T, *self.CANDS])])
        cur.execute("INSERT INTO features.feature_builds (build_id, status, builder_contract_id, completed_at, manifest) "
                    "VALUES (%s, 'complete', 'decade-ui-fixture', now() + interval '6 days', '{}')", (self.BUILD,))
        unit = lambda d: [math.cos(math.radians(d)), math.sin(math.radians(d))]
        genre = {self.ANCHOR_T: unit(0), **{t: unit(i * 8) for i, t in enumerate(self.CANDS)}}
        era = {self.ANCHOR_T: unit(0), **{t: unit((len(self.CANDS) - 1 - i) * 7) for i, t in enumerate(self.CANDS)}}
        for comp in SIMILARITY_COMPONENTS:
            for t in [self.ANCHOR_T, *self.CANDS]:
                vec = {"imdb_genre_vector": genre, "era_vector": era}.get(comp, {}).get(t)
                cur.execute("INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s)", (self.BUILD, t, comp, vec is not None))
                if vec is not None:
                    cur.execute("INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s)", (self.BUILD, t, comp, vec))
        conn.commit()
        yield conn, cur, dr
        conn.rollback()
        cur.execute("DELETE FROM personal.ranking_review_labels WHERE item_id IN (SELECT item_id FROM personal.ranking_review_items WHERE review_set=%s)", (dr.ROUND_SET,))
        cur.execute("DELETE FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        cur.execute("DELETE FROM personal.ranking_review_rounds WHERE review_set=%s", (dr.ROUND_SET,))
        cur.execute("DELETE FROM features.title_vectors WHERE build_id=%s", (self.BUILD,))
        cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s", (self.BUILD,))
        cur.execute("DELETE FROM features.feature_builds WHERE build_id=%s", (self.BUILD,))
        cur.execute("DELETE FROM core.titles WHERE tconst = ANY(%s)", ([self.ANCHOR_T, *self.CANDS],))
        conn.commit()
        conn.close()

    def test_the_round_is_hidden_until_built_is_never_created_by_the_page_and_stays_blind_until_reveal(self, page, decade_build):
        conn, cur, dr = decade_build
        # not built: no button, no banner; opening the link does not create anything
        assert page.locator("#blind-start-btn-3").is_hidden() and page.locator("#blind-banner-3").is_hidden()
        page.evaluate("startBlindReview({review_set: 'decade-2026-11'})")
        page.wait_for_function("document.querySelector('#blind-review-body').innerText.includes('has not been built')")
        cur.execute("SELECT count(*) FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        conn.commit()
        assert cur.fetchone()[0] == 0

        assert dr.build_round(cur, dr.ROUND_SET, [self.ANCHOR_T], check_watched=False)
        conn.commit()
        page.reload(wait_until="networkidle")
        page.wait_for_function("document.querySelector('#blind-start-btn-3').style.display !== 'none'")
        assert page.locator("#blind-banner-3").is_visible()
        page.click("#blind-start-btn-3")
        page.wait_for_selector("#blind-review-body .br-item")
        assert "Showing Round 3" in page.inner_text("#blind-which")
        before = page.inner_text("#blind-review-body")
        for leaked in ("Surfaced by", "ranking only", "both rankings", "Live ranking:", "Without decade:", "rank #", "score", "live-minus-decade"):
            assert leaked not in before, leaked
        n = page.locator(".br-item").count()
        assert 5 <= n <= 10                                            # shared picks are shown once, never twice
        titles = page.locator(".br-item .rec-head strong").all_inner_texts()
        assert len(titles) == len(set(titles))
        assert page.locator(".br-reveal-btn").is_disabled()

        for i in range(n):
            page.locator(".br-item").nth(i).get_by_role("button", name="Maybe").click()
            page.wait_for_function("(k) => document.querySelector('.br-progress').innerText.startsWith(k + ' of')", arg=i + 1)
        assert page.locator(".br-reveal-btn").is_enabled()
        page.click(".br-reveal-btn")
        page.wait_for_function("document.querySelector('#blind-review-body').innerText.includes('marks locked') "
                               "&& document.querySelectorAll('#blind-review-body .br-reveal .obs-item').length === %d" % n)
        page.wait_for_function("document.querySelector('#br-outcomes') && document.querySelector('#br-outcomes').innerText.includes('Picked by')")
        revealed = page.inner_text("#blind-review-body")
        assert "Surfaced by:" in revealed and "Live ranking:" in revealed and "Without decade:" in revealed
        assert "Decade similarity to the anchor" in revealed
        assert "no round verdict yet" in revealed                     # one anchor of three: the rule is not applied early
        assert "never a scoring change" in revealed
        assert page.locator("button.br-label:not([disabled])").count() == 0
        assert page.page_errors == []


@requires_browser
class TestRelatedFilms:
    """The Related films section on a film's page: separate from broad similarity, sources shown, viewing access shown on its own,
    a Watch button only for a verified copy or fragment, the empty message, and no section where there is no relationship data."""

    def _open(self, page, tconst):
        page.evaluate(f"renderStandaloneFilm('{tconst}')")
        page.wait_for_selector(f'[data-view="film:{tconst}"] h2')

    def test_empty_state_says_no_documented_links(self, page):
        t = WATCHED[0]
        self._open(page, t)
        page.wait_for_selector(f'[data-view="film:{t}"] .related-films .rel-empty')
        assert page.inner_text(f'[data-view="film:{t}"] .rel-empty') == "No documented links in this catalog."

    def test_cards_show_relationship_source_and_access_separately_with_watch_only_when_verified(self, page):
        t = WATCHED[1]
        payload = {"available": True, "tconst": t, "scope": "unwatched films in this catalog", "empty_message": None,
                   "anchor_has_relationship_data": True, "note": "Documented links only.",
                   "related": [
                       {"tconst": "tt9900001", "title": "Verified Fixture", "year": 1925,
                        "relationships": [{"type": "shared_fictional_world", "type_label": "Shared fictional world", "detail": "both set in Oz",
                                           "qualified": False, "raw_claim": None, "sources": [{"name": "Wikidata", "url": "https://www.wikidata.org/wiki/Q1"}]}],
                        "context": [{"type_label": "Same production company", "detail": "same production company, X"}],
                        "access": {"state": "verified_copy", "completeness": "unknown", "label": "Viewing link verified · completeness unknown", "url": "https://archive.org/details/x", "where": "Internet Archive", "note": "55 min of 59 documented"},
                        "survival": [{"source": "Silent Era", "claim": "print exists", "url": None}]},
                       {"tconst": "tt9900002", "title": "No Link Fixture", "year": 1917,
                        "relationships": [{"type": "same_series", "type_label": "Same series / follow-up", "detail": "a follow-up",
                                           "qualified": False, "raw_claim": None, "sources": [{"name": "Wikipedia; AFI Catalog", "url": "https://en.wikipedia.org/wiki/T"}]}],
                        "context": [], "access": {"state": "no_link_found", "label": "No viewing link found", "url": None, "note": "DVD noted"},
                        "survival": []},
                       {"tconst": "tt9900003", "title": "Qualified Fixture", "year": 1974,
                        "relationships": [{"type": "uses_same_characters", "type_label": "Uses the same characters (qualified)",
                                           "detail": "uses characters created by Bram Stoker", "qualified": True, "raw_claim": "both based on Dracula",
                                           "sources": [{"name": "The Hammer Graveyard", "url": "https://h.example"}]}],
                        "context": [], "access": {"state": "not_checked", "label": "Viewing access not checked", "url": None, "note": None},
                        "survival": []},
                       {"tconst": "tt9900004", "title": "Fragment Fixture", "year": 1917,
                        "relationships": [{"type": "same_series", "type_label": "Same series / follow-up", "detail": "a follow-up",
                                           "qualified": False, "raw_claim": None, "sources": [{"name": "Catalog", "url": None}]}],
                        "context": [], "access": {"state": "fragment", "completeness": "fragment", "label": "Fragment", "url": "https://nfpf.example/f", "where": "18-min reel", "note": None},
                        "survival": []}]}
        page.route(f"**/api/related/{t}", lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(payload)))
        self._open(page, t)
        sec = f'[data-view="film:{t}"] .related-films'
        page.wait_for_selector(f"{sec} .rel-card")
        cards = page.locator(f"{sec} .rel-card")
        assert cards.count() == 4
        first, second, third, fourth = cards.nth(0), cards.nth(1), cards.nth(2), cards.nth(3)
        assert "Shared fictional world" in first.inner_text() and first.locator("a[href='https://www.wikidata.org/wiki/Q1']").count() == 1
        assert first.locator("a.rel-watch").count() == 1 and first.locator("a.rel-watch").get_attribute("href") == "https://archive.org/details/x"
        assert "Viewing link verified · completeness unknown" in first.inner_text() and "context only" in first.inner_text()
        assert first.locator("a.rel-watch button").inner_text() == "Watch"
        assert fourth.locator("a.rel-watch button").inner_text() == "Watch fragment" and "Fragment" in fourth.inner_text()
        assert second.locator("a.rel-watch").count() == 0 and "No viewing link found" in second.inner_text()
        assert third.locator("a.rel-watch").count() == 0 and "raw claim: both based on Dracula" in third.inner_text()
        assert "Viewing access not checked" in third.inner_text()
        assert page.page_errors == []

    def test_no_section_where_there_is_no_relationship_data(self, page):
        t = WATCHED[2]
        page.route(f"**/api/related/{t}", lambda route: route.fulfill(status=200, content_type="application/json", body='{"available": false}'))
        self._open(page, t)
        page.wait_for_function(f"!document.querySelector('[data-view=\"film:{t}\"] .related-films')")
        assert page.locator(f'[data-view="film:{t}"] .related-films').count() == 0

    def test_a_film_link_opens_from_the_hash(self, page, browser_pilot):
        base_url, _ = browser_pilot
        t = WATCHED[0]
        page.goto(f"{base_url}/#film={t}", wait_until="networkidle")
        page.wait_for_selector(f'[data-view="film:{t}"] h2')

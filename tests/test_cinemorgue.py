"""Tests for pipeline/cinemorgue.py's wikitext parsing robustness.

Regression coverage for three real bugs found by testing against live
Cinemorgue data for 24 real watched titles (10 English, 14 international):

1. _find_cinemorgue_film_page's search fallback accepted the first search
   result that merely had *a* Deaths section, with no check that it was
   actually the right film. Confirmed live: "Life Is Beautiful" (1997)
   matched to "Paradise Road"'s page, "The Matrix" (1999) matched to "The
   Matrix Revolutions" (2003), "Cinema Paradiso" (1988) matched to
   "Phantom of Death" (1988), "Bicycle Thieves" (1948) matched to "The
   Man from Colorado" (1948) — actively attaching the wrong film's deaths
   to the wrong title. Fixed by cross-checking each candidate page's own
   embedded IMDb link against the target tconst/nconst.

2. Section-header matching used a literal '==Male Deaths==' substring/
   regex check. Real pages format the same conceptual header
   inconsistently — confirmed live: The Matrix, Leon, The Shawshank
   Redemption use '==Male Deaths:==' (trailing colon), Fight Club uses
   '==Female Death:==' (singular), others use '== Male Deaths ==' (extra
   spacing) — all of which the literal check missed entirely, undercounting
   real, verified pages (21/24 found after the fix vs 10/24 before).
   Fixed by matching headers on word presence (does "male" and "death"
   both appear, case-insensitive) rather than exact text pattern.

3. Cinemorgue's own convention for an empty section is a literal
   placeholder bullet line ('* None'), not an omitted section — e.g. Life
   Is Beautiful (1997)'s Female Deaths section is literally "* None"
   verbatim. This parsed as a real entry with actor_name == "None".
"""

from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

import pipeline.cinemorgue as cm


class TestFindSectionBody:
    """Header matching must tolerate real-world formatting variation."""

    def test_exact_header(self):
        wt = "intro\n==Male Deaths==\n*Actor One\n==Female Deaths==\n*Actor Two\n"
        assert cm._find_section_body(wt, ("male", "death")).strip() == "*Actor One"

    def test_trailing_colon(self):
        wt = "intro\n==Male Deaths:==\n*Actor One\n==Female Deaths:==\n*Actor Two\n"
        assert cm._find_section_body(wt, ("male", "death")).strip() == "*Actor One"

    def test_singular_death(self):
        wt = "intro\n==Female Death:==\n*Actor Two\n"
        assert cm._find_section_body(wt, ("female", "death")).strip() == "*Actor Two"

    def test_extra_spacing(self):
        wt = "intro\n== Male Deaths ==\n*Actor One\n"
        assert cm._find_section_body(wt, ("male", "death")).strip() == "*Actor One"

    def test_case_insensitive(self):
        wt = "intro\n==MALE DEATHS==\n*Actor One\n"
        assert cm._find_section_body(wt, ("male", "death")).strip() == "*Actor One"

    def test_missing_section_returns_none(self):
        wt = "intro\n==Synopsis==\nSome text\n"
        assert cm._find_section_body(wt, ("male", "death")) is None

    def test_stops_at_next_header(self):
        wt = "==Male Deaths==\n*Actor One\n*Actor Three\n==Female Deaths==\n*Actor Two\n"
        body = cm._find_section_body(wt, ("male", "death"))
        assert "Actor One" in body
        assert "Actor Three" in body
        assert "Actor Two" not in body


class TestPlaceholderFiltering:
    """Cinemorgue's literal '* None' placeholder must not become a fake entry."""

    def test_film_page_none_placeholder_skipped(self):
        wt = "==Male Deaths==\n*[[Real Actor]] ['' Real Character '']\n==Female Deaths==\n* None\n"
        deaths = cm.parse_film_page(wt)
        assert len(deaths) == 1
        assert deaths[0]["actor_name"] == "Real Actor"
        assert all(d["actor_name"].lower() != "none" for d in deaths)

    def test_artist_page_none_placeholder_skipped(self):
        wt = "==Film Deaths==\n*'''''Real Film'''''  '''(1999)''' [''Character'']: Shot.\n* None\n"
        deaths = cm.parse_artist_page(wt)
        assert len(deaths) == 1
        assert deaths[0]["film_title"] == "Real Film"

    def test_placeholder_with_trailing_period_skipped(self):
        """Confirmed live on The Artist (tt1655442): Cinemorgue's empty-
        section placeholder sometimes ends with a period ('None.'), which
        a bare set-membership check misses."""
        wt = "==Male Deaths==\n*[[Real Actor]] ['' Real Character '']\n==Female Deaths==\n* None.\n"
        deaths = cm.parse_film_page(wt)
        assert len(deaths) == 1
        assert deaths[0]["actor_name"] == "Real Actor"


class TestFilmPageMatchVerification:
    """A search-fallback match must be rejected unless its own embedded
    IMDb link actually confirms the target tconst."""

    WRONG_MOVIE_WIKITEXT = (
        "[http://www.imdb.com/title/tt9999999/ Wrong Movie]\n"
        "==Male Deaths==\n*[[Someone]]\n"
    )
    RIGHT_MOVIE_WIKITEXT = (
        "[http://www.imdb.com/title/tt0110413/ Right Movie]\n"
        "==Male Deaths==\n*[[Someone]]\n"
    )
    NO_LINK_WIKITEXT = "==Male Deaths==\n*[[Someone]]\n"

    def test_mismatched_imdb_link_rejected(self):
        assert cm._film_page_matches(self.WRONG_MOVIE_WIKITEXT, "tt0110413") is False

    def test_matching_imdb_link_accepted(self):
        assert cm._film_page_matches(self.RIGHT_MOVIE_WIKITEXT, "tt0110413") is True

    def test_missing_imdb_link_treated_as_unverified_not_rejected(self):
        assert cm._film_page_matches(self.NO_LINK_WIKITEXT, "tt0110413") is True

    def test_find_film_page_rejects_wrong_search_result(self, tmp_path=None):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
            "originalTitle TEXT, startYear INTEGER)"
        )
        conn.execute(
            "INSERT INTO titles VALUES ('tt0118799', 'Life Is Beautiful', "
            "'La vita e bella', 1997)"
        )
        conn.commit()

        # Simulates the real bug: no exact-name page exists, but the search
        # fallback returns an unrelated film's page that happens to have a
        # Deaths section.
        def fake_get_wikitext(name):
            if name == "Paradise Road (1997)":
                return self.WRONG_MOVIE_WIKITEXT.replace("tt9999999", "tt0119859")
            return None  # no exact "Life Is Beautiful (1997)" page

        with (
            mock.patch.object(cm, "get_wikitext", side_effect=fake_get_wikitext),
            mock.patch.object(cm, "search_pages", return_value=["Paradise Road (1997)"]),
        ):
            page = cm._find_cinemorgue_film_page(conn, "tt0118799")

        assert page is None, "Wrong-movie search result must not be accepted"


class TestDeathDescriptionUpsert:
    """Regression coverage for: cinemorgue_deaths used INSERT OR IGNORE
    keyed on UNIQUE(actor_name, film_title, film_year, character_name).
    Film pages (enrich_title_deaths) never carry a death description —
    that only exists on an actor's own page (enrich_person_deaths). Since
    the film-phase pass always runs first, it claimed the row with
    death_description=NULL, and IGNORE then silently dropped the artist
    page's real description forever, regardless of scrape order. Fixed by
    upserting with COALESCE so whichever pass runs second fills real gaps
    without clobbering already-good data."""

    FILM_WIKITEXT = (
        "[http://www.imdb.com/title/tt0068646/ The Godfather]\n"
        "==Male Deaths==\n"
        "*[[Marlon Brando]] [''Don Vito Corleone'']\n"
    )
    ARTIST_WIKITEXT = (
        "==Film Deaths==\n"
        "*'''''The Godfather''''' '''(1972)''' [''Don Vito Corleone'']: "
        "Dies of a heart attack in the tomato garden.\n"
    )

    def _make_conn(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
            "originalTitle TEXT, startYear INTEGER, titleType TEXT)"
        )
        conn.execute(
            "CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)"
        )
        conn.execute(
            "INSERT INTO titles VALUES ('tt0068646', 'The Godfather', "
            "'The Godfather', 1972, 'movie')"
        )
        conn.execute(
            "INSERT INTO persons VALUES ('nm0000008', 'Marlon Brando')"
        )
        cm.ensure_schema(conn)
        conn.commit()
        return conn

    def test_artist_pass_after_film_pass_fills_in_description(self):
        conn = self._make_conn()

        with (
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=self.FILM_WIKITEXT),
        ):
            cm.enrich_title_deaths(conn, "tt0068646")

        row = conn.execute(
            "SELECT * FROM cinemorgue_deaths WHERE actor_name = 'Marlon Brando'"
        ).fetchone()
        assert row["death_description"] is None

        with (
            mock.patch.object(cm, "_find_cinemorgue_artist_page", return_value="Marlon Brando"),
            mock.patch.object(cm, "get_wikitext", return_value=self.ARTIST_WIKITEXT),
        ):
            cm.enrich_person_deaths(conn, "nm0000008")

        rows = conn.execute(
            "SELECT * FROM cinemorgue_deaths WHERE actor_name = 'Marlon Brando'"
        ).fetchall()
        assert len(rows) == 1, "Artist pass must update the existing row, not duplicate it"
        assert rows[0]["death_description"] == "Dies of a heart attack in the tomato garden."
        # Fields the film pass already set correctly must survive the upsert.
        assert rows[0]["tconst"] == "tt0068646"
        assert rows[0]["death_sex"] == "male"

    def test_film_pass_after_artist_pass_does_not_clobber_description(self):
        conn = self._make_conn()

        with (
            mock.patch.object(cm, "_find_cinemorgue_artist_page", return_value="Marlon Brando"),
            mock.patch.object(cm, "get_wikitext", return_value=self.ARTIST_WIKITEXT),
        ):
            cm.enrich_person_deaths(conn, "nm0000008")

        with (
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=self.FILM_WIKITEXT),
        ):
            cm.enrich_title_deaths(conn, "tt0068646")

        rows = conn.execute(
            "SELECT * FROM cinemorgue_deaths WHERE actor_name = 'Marlon Brando'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["death_description"] == "Dies of a heart attack in the tomato garden."
        assert rows[0]["death_sex"] == "male", "Film pass's death_sex must still fill in"


class TestForceRefreshBypassesAlreadyScrapedSkip:
    """Regression coverage for: enrich_title_deaths/enrich_person_deaths
    had no force parameter at all — the "already scraped" check always
    short-circuited on a second call, regardless of caller intent. This
    made the person page's "🔄 Refresh" button a silent no-op once any
    data existed (confirmed by reading the code: PersonPage.jsx's refresh
    button called enrichCinemorguePerson with no way to bypass the skip),
    and was the reason a matching refresh button was never added to the
    title-detail page — there was nothing for it to meaningfully do."""

    FILM_WIKITEXT_V1 = (
        "[http://www.imdb.com/title/tt0068646/ The Godfather]\n"
        "==Male Deaths==\n"
        "*[[Marlon Brando]] [''Don Vito Corleone'']\n"
    )
    FILM_WIKITEXT_V2 = (
        "[http://www.imdb.com/title/tt0068646/ The Godfather]\n"
        "==Male Deaths==\n"
        "*[[Marlon Brando]] [''Don Vito Corleone'']\n"
        "*[[James Caan]] [''Sonny Corleone'']\n"
    )

    def _make_conn(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, "
            "originalTitle TEXT, startYear INTEGER, titleType TEXT)"
        )
        conn.execute("CREATE TABLE persons (nconst TEXT PRIMARY KEY, primaryName TEXT)")
        conn.execute(
            "INSERT INTO titles VALUES ('tt0068646', 'The Godfather', "
            "'The Godfather', 1972, 'movie')"
        )
        cm.ensure_schema(conn)
        conn.commit()
        return conn

    def test_without_force_second_call_is_a_no_op(self):
        conn = self._make_conn()
        with (
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=self.FILM_WIKITEXT_V1),
        ):
            cm.enrich_title_deaths(conn, "tt0068646")
            # Simulates the wiki page having been edited since our last
            # scrape (a new death added) — without force, this must not
            # pick it up, matching the pre-fix "always skip" behavior.
            count = cm.enrich_title_deaths(conn, "tt0068646")

        assert count == 0
        rows = conn.execute("SELECT * FROM cinemorgue_deaths").fetchall()
        assert len(rows) == 1

    def test_with_force_re_scrapes_and_picks_up_new_content(self):
        conn = self._make_conn()
        with (
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=self.FILM_WIKITEXT_V1),
        ):
            cm.enrich_title_deaths(conn, "tt0068646")

        with (
            mock.patch.object(cm, "_find_cinemorgue_film_page", return_value="The Godfather (1972)"),
            mock.patch.object(cm, "get_wikitext", return_value=self.FILM_WIKITEXT_V2),
        ):
            count = cm.enrich_title_deaths(conn, "tt0068646", force=True)

        assert count == 2
        rows = conn.execute("SELECT actor_name FROM cinemorgue_deaths").fetchall()
        assert {r["actor_name"] for r in rows} == {"Marlon Brando", "James Caan"}


class TestLockRetry:
    """Regression coverage for: enrich_all_titles/enrich_all_persons caught
    every exception (including sqlite3.OperationalError: database is
    locked) with a bare `except Exception: log.error(...)` and moved on.
    Since enrich_title_deaths/enrich_person_deaths only commit once at
    the very end, a lock on that commit discarded the entire scrape (a
    real HTTP fetch + parse already done) for nothing — confirmed live:
    dozens of consecutive "database is locked" errors during a real batch
    run, each one throwing away already-found death data. A short retry
    recovers from transient contention without re-scraping."""

    def test_retries_on_locked_then_succeeds(self):
        calls = []

        def flaky(conn, tconst):
            calls.append(1)
            if len(calls) < 3:
                raise sqlite3.OperationalError("database is locked")
            return 5

        with mock.patch("time.sleep"):
            result = cm._run_with_lock_retry(flaky, None, "tt0000001")
        assert result == 5
        assert len(calls) == 3

    def test_gives_up_after_max_attempts(self):
        def always_locked(conn, tconst):
            raise sqlite3.OperationalError("database is locked")

        with mock.patch("time.sleep"), pytest.raises(sqlite3.OperationalError):
            cm._run_with_lock_retry(always_locked, None, "tt0000001", attempts=3)

    def test_non_lock_errors_propagate_immediately_without_retry(self):
        calls = []

        def other_error(conn, tconst):
            calls.append(1)
            raise sqlite3.OperationalError("no such table: title_genres")

        with pytest.raises(sqlite3.OperationalError):
            cm._run_with_lock_retry(other_error, None, "tt0000001")
        assert len(calls) == 1, "must not retry errors that aren't lock contention"

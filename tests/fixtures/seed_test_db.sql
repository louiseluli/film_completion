-- Deterministic baseline fixtures for film_completion_v2_test.
--
-- Many Postgres unit tests need "some real title" or "some actor
-- linked to some title" to hang FK-scoped test data off (e.g. a
-- Cinemorgue source_page referencing a real tconst). Rather than each
-- test grabbing an ARBITRARY row from a live database (the exact
-- pattern that twice corrupted real data this session -- see the W2
-- checkpoint's data-integrity finding), every test now gets a
-- fixed, known, disposable row from this seed instead.
--
-- Run once against a freshly migrated film_completion_v2_test:
--   psql -U film_completion_test -h localhost -d film_completion_v2_test \
--        -f tests/fixtures/seed_test_db.sql
--
-- Idempotent: safe to rerun (ON CONFLICT DO NOTHING everywhere).

INSERT INTO provenance.imdb_snapshots (snapshot_id, downloaded_at, import_status)
VALUES ('fixture-snapshot', now(), 'complete')
ON CONFLICT (snapshot_id) DO NOTHING;

-- 10 titles, every one with a real start_year. A bare `LIMIT 1/2/5`
-- with no WHERE clause (used throughout this suite to grab "some
-- title") must never risk landing on a NULL-year row and building a
-- garbage "Title (None)" page title -- found the hard way when an
-- earlier version of this fixture set two titles' start_year to NULL
-- and a bare LIMIT 1 picked one, silently breaking title-year
-- matching in two unrelated tests. Tests that specifically need a
-- NULL start_year should insert their own scoped row instead of
-- relying on one living here.
INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, start_year, end_year, runtime_minutes, snapshot_id) VALUES
    ('tt9000001', 'movie', 'Fixture Feature One',   'Fixture Feature One',   false, 1985, NULL, 100, 'fixture-snapshot'),
    ('tt9000002', 'movie', 'Fixture Feature Two',   'Fixture Feature Two',   false, 1994, NULL, 95,  'fixture-snapshot'),
    ('tt9000003', 'movie', 'Fixture Feature Three', 'Fixture Feature Three', false, 2001, NULL, 110, 'fixture-snapshot'),
    ('tt9000004', 'movie', 'Fixture Feature Four',  'Fixture Feature Four',  false, 2012, NULL, 120, 'fixture-snapshot'),
    ('tt9000005', 'movie', 'Fixture Feature Five',  'Fixture Feature Five',  false, 2020, NULL, 105, 'fixture-snapshot'),
    ('tt9000006', 'movie', 'Fixture Feature Six',   'Fixture Feature Six',   false, 1968, NULL, 90,  'fixture-snapshot'),
    ('tt9000007', 'movie', 'Fixture Feature Seven', 'Fixture Feature Seven', false, 1999, NULL, 98,  'fixture-snapshot'),
    ('tt9000008', 'movie', 'Fixture Feature Eight', 'Fixture Feature Eight', false, 2008, NULL, 102, 'fixture-snapshot'),
    ('tt9000009', 'movie', 'Fixture Feature Nine',  'Fixture Feature Nine',  false, 1977, NULL, 100, 'fixture-snapshot'),
    ('tt9000010','movie', 'Fixture Feature Ten',    'Fixture Feature Ten',   false, 2023, NULL, 115, 'fixture-snapshot')
ON CONFLICT (tconst) DO NOTHING;

-- 10 persons.
INSERT INTO core.persons (nconst, primary_name, birth_year, death_year, snapshot_id) VALUES
    ('nm9000001', 'Fixture Actor One',    1940, NULL, 'fixture-snapshot'),
    ('nm9000002', 'Fixture Actor Two',    1955, NULL, 'fixture-snapshot'),
    ('nm9000003', 'Fixture Actor Three',  1962, NULL, 'fixture-snapshot'),
    ('nm9000004', 'Fixture Actor Four',   1970, NULL, 'fixture-snapshot'),
    ('nm9000005', 'Fixture Actor Five',   1980, NULL, 'fixture-snapshot'),
    ('nm9000006', 'Fixture Director One', 1945, NULL, 'fixture-snapshot'),
    ('nm9000007', 'Fixture Director Two', 1958, NULL, 'fixture-snapshot'),
    ('nm9000008', 'Fixture Writer One',   1950, NULL, 'fixture-snapshot'),
    ('nm9000009', 'Fixture Actor Nine',   1990, NULL, 'fixture-snapshot'),
    ('nm9000010','Fixture Actor Ten',     1995, NULL, 'fixture-snapshot')
ON CONFLICT (nconst) DO NOTHING;

-- actor/actress principals across the first 6 titles -- covers every
-- test that needs "some actor/actress category principal joined to a
-- real title and person" without caring which one.
INSERT INTO core.title_principals (tconst, ordering, nconst, category, job) VALUES
    ('tt9000001', 1, 'nm9000001', 'actor',   NULL),
    ('tt9000001', 2, 'nm9000002', 'actress', NULL),
    ('tt9000002', 1, 'nm9000002', 'actress', NULL),
    ('tt9000002', 2, 'nm9000003', 'actor',   NULL),
    ('tt9000003', 1, 'nm9000003', 'actor',   NULL),
    ('tt9000004', 1, 'nm9000004', 'actor',   NULL),
    ('tt9000005', 1, 'nm9000005', 'actress', NULL),
    ('tt9000006', 1, 'nm9000001', 'actor',   NULL)
ON CONFLICT (tconst, ordering) DO NOTHING;

-- director/writer crew: title 1 has both (a "complete" case), title 2
-- has only a director (a "partial" case for the completeness matrix).
INSERT INTO core.title_crew_members (tconst, nconst, role) VALUES
    ('tt9000001', 'nm9000006', 'director'),
    ('tt9000001', 'nm9000008', 'writer'),
    ('tt9000002', 'nm9000007', 'director')
ON CONFLICT (tconst, nconst, role) DO NOTHING;

-- Every title.basics-cohort title must have exactly one
-- title_snapshot_attempts row (TestCoverageStateCompleteness in
-- test_cinemorgue_invariants.py checks this) -- 'not_attempted' is
-- the honest state for a title no Cinemorgue pass has ever touched.
INSERT INTO cinemorgue.title_snapshot_attempts (tconst, coverage_state)
SELECT tconst, 'not_attempted' FROM core.titles
ON CONFLICT (tconst) DO NOTHING;

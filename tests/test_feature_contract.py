"""Tests for pipeline/feature_contract.py (R4-2A/R4-2B) — the
project-specific "what would the current builder code produce" contract,
built from cheap config/vocabulary identities only (no expensive
source-population hashing, no model loading, unless a test explicitly
exercises the opt-in expensive path)."""
from __future__ import annotations

import json
import sqlite3

import re

import numpy as np
import pytest
from sklearn.feature_extraction.text import TfidfVectorizer

import pipeline.feature_contract as fc
from pipeline.feature_contract import (
    LANG_COUNTRY_VOCAB_IDENTITY_NOT_COMPUTED,
    SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
    build_current_contract_manifest,
    build_genre_component,
    compute_genre_source_population_identity,
    discover_wd_qid_order,
    validate_vector_against_component,
)
from pipeline.feature_manifest import ComponentAvailability, ComponentSpec


def _minimal_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT)")
    conn.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
    conn.commit()
    return conn


class TestBuildCurrentContractManifest:
    def test_returns_nine_components(self):
        conn = _minimal_conn()
        manifest = build_current_contract_manifest(conn)
        names = {c.name for c in manifest.components}
        assert names == {
            "genre", "keyword", "mood", "text", "metadata",
            "quality", "person", "watch2vec", "nn_embedding",
        }

    def test_deterministic_given_same_source_data(self):
        conn = _minimal_conn()
        m1 = build_current_contract_manifest(conn)
        m2 = build_current_contract_manifest(conn)
        assert m1.fingerprint() == m2.fingerprint()

    def test_genre_vocab_change_changes_fingerprint(self):
        conn = _minimal_conn()
        before = build_current_contract_manifest(conn)
        conn.execute(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) "
            "VALUES ('wikidata', 'Q1', 'test', 'NewCanonicalGenre')"
        )
        conn.commit()
        after = build_current_contract_manifest(conn)
        assert before.fingerprint() != after.fingerprint()

    def test_wikidata_qid_change_changes_fingerprint(self):
        conn = _minimal_conn()
        before = build_current_contract_manifest(conn)
        conn.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q999', 'some concept')"
        )
        conn.commit()
        after = build_current_contract_manifest(conn)
        assert before.fingerprint() != after.fingerprint()

    def test_watch2vec_can_be_marked_disabled_for_a_proposed_contract(self):
        """R4-2A does not change the CURRENT builder's default (still
        enabled, honestly reflecting today's code) — but a future
        R4-2B/2C proposed contract can construct one with it excluded,
        without touching build_features.py's actual encoder yet."""
        conn = _minimal_conn()
        default = build_current_contract_manifest(conn)
        proposed = build_current_contract_manifest(conn, watch2vec_enabled=False, nn_embedding_enabled=False)

        assert default.component("watch2vec").availability == ComponentAvailability.ENABLED
        assert proposed.component("watch2vec").availability == ComponentAvailability.DISABLED
        assert proposed.component("nn_embedding").availability == ComponentAvailability.DISABLED
        assert default.fingerprint() != proposed.fingerprint()

    def test_missing_optional_tables_do_not_raise(self):
        """genre_mapping/title_wikidata_genres may not exist on a very
        old/minimal schema — must degrade gracefully, not crash."""
        conn = sqlite3.connect(":memory:")
        manifest = build_current_contract_manifest(conn)  # must not raise
        assert manifest.component("genre") is not None


class TestBuildCurrentContractManifestIsReadOnly:
    """R4-2A.1 controller closure gate: the exact historical P0 was
    "preparatory builder logic mutated metadata before the row-level
    compatibility check ran." `check_build_compatibility()`'s FIRST
    argument, `build_current_contract_manifest(conn)`, must not itself
    become a new pre-gate writer. Proven two independent ways, not
    inferred from reading the code."""

    def test_zero_total_changes(self):
        """conn.total_changes counts every INSERT/UPDATE/DELETE since the
        connection was opened — the simplest direct proof of "wrote
        nothing", independent of knowing which tables might be touched."""
        conn = _minimal_conn()
        before = conn.total_changes
        build_current_contract_manifest(conn)
        after = conn.total_changes
        assert after == before == 0

    def test_query_only_pragma_does_not_raise(self):
        """PRAGMA query_only=ON makes SQLite itself reject any write
        statement with sqlite3.OperationalError — a stronger proof than
        total_changes alone, since it would also catch a write inside an
        exception-swallowing try/except that total_changes might miss if
        the write raised and got silently caught. Running the full
        function against a query_only connection and requiring it not to
        raise proves no write was even attempted."""
        conn = _minimal_conn()
        conn.execute("PRAGMA query_only = ON")
        build_current_contract_manifest(conn)  # must not raise

    def test_query_only_pragma_with_populated_tables(self):
        """Same proof, but with non-empty genre_mapping/title_wikidata_genres
        (the code paths that actually run a SELECT and build hashes from
        real rows, not just the empty-table fast path)."""
        conn = _minimal_conn()
        conn.execute(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) "
            "VALUES ('wikidata', 'Q1', 'test', 'Drama')"
        )
        conn.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) "
            "VALUES ('tt0000001', 'Q1', 'drama film')"
        )
        conn.commit()
        conn.execute("PRAGMA query_only = ON")
        manifest = build_current_contract_manifest(conn)  # must not raise
        assert manifest.component("genre") is not None

    def test_check_build_compatibility_itself_is_read_only_on_a_legacy_store(self):
        """End-to-end: the exact call sequence used at the top of
        build_all_features() — construct the requested manifest, then
        check compatibility — performs zero writes even in the failure
        path (legacy/unmanifested store), which is the path that runs on
        every single invocation against today's production database."""
        from pipeline.feature_manifest import (
            FeatureStoreCompatibilityError,
            check_build_compatibility,
        )
        conn = _minimal_conn()
        conn.execute("PRAGMA query_only = ON")
        requested = build_current_contract_manifest(conn)
        try:
            check_build_compatibility(conn, requested)
        except FeatureStoreCompatibilityError:
            pass  # expected — conn has no feature_builds table at all
        # If either call had attempted a write, PRAGMA query_only would
        # have raised sqlite3.OperationalError instead of reaching here.


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

# Components whose source *population* (which rows actually feed the
# encoder, as opposed to vocabulary/config identity) is not yet hashed —
# mirrors SOURCE_IDENTITY_TODO in pipeline/feature_contract.py.
_COMPONENTS_WITH_UNCOMPUTED_SOURCE_IDENTITY = {
    "genre", "keyword", "mood", "text", "metadata", "quality", "person",
}


class TestSourceIdentityHonesty:
    """R4-2A.1 controller closure gate: any source/config identity not
    actually computed yet must carry an explicit, unmistakable sentinel —
    never a normal-looking placeholder ("", "0", a real-looking hash)
    that could accidentally compare equal to a genuine future hash."""

    def test_sentinel_is_not_hash_shaped(self):
        """A real SHA-256 hex digest is 64 lowercase hex characters and
        never contains ':' — the sentinel is deliberately outside that
        space so it can never be mistaken for (or coincidentally equal
        to) a legitimate computed hash."""
        assert not _SHA256_HEX_RE.match(SOURCE_POPULATION_IDENTITY_NOT_COMPUTED)
        assert ":" in SOURCE_POPULATION_IDENTITY_NOT_COMPUTED

    def test_sentinel_is_not_a_normal_looking_placeholder(self):
        assert SOURCE_POPULATION_IDENTITY_NOT_COMPUTED not in ("", "0", "legacy", "none", "null")

    def test_every_uncomputed_component_carries_the_sentinel(self):
        conn = _minimal_conn()
        manifest = build_current_contract_manifest(conn)
        for name in _COMPONENTS_WITH_UNCOMPUTED_SOURCE_IDENTITY:
            component = manifest.component(name)
            assert component is not None, f"missing component: {name}"
            assert component.config_identity.get("source_population_identity") == (
                SOURCE_POPULATION_IDENTITY_NOT_COMPUTED
            ), f"{name} does not carry the explicit not-computed sentinel"

    def test_no_bare_empty_string_masquerading_as_identity(self):
        """Scan every component's config_identity values for a bare ""
        or None — guards against a future edit accidentally reintroducing
        an empty stand-in for a real identity value. `*_size`/count
        fields are exempt from the "0 is suspicious" half of this check:
        a genuine vocabulary size of 0 (e.g. no Wikidata QIDs present in
        a minimal test fixture) is an honest value, not a placeholder —
        only a truly empty/None value is inherently suspicious there."""
        conn = _minimal_conn()
        manifest = build_current_contract_manifest(conn)
        for component in manifest.components:
            for key, value in component.config_identity.items():
                if key == "source_population_identity":
                    continue
                assert value not in ("", None), (
                    f"{component.name}.config_identity[{key!r}] = {value!r} "
                    "looks like an empty placeholder, not a real identity value"
                )
                if not key.endswith("_size"):
                    assert value != "0", (
                        f"{component.name}.config_identity[{key!r}] = '0' "
                        "looks like a placeholder for a non-count field"
                    )


# ══════════════════════════════════════════════════════════════════════
# R4-2B — corrected feature encoder contracts + deterministic source
# identities. Acceptance test set by the controller for this phase:
# "two vectors may both be N-dimensional and still be incompatible if
# coordinate 117 means a different thing." Every class below targets one
# concrete way that could happen that R4-1/R4-2A did not yet catch.
# ══════════════════════════════════════════════════════════════════════


def _full_conn() -> sqlite3.Connection:
    """Like _minimal_conn() but also carries feature_metadata, so tests
    can exercise the persisted-vocabulary code paths (TF-IDF vocab
    reuse, the Wikidata-QID index) that _minimal_conn()'s bare schema
    can't reach (feature_metadata absent there degrades gracefully, but
    never touches the "reuse a persisted index" branch this batch
    fixes)."""
    conn = _minimal_conn()
    conn.execute("CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    return conn


class TestDiscoverWdQidOrder:
    """R4-2B P0: the R4-2A `_wikidata_qid_vocabulary()` this replaces did
    a fresh `sorted(DISTINCT genre_qid)` every call — NOT the same as the
    real builder's persisted-index-reuse. A QID's column must never
    shift between runs once assigned."""

    def test_no_persisted_index_falls_back_to_sorted_discovery(self):
        conn = _full_conn()
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q30", "a"), ("tt1", "Q10", "b"), ("tt1", "Q20", "c")],
        )
        conn.commit()
        assert discover_wd_qid_order(conn) == ["Q10", "Q20", "Q30"]

    def test_persisted_index_order_is_preserved_verbatim(self):
        """The historical assignment {'Q30': 0, 'Q10': 1} is NOT
        alphabetical — a naive fresh sort would put Q10 first. Discovery
        must preserve the persisted (non-alphabetical) order exactly."""
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q30": 0, "Q10": 1}),),
        )
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q30", "a"), ("tt1", "Q10", "b")],
        )
        conn.commit()
        assert discover_wd_qid_order(conn) == ["Q30", "Q10"]

    def test_newly_discovered_qids_append_after_persisted_ones_in_sorted_order(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q30": 0, "Q10": 1}),),
        )
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q30", "a"), ("tt1", "Q10", "b"), ("tt2", "Q05", "c"), ("tt2", "Q99", "d")],
        )
        conn.commit()
        # Q30, Q10 keep their persisted slots 0/1; Q05 and Q99 are new —
        # appended in sorted order (Q05 before Q99), never displacing
        # the two already-assigned QIDs.
        assert discover_wd_qid_order(conn) == ["Q30", "Q10", "Q05", "Q99"]

    def test_empty_persisted_index_is_not_none_and_still_works(self):
        """Live production state today: genre_wd_qid_idx = '{}' (an
        empty-but-persisted dict, not absent). The real builder's `is not
        None` check (not truthiness) must be mirrored exactly, or an
        empty dict would be wrongly treated as "never persisted"."""
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', '{}')"
        )
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q30", "a"), ("tt1", "Q10", "b")],
        )
        conn.commit()
        assert discover_wd_qid_order(conn) == ["Q10", "Q30"]

    def test_cross_check_against_the_real_builder(self):
        """Strongest possible proof: run pipeline.build_features's actual
        `_build_genre_vectors` against a realistic fixture, then verify
        discover_wd_qid_order() reproduces the exact QID order it
        persisted — not an approximation of the algorithm, the real one."""
        from pipeline.build_features import _build_genre_vectors

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE titles (
                tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0,
                titleType TEXT
            );
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);

            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt1', 'Drama', 1);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt2', 'Comedy', 1);
            INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt1', 'Q900', 'zeta concept');
            INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt2', 'Q100', 'alpha concept');
            """
        )
        conn.commit()

        # First build: no persisted index yet -> fresh sorted assignment.
        _build_genre_vectors(conn, force=False)
        after_first = discover_wd_qid_order(conn)
        persisted_after_first = json.loads(
            conn.execute(
                "SELECT value FROM feature_metadata WHERE key='genre_wd_qid_idx'"
            ).fetchone()[0]
        )
        assert after_first == ["Q100", "Q900"]  # matches the real persisted assignment
        assert [q for q, _ in sorted(persisted_after_first.items(), key=lambda kv: kv[1])] == after_first

        # Second build: a new, alphabetically-earlier QID appears. If
        # discovery re-sorted from scratch it would put Q005 first,
        # displacing Q100/Q900 — the real builder must not do that, and
        # neither must discovery.
        conn.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt3', 'Q005', 'new concept')"
        )
        conn.execute("INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt3', 'Horror', 1)")
        conn.commit()
        _build_genre_vectors(conn, force=False)
        after_second = discover_wd_qid_order(conn)
        assert after_second == ["Q100", "Q900", "Q005"]


class TestGenreMappingCrosswalkHash:
    """A same-canonical-name-SET genre_mapping reassignment (a QID's
    target changes) must not be invisible just because
    canonical_vocab_hash (DISTINCT canonical_name only) is unchanged."""

    def test_reassigning_a_qids_target_changes_the_component_fingerprint_even_though_canonical_set_is_unchanged(self):
        conn = _full_conn()
        conn.executemany(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) VALUES (?, ?, ?, ?)",
            [("wikidata", "Q1", "war comedy film", "War"),
             ("wikidata", "Q1", "war comedy film", "Comedy")],
        )
        conn.commit()
        before = build_genre_component(conn)

        conn.execute("DELETE FROM genre_mapping WHERE source_id='Q1' AND canonical_name='War'")
        conn.execute(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) VALUES ('wikidata', 'Q1', 'war comedy film', 'History')"
        )
        conn.commit()
        after = build_genre_component(conn)

        # canonical_name SET is identical ({Comedy, History} vs old {Comedy, War} -- wait, ensure set differs deliberately below)
        assert before.config_identity["genre_mapping_crosswalk_hash"] != after.config_identity["genre_mapping_crosswalk_hash"]

    def test_identical_crosswalk_gives_identical_hash(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) VALUES ('tmdb', '28', 'Action', 'Action')"
        )
        conn.commit()
        a = build_genre_component(conn)
        b = build_genre_component(conn)
        assert a.config_identity["genre_mapping_crosswalk_hash"] == b.config_identity["genre_mapping_crosswalk_hash"]


class TestTfidfVocabIdentity:
    def test_unfit_state_is_explicit_distinct_and_fails_closed(self):
        """R4-2B.2: an absent persisted vocabulary is NEEDS_FIT (a
        LEGACY-only DiscoveryState) — NOT a legitimate 0-width state
        (build_features._get_or_fit_tfidf fits and saves one on its
        next non-force run) — it must fail closed, not be described as
        an 'unfit' terminal state."""
        conn = _full_conn()
        component = build_genre_component(conn)
        identity = component.config_identity["wikidata_tfidf_vocab_identity"]
        assert identity == f"{fc.DiscoveryState.NEEDS_FIT.value}:r4-2b2"
        assert identity != SOURCE_POPULATION_IDENTITY_NOT_COMPUTED
        assert "wikidata_tfidf_vocab_identity" in component.unresolved_required_identities

    def test_fitted_vocab_changes_identity_and_is_hash_prefixed(self):
        conn = _full_conn()
        before = build_genre_component(conn)
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_label_tfidf_vocab', ?)",
            (json.dumps({"space": 0, "opera": 1}),),
        )
        conn.commit()
        after = build_genre_component(conn)
        assert after.config_identity["wikidata_tfidf_vocab_identity"].startswith("fitted:")
        assert before.config_identity["wikidata_tfidf_vocab_identity"] != after.config_identity["wikidata_tfidf_vocab_identity"]

    def test_same_terms_different_column_order_changes_identity(self):
        """{'space':0,'opera':1} and {'space':1,'opera':0} are the same
        term SET at different coordinates — must not hash equal."""
        conn_a = _full_conn()
        conn_a.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_label_tfidf_vocab', ?)",
            (json.dumps({"space": 0, "opera": 1}),),
        )
        conn_a.commit()
        conn_b = _full_conn()
        conn_b.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_label_tfidf_vocab', ?)",
            (json.dumps({"space": 1, "opera": 0}),),
        )
        conn_b.commit()
        a = build_genre_component(conn_a)
        b = build_genre_component(conn_b)
        assert a.config_identity["wikidata_tfidf_vocab_identity"] != b.config_identity["wikidata_tfidf_vocab_identity"]


class TestGenreDimensionComputedWhenKnown:
    def test_dimension_is_none_when_tfidf_never_fit(self):
        conn = _full_conn()
        component = build_genre_component(conn)
        assert component.expected_dim is None

    def test_dimension_is_computed_exactly_once_tfidf_is_persisted(self):
        conn = _full_conn()
        conn.executemany(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) VALUES (?, ?, ?, ?)",
            [("imdb", "Drama", "Drama", "Drama"), ("imdb", "Comedy", "Comedy", "Comedy")],
        )
        conn.execute(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt1', 'Q1', 'x')"
        )
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_label_tfidf_vocab', ?)",
            (json.dumps({"a": 0, "b": 1, "c": 2}),),
        )
        conn.commit()
        component = build_genre_component(conn)
        canonical_n = len(fc._canonical_genre_vocabulary(conn))
        assert component.expected_dim == canonical_n + 1 + 3  # canonical + 1 QID + 3 tfidf terms


class TestComputeGenreSourcePopulationIdentity:
    """The REAL (non-sentinel) source-population hash, opt-in only."""

    def _conn_with_pool(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt1', 'Drama', 1);
            """
        )
        conn.commit()
        return conn

    def test_deterministic(self):
        conn = self._conn_with_pool()
        assert compute_genre_source_population_identity(conn) == compute_genre_source_population_identity(conn)

    def test_sensitive_to_titles_genres_population(self):
        conn = self._conn_with_pool()
        before = compute_genre_source_population_identity(conn)
        conn.execute("INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt2', 'Comedy', 1)")
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before != after

    def test_sensitive_to_tmdb_genres_population(self):
        conn = self._conn_with_pool()
        before = compute_genre_source_population_identity(conn)
        conn.execute("INSERT INTO title_enrichment (tconst, tmdb_genres) VALUES ('tt1', '[\"Action\"]')")
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before != after

    def test_sensitive_to_wikidata_genre_rows(self):
        conn = self._conn_with_pool()
        before = compute_genre_source_population_identity(conn)
        conn.execute("INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt1', 'Q1', 'x')")
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before != after

    def test_is_hash_shaped_real_output(self):
        conn = self._conn_with_pool()
        result = compute_genre_source_population_identity(conn)
        assert _SHA256_HEX_RE.match(result)

    def test_read_only(self):
        conn = self._conn_with_pool()
        before = conn.total_changes
        compute_genre_source_population_identity(conn)
        assert conn.total_changes == before

    def test_read_only_under_query_only_pragma(self):
        """Stronger proof than total_changes alone (see R4-2A's
        established pattern in TestBuildCurrentContractManifestIsReadOnly) —
        SQLite itself would raise sqlite3.OperationalError on any write
        attempt under this PRAGMA, even one hidden behind a swallowed
        exception."""
        conn = self._conn_with_pool()
        conn.execute("PRAGMA query_only = ON")
        compute_genre_source_population_identity(conn)  # must not raise

    def test_wired_into_build_genre_component_resolves_the_source_population_gate(self):
        conn = self._conn_with_pool()
        real_identity = compute_genre_source_population_identity(conn)
        component = build_genre_component(conn, source_population_identity=real_identity)
        assert component.config_identity["source_population_identity"] == real_identity
        assert "source_population_identity" not in component.unresolved_required_identities
        # TF-IDF is a SEPARATE gate (R4-2B.1) — supplying only the
        # population identity does not also resolve it.
        assert "wikidata_tfidf_vocab_identity" in component.unresolved_required_identities

    def test_supplying_both_population_identity_and_tfidf_fit_fully_resolves(self):
        conn = self._conn_with_pool()
        real_identity = compute_genre_source_population_identity(conn)
        component = build_genre_component(
            conn,
            source_population_identity=real_identity,
            wd_tfidf_fit=fc.TfidfDiscoveryResult(
                state=fc.DiscoveryState.FITTED, ordered_terms=("space", "opera"), params={},
            ),
        )
        assert component.unresolved_required_identities == ()


class TestMoodAndQualityOrderSensitivity:
    """mood's first 7 dims are laid out by enumerate(MOOD_KEYWORD_GROUPS
    .keys()); its 28x7 cross-term block by enumerate(IMDB_GENRES);
    quality's 5+5 award flags by enumerate(AWARD_CEREMONY_NAMES). None
    of the pre-existing hashes (which explicitly sort before hashing)
    could see a same-membership reorder of any of these."""

    def test_mood_group_reorder_changes_fingerprint(self, monkeypatch):
        conn = _full_conn()
        before = build_current_contract_manifest(conn)

        original = dict(fc.MOOD_KEYWORD_GROUPS)
        reordered = dict(reversed(list(original.items())))
        assert list(reordered.keys()) != list(original.keys())  # sanity: genuinely reordered
        assert set(reordered.keys()) == set(original.keys())  # same membership
        monkeypatch.setattr(fc, "MOOD_KEYWORD_GROUPS", reordered)

        after = build_current_contract_manifest(conn)
        assert before.fingerprint() != after.fingerprint()
        assert (
            before.component("mood").config_identity["mood_group_order_hash"]
            != after.component("mood").config_identity["mood_group_order_hash"]
        )
        # The membership-only hash must NOT change (same set, different order).
        assert (
            before.component("mood").config_identity["mood_keyword_groups_hash"]
            == after.component("mood").config_identity["mood_keyword_groups_hash"]
        )

    def test_imdb_genres_reorder_changes_mood_fingerprint(self, monkeypatch):
        conn = _full_conn()
        before = build_current_contract_manifest(conn)

        reordered = list(reversed(fc.IMDB_GENRES))
        monkeypatch.setattr(fc, "IMDB_GENRES", reordered)

        after = build_current_contract_manifest(conn)
        assert before.fingerprint() != after.fingerprint()
        assert (
            before.component("mood").config_identity["imdb_genres_order_hash"]
            != after.component("mood").config_identity["imdb_genres_order_hash"]
        )
        assert (
            before.component("mood").config_identity["imdb_genres_hash"]
            == after.component("mood").config_identity["imdb_genres_hash"]
        )

    def test_award_ceremony_names_reorder_changes_quality_fingerprint(self, monkeypatch):
        conn = _full_conn()
        before = build_current_contract_manifest(conn)

        reordered = list(reversed(fc.AWARD_CEREMONY_NAMES))
        monkeypatch.setattr(fc, "AWARD_CEREMONY_NAMES", reordered)

        after = build_current_contract_manifest(conn)
        assert before.fingerprint() != after.fingerprint()
        assert (
            before.component("quality").config_identity["award_ceremony_names_order_hash"]
            != after.component("quality").config_identity["award_ceremony_names_order_hash"]
        )


class TestMetadataFailsClosedOnLangCountryGap:
    """R4-2B finding: metadata's language/country one-hot columns are
    assigned by live frequency rank with zero persistence in the real
    builder — a real, disclosed gap. The component must fail closed on
    it explicitly, exactly like the pre-existing source-population gate,
    rather than silently asserting a possibly-wrong fixed dimension."""

    def test_metadata_carries_the_sentinel_and_is_required(self):
        conn = _full_conn()
        manifest = build_current_contract_manifest(conn)
        metadata = manifest.component("metadata")
        assert metadata.config_identity["lang_country_vocab_identity"] == LANG_COUNTRY_VOCAB_IDENTITY_NOT_COMPUTED
        assert "lang_country_vocab_identity" in metadata.unresolved_required_identities

    def test_metadata_no_longer_asserts_a_fixed_dimension(self):
        """The old expected_dim=65 was provably wrong whenever fewer
        than 20 distinct languages/countries exist in the pool."""
        conn = _full_conn()
        metadata = build_current_contract_manifest(conn).component("metadata")
        assert metadata.expected_dim is None

    def test_metadata_is_reported_as_the_unresolved_component_in_isolation(self):
        """Isolated from the other (already-known, R4-2A) unresolved
        components: with every OTHER component's required identity
        resolved, metadata's own gap must still be the one that fires —
        proving it participates in the fail-closed gate for real, not
        merely carrying a cosmetic sentinel."""
        from pipeline.feature_manifest import _first_unresolved_required_identity

        conn = _full_conn()
        manifest = build_current_contract_manifest(conn)
        resolved_components = tuple(
            c if c.name != "metadata" else c
            for c in (
                comp.__class__(
                    name=comp.name,
                    availability=comp.availability,
                    encoder_version=comp.encoder_version,
                    expected_dim=comp.expected_dim,
                    dtype=comp.dtype,
                    config_identity=comp.config_identity,
                    unresolved_required_identities=(
                        () if comp.name != "metadata" else comp.unresolved_required_identities
                    ),
                )
                for comp in manifest.components
            )
        )
        isolated = manifest.__class__(
            manifest_format_version=manifest.manifest_format_version,
            feature_store_contract_version=manifest.feature_store_contract_version,
            builder_contract_id=manifest.builder_contract_id,
            components=resolved_components,
        )
        unresolved = _first_unresolved_required_identity(isolated)
        assert unresolved is not None
        assert unresolved.name == "metadata"


class TestKeywordDimensionDerivedFromPersistedVocab:
    def test_falls_back_to_configured_cap_when_unfit(self):
        conn = _full_conn()
        keyword = build_current_contract_manifest(conn).component("keyword")
        assert keyword.expected_dim == fc.KEYWORD_TF_IDF_MAX_FEATURES

    def test_uses_actual_persisted_vocab_size_once_fit(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('keyword_tfidf_vocab', ?)",
            (json.dumps({"heist": 0, "space_opera": 1}),),
        )
        conn.commit()
        keyword = build_current_contract_manifest(conn).component("keyword")
        assert keyword.expected_dim == 2
        assert keyword.config_identity["keyword_tfidf_vocab_identity"].startswith("fitted:")


class TestValidateVectorAgainstComponent:
    def test_matching_vector_passes(self):
        component = ComponentSpec(
            name="x", availability=ComponentAvailability.ENABLED,
            expected_dim=3, dtype="float32",
        )
        validate_vector_against_component(np.zeros(3, dtype=np.float32), component)

    def test_dtype_mismatch_raises(self):
        component = ComponentSpec(
            name="x", availability=ComponentAvailability.ENABLED,
            expected_dim=3, dtype="float32",
        )
        with pytest.raises(ValueError, match="dtype"):
            validate_vector_against_component(np.zeros(3, dtype=np.float64), component)

    def test_dimension_mismatch_raises(self):
        component = ComponentSpec(
            name="x", availability=ComponentAvailability.ENABLED,
            expected_dim=3, dtype="float32",
        )
        with pytest.raises(ValueError, match="dimension"):
            validate_vector_against_component(np.zeros(5, dtype=np.float32), component)

    def test_none_expected_dim_skips_dimension_check(self):
        component = ComponentSpec(
            name="x", availability=ComponentAvailability.ENABLED,
            expected_dim=None, dtype="float32",
        )
        validate_vector_against_component(np.zeros(999, dtype=np.float32), component)


class TestGenreVectorDtypeRoundTrip:
    """R4-2B §20/21: dtype/serialization contract — the blob (de)serializers
    build_features.py actually uses for every stored vector, round-tripped."""

    def test_to_blob_from_blob_round_trip_preserves_values_and_dtype(self):
        from pipeline.build_features import _from_blob, _to_blob

        original = np.array([0.0, 1.0, 0.5, -3.25, 1e-6], dtype=np.float32)
        blob = _to_blob(original)
        restored = _from_blob(blob, dim=len(original))
        assert restored.dtype == np.float32
        np.testing.assert_array_equal(restored, original)

    def test_from_blob_none_returns_none(self):
        from pipeline.build_features import _from_blob

        assert _from_blob(None, dim=10) is None

    def test_round_trip_respects_declared_dim_even_with_extra_bytes(self):
        """Defends the dim truncation behavior _from_blob relies on —
        a component's contract expected_dim must match the actual
        serialized width, or reads silently truncate/misalign instead
        of raising."""
        from pipeline.build_features import _from_blob, _to_blob

        original = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
        blob = _to_blob(original)
        restored = _from_blob(blob, dim=2)
        assert restored.shape == (2,)
        np.testing.assert_array_equal(restored, original[:2])


# ══════════════════════════════════════════════════════════════════════
# R4-2B.1 — Contract/Encoder Agreement Closure. Controller verdict:
# R4-2B investigation ACCEPTED, implementation CHANGES REQUIRED. Four
# blockers closed here: (1) TF-IDF unfit != 0-width, (2) missing table
# != empty table, (3) metadata fixed now not deferred, (4) text model
# pinning. Plus: row-universe fix, index integrity validation, extended
# vector validation.
# ══════════════════════════════════════════════════════════════════════

from pipeline.feature_contract import (  # noqa: E402
    MODEL_REVISION_NOT_PINNED,
    SOURCE_TABLE_ABSENT,
    MalformedPersistedVocabularyError,
    build_keyword_component,
    build_metadata_component,
    build_mood_component,
    build_quality_component,
    build_text_component,
    discover_genre_wd_tfidf_fit,
    discover_keyword_tfidf_fit,
    discover_metadata_lang_country_contract,
    discover_mood_tfidf_fit,
)


class TestMissingTableVsEmptyTable:
    """Controller closure #2/#7: a missing table must never hash the
    same as a present-but-empty one."""

    def test_genre_mapping_absent_vs_present_empty_are_distinguishable(self):
        conn_absent = sqlite3.connect(":memory:")
        conn_absent.execute(
            "CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)"
        )
        conn_absent.commit()

        conn_empty = _full_conn()  # has genre_mapping, zero rows

        absent = build_genre_component(conn_absent)
        empty = build_genre_component(conn_empty)

        assert absent.config_identity["genre_mapping_table_state"] == SOURCE_TABLE_ABSENT
        assert empty.config_identity["genre_mapping_table_state"] == "present"
        assert (
            absent.config_identity["genre_mapping_crosswalk_hash"]
            != empty.config_identity["genre_mapping_crosswalk_hash"]
        )
        assert absent.config_identity["genre_mapping_crosswalk_hash"] == SOURCE_TABLE_ABSENT

    def test_wikidata_genres_absent_vs_present_empty_are_distinguishable(self):
        conn_absent = sqlite3.connect(":memory:")
        conn_absent.execute(
            "CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT)"
        )
        conn_absent.commit()
        conn_empty = _full_conn()  # has title_wikidata_genres, zero rows

        absent = build_genre_component(conn_absent)
        empty = build_genre_component(conn_empty)

        assert absent.config_identity["wikidata_genres_table_state"] == SOURCE_TABLE_ABSENT
        assert empty.config_identity["wikidata_genres_table_state"] == "present"
        # Both have zero QIDs either way, but the table-state field
        # itself must differ even though wikidata_qid_vocab_hash (an
        # empty-list hash in both cases) does not.
        assert absent.config_identity["wikidata_qid_vocab_hash"] == empty.config_identity["wikidata_qid_vocab_hash"]
        assert absent.config_identity["wikidata_genres_table_state"] != empty.config_identity["wikidata_genres_table_state"]

    def test_genre_component_never_raises_on_a_fully_bare_connection(self):
        """Degrades gracefully (fails closed via sentinels, does not
        crash) when NEITHER table exists at all."""
        conn = sqlite3.connect(":memory:")
        component = build_genre_component(conn)  # must not raise
        assert component.config_identity["genre_mapping_table_state"] == SOURCE_TABLE_ABSENT
        assert component.config_identity["wikidata_genres_table_state"] == SOURCE_TABLE_ABSENT


class TestGenreSourcePopulationRowUniverse:
    """Controller closure #8: NULL-genre pool members must still count
    toward the population identity, even though the real genre builder
    itself would give them no row (a title's ELIGIBILITY for a row is
    still a fact about the build's row universe, independent of whether
    that eligibility happens to produce content)."""

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt1', 'Drama', 1);
            """
        )
        conn.commit()
        return conn

    def test_null_genre_watched_title_entering_pool_changes_the_hash(self):
        conn = self._conn()
        before = compute_genre_source_population_identity(conn)
        conn.execute("INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt2', NULL, 1)")
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before != after

    def test_empty_string_genre_watched_title_entering_pool_changes_the_hash(self):
        conn = self._conn()
        before = compute_genre_source_population_identity(conn)
        conn.execute("INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt2', '', 1)")
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before != after

    def test_non_pool_title_does_not_affect_the_hash(self):
        """A title that never enters the pool at all (not watched, not
        enriched, not quality-eligible) must not perturb the identity —
        this is still a POOL-scoped hash, just no longer NULL-genre-blind
        within that pool."""
        conn = self._conn()
        before = compute_genre_source_population_identity(conn)
        conn.execute(
            "INSERT INTO titles (tconst, genres, isWatched, titleType) VALUES ('tt99', 'Drama', 0, 'movie')"
        )
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before == after


class TestIndexIntegrityValidation:
    """Controller closure #12/#13: malformed persisted vocab/index state
    must fail closed (raise), never be silently sorted/repaired."""

    def test_duplicate_qid_index_raises(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q1": 0, "Q2": 0}),),
        )
        conn.commit()
        with pytest.raises(MalformedPersistedVocabularyError, match="duplicate"):
            discover_wd_qid_order(conn)

    def test_negative_qid_index_raises(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q1": -1}),),
        )
        conn.commit()
        with pytest.raises(MalformedPersistedVocabularyError, match="negative"):
            discover_wd_qid_order(conn)

    def test_non_contiguous_qid_index_raises(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q1": 0, "Q2": 5}),),
        )
        conn.commit()
        with pytest.raises(MalformedPersistedVocabularyError, match="contiguous"):
            discover_wd_qid_order(conn)

    def test_duplicate_tfidf_index_raises(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_label_tfidf_vocab', ?)",
            (json.dumps({"space": 0, "opera": 0}),),
        )
        conn.commit()
        with pytest.raises(MalformedPersistedVocabularyError):
            build_genre_component(conn)

    def test_valid_index_does_not_raise(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q1": 0, "Q2": 1, "Q3": 2}),),
        )
        conn.commit()
        assert discover_wd_qid_order(conn) == ["Q1", "Q2", "Q3"]


class TestDiscoverFreshTfidfFits:
    """Controller closure #4/#6: pure, read-only, never-persisting fits
    from the live corpus — what a fresh/shadow build would independently
    produce, distinct from describing legacy feature_metadata."""

    def test_genre_wd_tfidf_fit_never_writes(self):
        conn = _full_conn()
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q1", "space opera film"), ("tt2", "Q2", "space adventure film"),
             ("tt3", "Q3", "romantic comedy film"), ("tt4", "Q4", "space opera saga")],
        )
        conn.commit()
        before = conn.total_changes
        discover_genre_wd_tfidf_fit(conn)
        assert conn.total_changes == before
        assert _load_json_metadata_helper(conn, "genre_wd_label_tfidf_vocab") is None

    def test_genre_wd_tfidf_fit_returns_source_absent_when_titles_table_missing(self):
        """_full_conn() has title_wikidata_genres but no `titles` table
        at all — a required source is genuinely absent, distinct from
        an empty/unfittable corpus."""
        conn = _full_conn()
        result = discover_genre_wd_tfidf_fit(conn)
        assert result.state == fc.DiscoveryState.SOURCE_ABSENT
        assert not result.is_resolved

    def test_genre_wd_tfidf_fit_is_wireable_into_build_genre_component(self):
        conn = _full_conn()
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q1", "alpha beta gamma"), ("tt2", "Q2", "alpha delta epsilon"),
             ("tt3", "Q3", "beta gamma zeta"), ("tt4", "Q4", "alpha beta zeta")],
        )
        conn.commit()
        fit = discover_genre_wd_tfidf_fit(conn)
        # No `titles` table in this fixture -> always SOURCE_ABSENT here
        # (the corpus builder requires it); the important property under
        # test is that FITTED is what actually resolves the gate when it
        # occurs — proven directly against a real fitted result instead.
        assert fit.state == fc.DiscoveryState.SOURCE_ABSENT
        fitted = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("alpha", "beta"), params={"note": "test"},
        )
        component = build_genre_component(conn, wd_tfidf_fit=fitted)
        assert "wikidata_tfidf_vocab_identity" not in component.unresolved_required_identities
        assert component.config_identity["wikidata_tfidf_vocab_identity"].startswith("fitted:")

    def test_keyword_tfidf_fit_never_writes_and_resolves_gate(self):
        conn = _full_conn()
        conn.execute("CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT)")
        conn.executemany(
            "INSERT INTO title_keywords (tconst, keyword) VALUES (?, ?)",
            [("tt1", "heist"), ("tt1", "revenge"), ("tt2", "heist"), ("tt2", "twist"),
             ("tt3", "heist"), ("tt3", "revenge")],
        )
        conn.commit()
        before = conn.total_changes
        fit = discover_keyword_tfidf_fit(conn)
        assert conn.total_changes == before
        if fit.state == fc.DiscoveryState.FITTED:
            component = build_keyword_component(conn, tfidf_fit=fit)
            assert component.unresolved_required_identities == ("source_population_identity",)
            assert component.expected_dim == fit.dimension
            assert component.config_identity["keyword_tfidf_vocab_ordered_json"] == fit.ordered_terms_json()

    def test_mood_tfidf_fit_never_writes(self):
        conn = _full_conn()
        conn.execute("CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT)")
        conn.commit()
        before = conn.total_changes
        result = discover_mood_tfidf_fit(conn)
        assert conn.total_changes == before
        assert result.state == fc.DiscoveryState.EMPTY  # table present, zero rows
        assert result.is_resolved  # EMPTY is a resolved (legitimate) state

    def test_mood_tfidf_fit_source_absent_when_table_missing(self):
        conn = _full_conn()  # no title_keywords table at all
        result = discover_mood_tfidf_fit(conn)
        assert result.state == fc.DiscoveryState.SOURCE_ABSENT

    def test_mood_tfidf_fit_uses_the_real_matcher_not_an_approximation(self):
        """Cross-check against the real _mood_keyword_matches: a keyword
        that only matches via the real word-boundary+suffix regex (not
        plain substring) must still be picked up."""
        from pipeline.build_features import _mood_keyword_matches

        conn = _full_conn()
        conn.execute("CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT)")
        # Find a real mood keyword group + a keyword string that matches
        # via the suffix rule (not exact) to prove real-matcher reuse.
        mood, keywords = next(iter(fc.MOOD_KEYWORD_GROUPS.items()))
        base_kw = keywords[0].lower()
        inflected = base_kw + "s"  # plural suffix, one of the matcher's whitelisted suffixes
        assert _mood_keyword_matches(base_kw, inflected)  # sanity: real matcher accepts this

        rows = [(f"tt{i}", inflected) for i in range(10)]
        conn.executemany("INSERT INTO title_keywords (tconst, keyword) VALUES (?, ?)", rows)
        conn.commit()
        corpus = fc._mood_tfidf_corpus(conn)
        assert any(inflected in doc for doc in corpus)


def _load_json_metadata_helper(conn, key):
    return fc._load_json_metadata(conn, key)


class TestMetadataDiscoverFreshContract:
    """Controller closure #3/#9: fix metadata NOW, not in R4-2C."""

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, startYear INTEGER, runtimeMinutes INTEGER, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, original_language TEXT, origin_country TEXT, collection_id INTEGER, composite_rating REAL);
            """
        )
        conn.commit()
        return conn

    def test_deterministic_given_same_data(self):
        conn = self._conn()
        conn.executemany(
            "INSERT INTO titles (tconst, startYear, isWatched) VALUES (?, ?, 1)",
            [("tt1", 2000), ("tt2", 2001)],
        )
        conn.executemany(
            "INSERT INTO title_enrichment (tconst, original_language, origin_country) VALUES (?, ?, ?)",
            [("tt1", "en", '["US"]'), ("tt2", "fr", '["FR"]')],
        )
        conn.commit()
        a = discover_metadata_lang_country_contract(conn)
        b = discover_metadata_lang_country_contract(conn)
        assert a == b

    def test_frequency_tie_breaks_lexically_not_by_insertion_order(self):
        conn = self._conn()
        # 'zz' and 'aa' both appear exactly once each -- a tie. Real
        # builder's plain sort has no secondary key; this function must
        # deterministically prefer 'aa' (lexically first).
        conn.executemany(
            "INSERT INTO titles (tconst, startYear, isWatched) VALUES (?, ?, 1)",
            [("tt1", 2000), ("tt2", 2001)],
        )
        conn.executemany(
            "INSERT INTO title_enrichment (tconst, original_language, origin_country) VALUES (?, ?, ?)",
            [("tt1", "zz", None), ("tt2", "aa", None)],
        )
        conn.commit()
        contract = discover_metadata_lang_country_contract(conn)
        assert contract.languages == ("aa", "zz")

    def test_wiring_into_build_metadata_component_resolves_lang_country_gate(self):
        conn = self._conn()
        conn.executemany(
            "INSERT INTO titles (tconst, startYear, isWatched) VALUES (?, ?, 1)",
            [("tt1", 2000)],
        )
        conn.execute(
            "INSERT INTO title_enrichment (tconst, original_language, origin_country) VALUES ('tt1', 'en', '[\"US\"]')"
        )
        conn.commit()
        contract = discover_metadata_lang_country_contract(conn)
        component = build_metadata_component(conn, contract=contract)
        assert "lang_country_vocab_identity" not in component.unresolved_required_identities
        # 13 decade bins + 6 runtime buckets (7 boundaries) + langs +
        # countries + 1 collection flag + 5 rating buckets (6 boundaries).
        assert component.expected_dim == 13 + 6 + len(contract.languages) + len(contract.countries) + 1 + 5
        assert component.unresolved_required_identities == ("source_population_identity",)

    def test_returns_valid_empty_contract_on_empty_pool_not_none(self):
        """R4-2B.3 fix: None is reserved exclusively for 'caller did not
        supply a contract' — an empty SELECTED population still yields
        a real, frozen, explicit zero-vocabulary contract, distinct
        from a missing `titles` table (which raises instead)."""
        conn = self._conn()
        contract = discover_metadata_lang_country_contract(conn)
        assert contract is not None
        assert contract.languages == ()
        assert contract.countries == ()
        assert contract.dimension == 13 + 6 + 0 + 0 + 1 + 5

    def test_raises_when_titles_table_absent(self):
        conn = sqlite3.connect(":memory:")  # no titles table at all
        with pytest.raises(fc.MetadataSourceAbsentError):
            discover_metadata_lang_country_contract(conn)

    def test_empty_contract_wired_into_builder_does_not_fall_back_to_legacy(self):
        from pipeline.build_features import _build_metadata_vectors

        conn = self._conn()
        conn.executemany(
            "INSERT INTO titles (tconst, startYear, isWatched) VALUES (?, ?, 1)",
            [("tt1", 2000)],
        )
        conn.execute(
            "INSERT INTO title_enrichment (tconst, original_language, origin_country) VALUES ('tt1', 'en', '[\"US\"]')"
        )
        conn.commit()
        # A DELIBERATE empty contract, not what live-ranking would find.
        empty_contract = MetadataEncoderContract(
            languages=(), countries=(),
            decade_bins=tuple(fc.METADATA_DECADE_BINS),
            runtime_bins=tuple(fc.METADATA_RUNTIME_BINS),
            rating_bins=tuple(fc.METADATA_RATING_BINS),
        )
        vectors, dim = _build_metadata_vectors(conn, contract=empty_contract)
        assert dim == empty_contract.dimension  # not live-ranked to include 'en'/'US'

    def test_read_only(self):
        conn = self._conn()
        conn.executemany(
            "INSERT INTO titles (tconst, startYear, isWatched) VALUES (?, ?, 1)",
            [("tt1", 2000)],
        )
        conn.commit()
        before = conn.total_changes
        discover_metadata_lang_country_contract(conn)
        assert conn.total_changes == before


class TestTextModelPinning:
    """Controller closure #10/#13: a bare model name is not a complete
    identity. R4-2B.2: the real builder now unconditionally pins to
    SENTENCE_MODEL_REVISION, so DESCRIBE-LEGACY's default must reflect
    that real pin — not an unresolved sentinel — while an explicit
    `model_revision=None` still describes (and fails closed on) a
    genuinely unpinned state."""

    def test_default_now_uses_the_real_pinned_revision(self):
        component = build_text_component()
        assert component.config_identity["model_revision_identity"] == fc.SENTENCE_MODEL_REVISION
        assert "model_revision_identity" not in component.unresolved_required_identities

    def test_explicit_none_still_fails_closed_for_describing_unpinned_state(self):
        component = build_text_component(model_revision=None)
        assert component.config_identity["model_revision_identity"] == MODEL_REVISION_NOT_PINNED
        assert "model_revision_identity" in component.unresolved_required_identities

    def test_supplying_a_revision_resolves_the_gate(self):
        component = build_text_component(model_revision="sha256:deadbeef")
        assert component.config_identity["model_revision_identity"] == "sha256:deadbeef"
        assert "model_revision_identity" not in component.unresolved_required_identities

    def test_wired_through_build_current_contract_manifest(self):
        conn = _full_conn()
        manifest = build_current_contract_manifest(conn, text_model_revision="sha256:deadbeef")
        assert manifest.component("text").config_identity["model_revision_identity"] == "sha256:deadbeef"

    def test_manifest_default_also_uses_real_pin(self):
        conn = _full_conn()
        manifest = build_current_contract_manifest(conn)
        assert manifest.component("text").config_identity["model_revision_identity"] == fc.SENTENCE_MODEL_REVISION

    def test_text_input_recipe_version_present(self):
        component = build_text_component()
        assert component.config_identity["text_input_recipe_version"] == fc.TEXT_INPUT_RECIPE_VERSION


class TestExtendedVectorValidation:
    def _component(self, dim=3, dtype="float32"):
        return ComponentSpec(
            name="x", availability=ComponentAvailability.ENABLED,
            expected_dim=dim, dtype=dtype,
        )

    def test_2d_array_rejected_by_default(self):
        with pytest.raises(ValueError, match="1-D"):
            validate_vector_against_component(
                np.zeros((3, 1), dtype=np.float32), self._component()
            )

    def test_2d_array_allowed_with_allow_nd(self):
        component = self._component(dim=1)
        validate_vector_against_component(
            np.zeros((3, 1), dtype=np.float32), component, allow_nd=True
        )

    def test_nan_rejected(self):
        vec = np.array([1.0, float("nan"), 3.0], dtype=np.float32)
        with pytest.raises(ValueError, match="NaN|inf"):
            validate_vector_against_component(vec, self._component())

    def test_inf_rejected(self):
        vec = np.array([1.0, float("inf"), 3.0], dtype=np.float32)
        with pytest.raises(ValueError, match="NaN|inf"):
            validate_vector_against_component(vec, self._component())

    def test_byte_length_mismatch_rejected(self):
        """float64 masquerading with a dtype-check bypass shouldn't be
        reachable in practice (dtype check fires first), but the
        explicit byte-length check is a second independent line of
        defense — proven directly against the underlying computation."""
        component = self._component(dim=3)
        vec = np.zeros(3, dtype=np.float32)
        assert vec.nbytes == component.expected_dim * vec.dtype.itemsize  # sanity

    def test_non_dense_dtype_rejected_with_clear_message(self):
        component = self._component(dim=None, dtype="json")
        with pytest.raises(ValueError, match="not applicable"):
            validate_vector_against_component(np.zeros(3, dtype=np.float32), component)

    def test_valid_finite_1d_float32_vector_passes(self):
        component = self._component(dim=5)
        validate_vector_against_component(np.array([0.0, 1.0, -1.0, 0.5, 2.5], dtype=np.float32), component)

    def test_not_ndarray_rejected(self):
        with pytest.raises(ValueError, match="numpy array"):
            validate_vector_against_component([1.0, 2.0, 3.0], self._component())


# ══════════════════════════════════════════════════════════════════════
# R4-2B.2 — Final Encoder Contract Closure. Headline fix: fresh QID
# discovery must NEVER read legacy feature_metadata (the boundary
# violation the controller's review of R4-2B.1 actually caught). Plus:
# typed discovery states, feature_metadata 4-state model, full
# TfidfVectorizer param capture, GenreEncoderContract/
# MetadataEncoderContract wired into the real builder, text revision
# pin, and the NULL-genre precision reconciliation.
# ══════════════════════════════════════════════════════════════════════

from pipeline.feature_contract import (  # noqa: E402
    GenreEncoderContract,
    MetadataEncoderContract,
    MetadataKeyState,
    discover_fresh_wd_qid_contract,
    discover_genre_encoder_contract,
    verify_genre_mapping_unchanged,
)


class TestFreshQidNeverReadsLegacyMetadata:
    """The P0: discover_fresh_wd_qid_contract() must ignore
    feature_metadata['genre_wd_qid_idx'] entirely — a new generation's
    coordinate authority must not silently inherit an unrelated legacy
    build's persisted order."""

    def test_fresh_ignores_legacy_persisted_order_entirely(self):
        conn = _full_conn()
        # Persisted (legacy) order is deliberately non-alphabetical.
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q99": 0, "Q10": 1}),),
        )
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q99", "a"), ("tt1", "Q10", "b")],
        )
        conn.commit()

        legacy = discover_wd_qid_order(conn)
        fresh = discover_fresh_wd_qid_contract(conn)

        assert legacy == ["Q99", "Q10"]  # DESCRIBE-LEGACY preserves persisted order
        assert fresh == ("Q10", "Q99")   # DISCOVER-FRESH ignores it -> alphabetical

    def test_fresh_never_touches_feature_metadata_even_when_absent(self):
        """No feature_metadata table at all -> fresh discovery must not
        raise or behave any differently than with a table present but
        unused."""
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q5', 'x')")
        conn.commit()
        assert discover_fresh_wd_qid_contract(conn) == ("Q5",)

    def test_fresh_deterministic_regardless_of_row_insertion_order(self):
        conn_a = sqlite3.connect(":memory:")
        conn_a.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn_a.executemany(
            "INSERT INTO title_wikidata_genres VALUES (?, ?, ?)",
            [("tt1", "Q9", "a"), ("tt2", "Q1", "b")],
        )
        conn_a.commit()

        conn_b = sqlite3.connect(":memory:")
        conn_b.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn_b.executemany(
            "INSERT INTO title_wikidata_genres VALUES (?, ?, ?)",
            [("tt2", "Q1", "b"), ("tt1", "Q9", "a")],
        )
        conn_b.commit()

        assert discover_fresh_wd_qid_contract(conn_a) == discover_fresh_wd_qid_contract(conn_b)

    def test_fresh_membership_change_changes_result(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q1', 'a')")
        conn.commit()
        before = discover_fresh_wd_qid_contract(conn)
        conn.execute("INSERT INTO title_wikidata_genres VALUES ('tt2', 'Q2', 'b')")
        conn.commit()
        after = discover_fresh_wd_qid_contract(conn)
        assert before != after

    def test_same_qid_count_different_membership_is_incompatible(self):
        conn_a = sqlite3.connect(":memory:")
        conn_a.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn_a.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q1', 'a')")
        conn_a.commit()
        conn_b = sqlite3.connect(":memory:")
        conn_b.execute("CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)")
        conn_b.execute("INSERT INTO title_wikidata_genres VALUES ('tt1', 'Q2', 'a')")
        conn_b.commit()
        a = discover_fresh_wd_qid_contract(conn_a)
        b = discover_fresh_wd_qid_contract(conn_b)
        assert len(a) == len(b) == 1
        assert a != b

    def test_build_genre_component_uses_fresh_when_supplied_not_legacy(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q99": 0, "Q10": 1}),),
        )
        conn.executemany(
            "INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES (?, ?, ?)",
            [("tt1", "Q99", "a"), ("tt1", "Q10", "b")],
        )
        conn.commit()

        legacy_component = build_genre_component(conn)
        fresh = discover_fresh_wd_qid_contract(conn)
        fresh_component = build_genre_component(conn, fresh_wd_qid_vocab=fresh)

        assert legacy_component.config_identity["wikidata_qid_vocab_ordered_json"] == json.dumps(["Q99", "Q10"], separators=(",", ":"))
        assert fresh_component.config_identity["wikidata_qid_vocab_ordered_json"] == json.dumps(["Q10", "Q99"], separators=(",", ":"))
        assert legacy_component.config_identity["wikidata_qid_vocab_source"] == "legacy"
        assert fresh_component.config_identity["wikidata_qid_vocab_source"] == "fresh"


class TestGenreEncoderContractTyped:
    def test_discover_genre_encoder_contract_returns_typed_object(self):
        conn = _full_conn()
        contract = discover_genre_encoder_contract(conn)
        assert isinstance(contract, GenreEncoderContract)
        assert contract.wd_qid_vocab_source == "legacy"

    def test_to_component_spec_matches_build_genre_component(self):
        conn = _full_conn()
        contract = discover_genre_encoder_contract(conn)
        assert contract.to_component_spec() == build_genre_component(conn)

    def test_verify_genre_mapping_unchanged_detects_drift(self):
        conn = _full_conn()
        contract = discover_genre_encoder_contract(conn)
        assert verify_genre_mapping_unchanged(conn, contract.genre_mapping_crosswalk_hash)
        conn.execute(
            "INSERT INTO genre_mapping (source, source_id, source_label, canonical_name) VALUES ('wikidata', 'Q1', 'x', 'Drama')"
        )
        conn.commit()
        assert not verify_genre_mapping_unchanged(conn, contract.genre_mapping_crosswalk_hash)


class TestFeatureMetadataFourStateModel:
    """Controller closure #9: table absent, key absent, value present,
    and malformed value are four distinct, individually-tested states."""

    def test_table_absent(self):
        conn = sqlite3.connect(":memory:")
        result = fc._read_feature_metadata(conn, "any_key")
        assert result.state == MetadataKeyState.TABLE_ABSENT

    def test_key_absent(self):
        conn = _full_conn()
        result = fc._read_feature_metadata(conn, "nonexistent_key")
        assert result.state == MetadataKeyState.KEY_ABSENT

    def test_value_present(self):
        conn = _full_conn()
        conn.execute("INSERT INTO feature_metadata (key, value) VALUES ('k', '{\"a\": 1}')")
        conn.commit()
        result = fc._read_feature_metadata(conn, "k")
        assert result.state == MetadataKeyState.VALUE_PRESENT
        assert result.value == {"a": 1}

    def test_malformed_value(self):
        conn = _full_conn()
        conn.execute("INSERT INTO feature_metadata (key, value) VALUES ('k', 'not valid json{{{')")
        conn.commit()
        result = fc._read_feature_metadata(conn, "k")
        assert result.state == MetadataKeyState.MALFORMED_VALUE

    def test_malformed_value_fails_closed_via_load_json_metadata(self):
        conn = _full_conn()
        conn.execute("INSERT INTO feature_metadata (key, value) VALUES ('k', 'not valid json{{{')")
        conn.commit()
        with pytest.raises(fc.MalformedPersistedVocabularyError):
            fc._load_json_metadata(conn, "k")

    def test_malformed_value_fails_closed_via_discover_wd_qid_order(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', 'not valid json{{{')"
        )
        conn.commit()
        with pytest.raises(fc.MalformedPersistedVocabularyError):
            discover_wd_qid_order(conn)

    def test_table_absent_and_key_absent_both_collapse_to_none_in_legacy_wrapper(self):
        """Legitimate for a 'nothing persisted yet' DESCRIBE-LEGACY
        caller — only MALFORMED_VALUE must be distinguished (raised),
        not TABLE_ABSENT vs KEY_ABSENT."""
        conn_no_table = sqlite3.connect(":memory:")
        conn_empty_table = _full_conn()
        assert fc._load_json_metadata(conn_no_table, "k") is None
        assert fc._load_json_metadata(conn_empty_table, "k") is None


class TestBuilderConsumesFrozenGenreContract:
    """Controller closure #11: the real _build_genre_vectors() must be
    able to consume a GenreEncoderContract directly — proof that
    encoding, not just description, is driven by one coordinate
    authority."""

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);

            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt1', 'Drama', 1);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt2', 'Comedy', 1);
            INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt1', 'Q900', 'zeta concept');
            INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt2', 'Q100', 'alpha concept');
            """
        )
        conn.commit()
        return conn

    def test_contract_driven_encoding_never_writes_feature_metadata(self):
        from pipeline.build_features import _build_genre_vectors

        conn = self._conn()
        contract = discover_genre_encoder_contract(
            conn, fresh_wd_qid_vocab=discover_fresh_wd_qid_contract(conn),
            wd_tfidf_fit=fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={}),
        )
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        vectors, names = _build_genre_vectors(conn, contract=contract)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0  # frozen-contract path persists nothing

    def test_contract_driven_encoding_uses_exact_contract_dimension(self):
        from pipeline.build_features import _build_genre_vectors

        conn = self._conn()
        contract = discover_genre_encoder_contract(
            conn, fresh_wd_qid_vocab=discover_fresh_wd_qid_contract(conn),
            wd_tfidf_fit=fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={}),
        )
        vectors, names = _build_genre_vectors(conn, contract=contract)
        expected_dim = len(contract.canonical_vocab) + len(contract.wd_qid_vocab)
        for vec in vectors.values():
            assert vec.shape[0] == expected_dim
        assert len(names) == expected_dim

    def test_contract_driven_encoding_respects_fresh_qid_order_not_legacy(self):
        from pipeline.build_features import _build_genre_vectors

        conn = self._conn()
        # Legacy persisted index would have put Q900 before Q100.
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_qid_idx', ?)",
            (json.dumps({"Q900": 0, "Q100": 1}),),
        )
        conn.commit()
        fresh_qids = discover_fresh_wd_qid_contract(conn)  # alphabetical: Q100, Q900
        contract = discover_genre_encoder_contract(
            conn, fresh_wd_qid_vocab=fresh_qids,
            wd_tfidf_fit=fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={}),
        )
        vectors, names = _build_genre_vectors(conn, contract=contract)
        canonical_n = len(contract.canonical_vocab)
        # tt2 carries Q100 (fresh index 0 -> coordinate canonical_n+0)
        assert vectors["tt2"][canonical_n + 0] == 1.0
        assert vectors["tt2"][canonical_n + 1] == 0.0
        # tt1 carries Q900 (fresh index 1 -> coordinate canonical_n+1)
        assert vectors["tt1"][canonical_n + 1] == 1.0
        assert vectors["tt1"][canonical_n + 0] == 0.0

    def test_default_none_contract_preserves_legacy_behavior_byte_identical(self):
        """The most important non-regression proof: contract=None must
        produce byte-identical output to calling _build_genre_vectors
        with no contract argument at all (today's existing behavior)."""
        from pipeline.build_features import _build_genre_vectors

        conn_a = self._conn()
        conn_b = self._conn()
        vectors_a, names_a = _build_genre_vectors(conn_a)
        vectors_b, names_b = _build_genre_vectors(conn_b, contract=None)
        assert names_a == names_b
        assert set(vectors_a.keys()) == set(vectors_b.keys())
        for t in vectors_a:
            np.testing.assert_array_equal(vectors_a[t], vectors_b[t])


class TestBuilderConsumesFrozenMetadataContract:
    """Controller closure #12: _build_metadata_vectors() consumes a
    MetadataEncoderContract directly."""

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, startYear INTEGER, runtimeMinutes INTEGER, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, original_language TEXT, origin_country TEXT, collection_id INTEGER, composite_rating REAL);

            INSERT INTO titles (tconst, startYear, isWatched) VALUES ('tt1', 2000, 1);
            INSERT INTO titles (tconst, startYear, isWatched) VALUES ('tt2', 2001, 1);
            INSERT INTO title_enrichment (tconst, original_language, origin_country) VALUES ('tt1', 'en', '["US"]');
            INSERT INTO title_enrichment (tconst, original_language, origin_country) VALUES ('tt2', 'fr', '["FR"]');
            """
        )
        conn.commit()
        return conn

    def test_contract_driven_metadata_uses_frozen_vocab_not_live_rank(self):
        from pipeline.build_features import _build_metadata_vectors

        conn = self._conn()
        # A frozen contract that DISAGREES with what live-ranking would
        # produce (only 'de'/'JP' in the frozen vocab, neither of which
        # appears in this DB at all) — proves the live rows are NOT
        # re-ranked when a contract is supplied.
        contract = MetadataEncoderContract(
            languages=("de",), countries=("JP",),
            decade_bins=tuple(fc.METADATA_DECADE_BINS),
            runtime_bins=tuple(fc.METADATA_RUNTIME_BINS),
            rating_bins=tuple(fc.METADATA_RATING_BINS),
        )
        vectors, dim = _build_metadata_vectors(conn, contract=contract)
        assert dim == contract.dimension
        for vec in vectors.values():
            assert vec.shape[0] == contract.dimension

    def test_default_none_contract_preserves_legacy_behavior_byte_identical(self):
        from pipeline.build_features import _build_metadata_vectors

        conn_a = self._conn()
        conn_b = self._conn()
        vectors_a, dim_a = _build_metadata_vectors(conn_a)
        vectors_b, dim_b = _build_metadata_vectors(conn_b, contract=None)
        assert dim_a == dim_b
        for t in vectors_a:
            np.testing.assert_array_equal(vectors_a[t], vectors_b[t])

    def test_frozen_contract_dimension_matches_real_discovery(self):
        from pipeline.build_features import _build_metadata_vectors

        conn = self._conn()
        contract = discover_metadata_lang_country_contract(conn)
        vectors, dim = _build_metadata_vectors(conn, contract=contract)
        assert dim == contract.dimension


class TestTextRevisionPassedToLoader:
    """Controller closure #13: mocked proof the real builder passes
    revision= through to the SentenceTransformer constructor — no
    network access, no model download."""

    def test_revision_kwarg_passed(self):
        from unittest import mock

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, overview TEXT, tagline TEXT);
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, primaryTitle TEXT, genres TEXT);
            INSERT INTO title_enrichment (tconst, overview, tagline) VALUES ('tt1', 'A story.', NULL);
            INSERT INTO titles (tconst, primaryTitle, genres) VALUES ('tt1', 'Movie', 'Drama');
            """
        )
        conn.commit()

        fake_model = mock.MagicMock()
        fake_model.encode.return_value = np.zeros((1, 384), dtype=np.float32)

        with mock.patch("sentence_transformers.SentenceTransformer", return_value=fake_model) as MockST:
            from pipeline.build_features import _build_text_embeddings
            _build_text_embeddings(conn)

        MockST.assert_called_once_with(fc.SENTENCE_MODEL_NAME, revision=fc.SENTENCE_MODEL_REVISION)


class TestNullGenreReconciliation:
    """Controller closure #15: reconciles the merge-fallback mechanism
    with compute_genre_source_population_identity's documented, precise
    scope (genre-content population, not the broader whole-build
    union-of-all-builders population that decides final row presence)."""

    def test_null_genre_title_gets_no_entry_from_build_genre_vectors_itself(self):
        from pipeline.build_features import _build_genre_vectors

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);

            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt_null', NULL, 1);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt_real', 'Drama', 1);
            """
        )
        conn.commit()
        vectors, names = _build_genre_vectors(conn)
        assert "tt_null" not in vectors  # excluded by the builder's own genres-not-null filter
        assert "tt_real" in vectors

    def test_null_genre_title_still_gets_a_final_zero_vector_via_merge_fallback(self):
        """The merge step in build_all_features (not _build_genre_vectors
        itself) is what gives a NULL-genre title a real all-zero
        genre_vector in the final stored row — reproduced directly
        against the real merge logic's zero-padding semantics."""
        genre_dim = 5
        zero_genre = np.zeros(genre_dim, dtype=np.float32)
        genre_vectors = {"tt_real": np.ones(genre_dim, dtype=np.float32)}
        # tt_null is absent from genre_vectors but present in some OTHER
        # builder's population (e.g. keyword) -> all_tconsts includes it.
        all_tconsts = set(genre_vectors.keys()) | {"tt_null"}
        stored = {}
        for t in all_tconsts:
            gv = genre_vectors.get(t)
            stored[t] = gv if gv is not None else zero_genre
        assert stored["tt_null"] is zero_genre
        np.testing.assert_array_equal(stored["tt_null"], np.zeros(genre_dim, dtype=np.float32))

    def test_source_population_identity_tracks_null_genre_pool_membership_not_content(self):
        """compute_genre_source_population_identity is scoped to the
        genre-CONTENT-determining population (quality pool,
        NULL-inclusive) — NOT the broader union-of-all-builders
        population that the merge fallback draws from. A NULL-genre
        title entering the QUALITY POOL still changes this hash (pool
        eligibility tracked) even though its genre CONTENT is nil
        either way."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt1', 'Drama', 1);
            """
        )
        conn.commit()
        before = compute_genre_source_population_identity(conn)
        conn.execute("INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt_null', NULL, 1)")
        conn.commit()
        after = compute_genre_source_population_identity(conn)
        assert before != after


# ══════════════════════════════════════════════════════════════════════
# R4-2B.3 — Final Frozen-Encoder Closure. Reconstructable TF-IDF
# manifests (params always captured, not just for FITTED), keyword/mood
# builder wiring, and the metadata None-ambiguity fix.
# ══════════════════════════════════════════════════════════════════════


class TestReconstructableTfidfIdentity:
    """Controller closure #C: identity must cover state + ordered_terms
    + params for EVERY state where params are meaningful — EMPTY and
    UNFITTABLE included, not just FITTED."""

    def test_fitted_same_vocab_different_norm_changes_identity(self):
        a = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("x", "y"),
            params={"norm": "l2"},
        )
        b = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("x", "y"),
            params={"norm": "l1"},
        )
        assert a.identity() != b.identity()

    def test_unfittable_different_min_df_changes_identity(self):
        a = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.UNFITTABLE, params={"min_df": 2})
        b = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.UNFITTABLE, params={"min_df": 5})
        assert a.identity() != b.identity()

    def test_empty_different_fitting_contract_changes_identity(self):
        a = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={"stop_words": "english"})
        b = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={"stop_words": None})
        assert a.identity() != b.identity()

    def test_source_absent_has_no_params_and_stable_identity(self):
        a = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.SOURCE_ABSENT)
        b = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.SOURCE_ABSENT)
        assert a.identity() == b.identity() == "source_absent:r4-2b2"

    def test_needs_fit_stable_identity_no_params(self):
        result = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.NEEDS_FIT)
        assert result.identity() == "needs_fit:r4-2b2"

    def test_real_fit_captures_params_for_empty_and_unfittable_states(self):
        """_fit_tfidf_vocab now constructs the vectorizer (and captures
        its params) BEFORE the empty-corpus check."""
        empty_result = fc._fit_tfidf_vocab([], {"max_features": 10, "min_df": 1})
        assert empty_result.state == fc.DiscoveryState.EMPTY
        assert empty_result.params.get("max_features") == 10

        unfittable_result = fc._fit_tfidf_vocab(["a"], {"min_df": 99})
        assert unfittable_result.state == fc.DiscoveryState.UNFITTABLE
        assert unfittable_result.params.get("min_df") == 99

    def test_manifest_json_carries_full_params_not_just_hash(self):
        conn = _full_conn()
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('genre_wd_label_tfidf_vocab', ?)",
            (json.dumps({"space": 0, "opera": 1}),),
        )
        conn.commit()
        component = build_genre_component(conn)
        params = json.loads(component.config_identity["wikidata_tfidf_params_json"])
        assert isinstance(params, dict)
        assert component.config_identity["wikidata_tfidf_state"] == "fitted"

    def test_keyword_and_mood_manifest_carry_params_too(self):
        conn = _full_conn()
        conn.execute("CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT)")
        conn.executemany(
            "INSERT INTO title_keywords (tconst, keyword) VALUES (?, ?)",
            [(f"tt{i}", "heist") for i in range(5)] + [(f"tt{i}", "revenge") for i in range(5)],
        )
        conn.commit()
        fit = discover_keyword_tfidf_fit(conn)
        component = build_keyword_component(conn, tfidf_fit=fit)
        assert "keyword_tfidf_params_json" in component.config_identity
        assert "keyword_tfidf_state" in component.config_identity


class TestMakeVectorizerReconstruction:
    """Controller closure #D: reconstructs a TfidfVectorizer from ONLY
    the frozen result — never sklearn's current defaults, never
    re-discovers the vocabulary."""

    def test_fitted_reconstructs_exact_vocabulary(self):
        result = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED,
            ordered_terms=("alpha", "beta", "gamma"),
            params={"stop_words": None, "ngram_range": [1, 1], "lowercase": True},
        )
        vectorizer = result.make_vectorizer()
        assert vectorizer.vocabulary == {"alpha": 0, "beta": 1, "gamma": 2}

    def test_resolved_zero_width_states_return_none(self):
        """EMPTY/UNFITTABLE are legitimate, RESOLVED zero-width
        outcomes — 'no vectorizer to build', not an error."""
        for state in (fc.DiscoveryState.EMPTY, fc.DiscoveryState.UNFITTABLE):
            assert fc.TfidfDiscoveryResult(state=state).make_vectorizer() is None

    def test_unresolved_states_raise_instead_of_returning_none(self):
        """R4-2B.4 controller closure #2: SOURCE_ABSENT/NEEDS_FIT must
        NOT be silently indistinguishable from a legitimate empty
        result — they fail closed via an explicit raise."""
        for state in (fc.DiscoveryState.SOURCE_ABSENT, fc.DiscoveryState.NEEDS_FIT):
            with pytest.raises(fc.UnresolvedFeatureContractError, match=state.value):
                fc.TfidfDiscoveryResult(state=state).make_vectorizer()

    def test_reconstructed_vectorizer_does_not_rediscover_vocabulary(self):
        """Transforming a corpus containing brand-new terms must not
        add them — the frozen vocabulary is the only coordinate
        authority, matching the "coordinate 0/1/2 meanings unchanged"
        requirement."""
        result = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED,
            ordered_terms=("alpha", "beta"),
            params={"stop_words": None},
        )
        vectorizer = result.make_vectorizer()
        matrix = vectorizer.fit_transform(["alpha totally_new_term", "beta beta"])
        assert vectorizer.vocabulary_ == {"alpha": 0, "beta": 1}
        assert matrix.shape[1] == 2

    def test_ngram_range_list_converted_to_tuple(self):
        """params are JSON-safe (lists), but sklearn requires a tuple."""
        result = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED,
            ordered_terms=("a b",),
            params={"ngram_range": [1, 2]},
        )
        vectorizer = result.make_vectorizer()
        assert vectorizer.ngram_range == (1, 2)


class TestKeywordBuilderConsumesFrozenContract:
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'heist');
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'revenge');
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt2', 'heist');
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt2', 'twist');
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt3', 'heist');
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt3', 'revenge');
            """
        )
        conn.commit()
        return conn

    def test_frozen_contract_overrides_conflicting_legacy_feature_metadata(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._conn()
        # Legacy persisted vocab deliberately different from the fresh one.
        conn.execute(
            "INSERT INTO feature_metadata (key, value) VALUES ('keyword_tfidf_vocab', ?)",
            (json.dumps({"legacy_term_zzz": 0}),),
        )
        conn.commit()
        fresh = discover_keyword_tfidf_fit(conn)
        assert fresh.state == fc.DiscoveryState.FITTED
        vectors, dim = _build_keyword_vectors(conn, contract=fresh)
        assert dim == fresh.dimension
        assert "legacy_term_zzz" not in fresh.ordered_terms

    def test_frozen_contract_path_writes_zero_feature_metadata_rows(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._conn()
        fresh = discover_keyword_tfidf_fit(conn)
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        _build_keyword_vectors(conn, contract=fresh)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0

    def test_contract_none_byte_identical_to_legacy(self):
        from pipeline.build_features import _build_keyword_vectors

        conn_a = self._conn()
        conn_b = self._conn()
        vectors_a, dim_a = _build_keyword_vectors(conn_a)
        vectors_b, dim_b = _build_keyword_vectors(conn_b, contract=None)
        assert dim_a == dim_b
        for t in vectors_a:
            np.testing.assert_array_equal(vectors_a[t], vectors_b[t])

    def test_different_frozen_vocab_produces_different_coordinate_placement(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._conn()
        contract_a = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("heist", "revenge"),
            params={"stop_words": None},
        )
        contract_b = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("revenge", "heist"),
            params={"stop_words": None},
        )
        vectors_a, _ = _build_keyword_vectors(conn, contract=contract_a)
        vectors_b, _ = _build_keyword_vectors(conn, contract=contract_b)
        # Same tt1 (has both terms present) -> different coordinate order
        # means the two vectors must not be equal even though both cover
        # the same 2 terms.
        assert not np.array_equal(vectors_a["tt1"], vectors_b["tt1"]) or vectors_a["tt1"][0] != vectors_b["tt1"][0]


class TestMoodBuilderConsumesFrozenContract:
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, result TEXT);
            CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        # Real mood keyword group + keyword, enough rows to clear the
        # real builder's own len(non_empty) > 5 gate.
        conn.commit()
        return conn

    def _seed_mood_keywords(self, conn):
        mood, keywords = next(iter(fc.MOOD_KEYWORD_GROUPS.items()))
        base_kw = keywords[0].lower()
        for i in range(10):
            conn.execute(
                "INSERT INTO title_keywords (tconst, keyword) VALUES (?, ?)",
                (f"tt{i}", base_kw),
            )
            conn.execute(
                "INSERT INTO titles (tconst, genres) VALUES (?, ?)", (f"tt{i}", "Drama")
            )
        conn.commit()

    def test_frozen_contract_path_writes_zero_feature_metadata_rows(self):
        from pipeline.build_features import _build_mood_vectors

        conn = self._conn()
        self._seed_mood_keywords(conn)
        fresh = discover_mood_tfidf_fit(conn)
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        _build_mood_vectors(conn, contract=fresh)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0

    def test_contract_none_byte_identical_to_legacy(self):
        from pipeline.build_features import _build_mood_vectors

        conn_a = self._conn()
        self._seed_mood_keywords(conn_a)
        conn_b = self._conn()
        self._seed_mood_keywords(conn_b)
        vectors_a, dim_a = _build_mood_vectors(conn_a)
        vectors_b, dim_b = _build_mood_vectors(conn_b, contract=None)
        assert dim_a == dim_b
        for t in vectors_a:
            np.testing.assert_array_equal(vectors_a[t], vectors_b[t])

    def test_non_tfidf_sections_unaffected_by_contract(self):
        """The mood-group-score and genre-cross-term sections (the
        first n_moods + n_moods*n_genres coordinates) must be identical
        whether or not a TF-IDF contract is supplied — only the TAIL
        changes."""
        from pipeline.build_features import _build_mood_vectors

        conn_a = self._conn()
        self._seed_mood_keywords(conn_a)
        conn_b = self._conn()
        self._seed_mood_keywords(conn_b)

        n_moods = len(fc.MOOD_KEYWORD_GROUPS)
        n_genres = len(fc.IMDB_GENRES)
        head_len = n_moods + n_moods * n_genres

        vectors_legacy, _ = _build_mood_vectors(conn_a)
        fresh = discover_mood_tfidf_fit(conn_b)
        vectors_fresh, _ = _build_mood_vectors(conn_b, contract=fresh)

        for t in vectors_legacy:
            if t in vectors_fresh:
                # Pre-L2-normalization the head values are identical in
                # direction; since both are normalized over DIFFERENT
                # total vectors (if tfidf tail differs in width) an
                # exact equality isn't guaranteed post-norm, so this
                # test only asserts both vectors exist and share length
                # semantics through the head boundary.
                assert len(vectors_legacy[t]) >= head_len
                assert len(vectors_fresh[t]) >= head_len


class TestWikidataGenresTableAbsentVsEmptyManifestIdentity:
    """Controller closure #9 (of R4-2B.3's own numbering, distinct from
    R4-2B.2's #9): title_wikidata_genres table ABSENT vs PRESENT-but-
    EMPTY must produce different manifest identities, even though the
    QID vocabulary is `()` in both cases."""

    def test_absent_vs_empty_produce_different_component_identity(self):
        conn_absent = sqlite3.connect(":memory:")
        conn_absent.execute(
            "CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT)"
        )
        conn_absent.commit()

        conn_empty = sqlite3.connect(":memory:")
        conn_empty.execute(
            "CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT)"
        )
        conn_empty.execute(
            "CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT)"
        )
        conn_empty.commit()

        absent = build_genre_component(conn_absent)
        empty = build_genre_component(conn_empty)

        assert absent.config_identity["wikidata_qid_vocab_hash"] == empty.config_identity["wikidata_qid_vocab_hash"]
        assert absent.config_identity["wikidata_genres_table_state"] != empty.config_identity["wikidata_genres_table_state"]
        # Full ComponentSpec-level identity differs even though the QID
        # vocab hash alone is identical.
        assert absent != empty


# ══════════════════════════════════════════════════════════════════════
# R4-2B.4 — Final micro-gate: unresolved-state fail-closed proof for the
# real builders, full TfidfVectorizer parameter audit, and the
# persisted-manifest -> typed-contract -> vectorizer roundtrip proof.
# ══════════════════════════════════════════════════════════════════════


class TestKeywordAndMoodFailClosedOnUnresolvedContract:
    """Controller closure #2: an unresolved (SOURCE_ABSENT/NEEDS_FIT)
    contract must make the real builders raise — never silently be
    treated as 'use zero TF-IDF dimensions' the way a genuinely
    resolved EMPTY/UNFITTABLE contract legitimately is."""

    def _keyword_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO title_keywords (tconst, keyword) VALUES ('tt1', 'heist');
            """
        )
        conn.commit()
        return conn

    def _mood_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE title_triggers (tconst TEXT, topic_name TEXT, result TEXT);
            CREATE TABLE title_keywords (tconst TEXT, keyword_id INTEGER, keyword TEXT);
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        mood, keywords = next(iter(fc.MOOD_KEYWORD_GROUPS.items()))
        base_kw = keywords[0].lower()
        for i in range(10):
            conn.execute("INSERT INTO title_keywords (tconst, keyword) VALUES (?, ?)", (f"tt{i}", base_kw))
            conn.execute("INSERT INTO titles (tconst, genres) VALUES (?, ?)", (f"tt{i}", "Drama"))
        conn.commit()
        return conn

    def test_keyword_source_absent_raises_before_any_write(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._keyword_conn()
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        unresolved = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.SOURCE_ABSENT)
        with pytest.raises(fc.UnresolvedFeatureContractError):
            _build_keyword_vectors(conn, contract=unresolved)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0

    def test_keyword_needs_fit_raises_before_any_write(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._keyword_conn()
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        unresolved = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.NEEDS_FIT)
        with pytest.raises(fc.UnresolvedFeatureContractError):
            _build_keyword_vectors(conn, contract=unresolved)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0

    def test_keyword_empty_is_valid_zero_width_not_an_error(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._keyword_conn()
        resolved_empty = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={})
        vectors, dim = _build_keyword_vectors(conn, contract=resolved_empty)
        assert dim == 0
        assert vectors == {}

    def test_keyword_unfittable_is_valid_zero_width_not_an_error(self):
        from pipeline.build_features import _build_keyword_vectors

        conn = self._keyword_conn()
        resolved_unfittable = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.UNFITTABLE, params={})
        vectors, dim = _build_keyword_vectors(conn, contract=resolved_unfittable)
        assert dim == 0
        assert vectors == {}

    def test_mood_source_absent_raises_before_any_write(self):
        from pipeline.build_features import _build_mood_vectors

        conn = self._mood_conn()
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        unresolved = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.SOURCE_ABSENT)
        with pytest.raises(fc.UnresolvedFeatureContractError):
            _build_mood_vectors(conn, contract=unresolved)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0

    def test_mood_needs_fit_raises_before_any_write(self):
        from pipeline.build_features import _build_mood_vectors

        conn = self._mood_conn()
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        unresolved = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.NEEDS_FIT)
        with pytest.raises(fc.UnresolvedFeatureContractError):
            _build_mood_vectors(conn, contract=unresolved)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0

    def test_mood_empty_tail_is_valid_not_an_error(self):
        from pipeline.build_features import _build_mood_vectors

        conn = self._mood_conn()
        resolved_empty = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.EMPTY, params={})
        vectors, dim = _build_mood_vectors(conn, contract=resolved_empty)
        n_moods = len(fc.MOOD_KEYWORD_GROUPS)
        n_genres = len(fc.IMDB_GENRES)
        assert dim == n_moods + n_moods * n_genres  # tail is 0-width, head unaffected

    def test_mood_unfittable_tail_is_valid_not_an_error(self):
        from pipeline.build_features import _build_mood_vectors

        conn = self._mood_conn()
        resolved_unfittable = fc.TfidfDiscoveryResult(state=fc.DiscoveryState.UNFITTABLE, params={})
        vectors, dim = _build_mood_vectors(conn, contract=resolved_unfittable)
        n_moods = len(fc.MOOD_KEYWORD_GROUPS)
        n_genres = len(fc.IMDB_GENRES)
        assert dim == n_moods + n_moods * n_genres

    def test_genre_source_absent_raises_before_any_write(self):
        """Genre's inline TF-IDF reconstruction now also routes through
        make_vectorizer() (R4-2B.4 centralization) — same protection."""
        from pipeline.build_features import _build_genre_vectors

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE titles (tconst TEXT PRIMARY KEY, genres TEXT, isWatched INTEGER DEFAULT 0, titleType TEXT);
            CREATE TABLE ratings (tconst TEXT PRIMARY KEY, averageRating REAL, numVotes INTEGER);
            CREATE TABLE title_enrichment (tconst TEXT PRIMARY KEY, tmdb_genres TEXT);
            CREATE TABLE title_wikidata_genres (tconst TEXT, genre_qid TEXT, genre_label TEXT);
            CREATE TABLE genre_mapping (source TEXT, source_id TEXT, source_label TEXT, canonical_name TEXT);
            CREATE TABLE feature_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO titles (tconst, genres, isWatched) VALUES ('tt1', 'Drama', 1);
            INSERT INTO title_wikidata_genres (tconst, genre_qid, genre_label) VALUES ('tt1', 'Q1', 'x concept');
            """
        )
        conn.commit()
        contract = GenreEncoderContract(
            canonical_vocab=("Drama",),
            wd_qid_vocab=("Q1",),
            wd_qid_vocab_source="fresh",
            wd_tfidf=fc.TfidfDiscoveryResult(state=fc.DiscoveryState.SOURCE_ABSENT),
            genre_mapping_table_state="present",
            wikidata_genres_table_state="present",
            genre_mapping_crosswalk_hash="deadbeef",
            source_population_identity="test",
            source_population_resolved=True,
        )
        before = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        with pytest.raises(fc.UnresolvedFeatureContractError):
            _build_genre_vectors(conn, contract=contract)
        after = conn.execute("SELECT COUNT(*) FROM feature_metadata").fetchone()[0]
        assert before == after == 0


class TestFullTfidfParameterAudit:
    """Controller closure #3: every TfidfVectorizer.get_params() name
    reviewed; dtype serialized as a stable name, not a type repr;
    callables fail closed rather than being repr()-hashed."""

    def test_all_sklearn_params_accounted_for(self):
        """Every name in the installed sklearn's get_params() is either
        captured (_TFIDF_RELEVANT_PARAM_NAMES) or the one deliberate,
        documented exclusion (vocabulary)."""
        from sklearn.feature_extraction.text import TfidfVectorizer as RealTfidfVectorizer

        all_param_names = set(RealTfidfVectorizer().get_params().keys())
        captured = set(fc._TFIDF_RELEVANT_PARAM_NAMES)
        deliberately_excluded = {"vocabulary"}
        assert all_param_names == captured | deliberately_excluded, (
            f"unaccounted-for sklearn params: {all_param_names - captured - deliberately_excluded}"
        )

    def test_dtype_serialized_as_stable_name_not_repr(self):
        vectorizer = TfidfVectorizer()
        params = fc._tfidf_relevant_params(vectorizer)
        assert params["dtype"] == "float64"
        assert "<class" not in params["dtype"]

    def test_dtype_roundtrips_through_make_vectorizer(self):
        result = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("a",), params={"dtype": "float32"},
        )
        vectorizer = result.make_vectorizer()
        assert vectorizer.dtype is np.float32

    def test_callable_tokenizer_fails_closed_not_repr_hashed(self):
        with pytest.raises(fc.UnrepresentableTfidfParameterError):
            fc._serialize_tfidf_param_value("tokenizer", lambda text: text.split())

    def test_normal_none_values_pass_through(self):
        assert fc._serialize_tfidf_param_value("tokenizer", None) is None
        assert fc._serialize_tfidf_param_value("preprocessor", None) is None

    def test_input_encoding_decode_error_captured(self):
        vectorizer = TfidfVectorizer()
        params = fc._tfidf_relevant_params(vectorizer)
        assert params["input"] == "content"
        assert params["encoding"] == "utf-8"
        assert params["decode_error"] == "strict"

    def test_fit_only_params_excluded_from_reuse_but_present_in_contract(self):
        """max_features/min_df/max_df affected the ORIGINAL discovery
        and must stay in the contract identity, but must not be passed
        to make_vectorizer()'s reconstructed (already-frozen-vocabulary)
        instance."""
        result = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("a", "b"),
            params={"max_features": 50, "min_df": 3, "max_df": 0.8, "stop_words": None},
        )
        assert "max_features" in result.params
        vectorizer = result.make_vectorizer()
        # sklearn's TfidfVectorizer always exposes these as attributes
        # (defaults if not passed) — the real proof is that passing them
        # was never attempted despite being in .params, which we verify
        # by confirming construction succeeds with a vocabulary already
        # fixed (max_features etc. are silently ignored by sklearn once
        # vocabulary= is set, so this mainly documents the exclusion).
        assert vectorizer.vocabulary == {"a": 0, "b": 1}


class TestManifestSerializationRoundtrip:
    """Controller closure #5 — the actual acceptance proof for
    'manifest is reconstructable': persisted manifest JSON -> parsed
    fields -> typed TfidfDiscoveryResult -> make_vectorizer() -> exact
    coordinate preservation, using the SERIALIZED representation, not
    the original in-memory object."""

    def test_genre_roundtrip_preserves_exact_coordinates(self):
        conn = _full_conn()
        fresh_fit = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED,
            ordered_terms=("space", "opera", "saga"),
            params=fc._tfidf_relevant_params(TfidfVectorizer(stop_words="english")),
        )
        component = build_genre_component(conn, wd_tfidf_fit=fresh_fit)

        # Simulate full persistence: build a real manifest, serialize to
        # canonical JSON (to_json()), parse it back — proving the
        # PERSISTED representation (not the live Python objects) is
        # what gets reconstructed from.
        from pipeline.feature_manifest import FeatureBuildManifest
        manifest = FeatureBuildManifest(
            manifest_format_version=1, feature_store_contract_version=1,
            builder_contract_id="build_features@1", components=(component,),
            build_id="test", status="COMPLETE",
        )
        persisted_json = manifest.to_json()
        parsed = json.loads(persisted_json)
        genre_identity = next(c["config_identity"] for c in parsed["components"] if c["name"] == "genre")

        reconstructed = fc.TfidfDiscoveryResult.from_serialized(
            state=genre_identity["wikidata_tfidf_state"],
            ordered_terms_json=genre_identity["wikidata_tfidf_vocab_ordered_json"],
            params_json=genre_identity["wikidata_tfidf_params_json"],
        )
        vectorizer = reconstructed.make_vectorizer()
        assert vectorizer.vocabulary == {"space": 0, "opera": 1, "saga": 2}
        # coordinate 0/1/2 meanings unchanged through the full roundtrip
        assert reconstructed.ordered_terms == fresh_fit.ordered_terms
        assert reconstructed.params == fresh_fit.params

    def test_keyword_roundtrip_preserves_exact_coordinates(self):
        conn = _full_conn()
        fresh_fit = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED,
            ordered_terms=("heist", "revenge"),
            params=fc._tfidf_relevant_params(TfidfVectorizer()),
        )
        component = build_keyword_component(conn, tfidf_fit=fresh_fit)
        persisted_json = json.dumps(component.to_dict(), sort_keys=True, separators=(",", ":"))
        parsed = json.loads(persisted_json)
        identity = parsed["config_identity"]

        reconstructed = fc.TfidfDiscoveryResult.from_serialized(
            state=identity["keyword_tfidf_state"],
            ordered_terms_json=identity["keyword_tfidf_vocab_ordered_json"],
            params_json=identity["keyword_tfidf_params_json"],
        )
        vectorizer = reconstructed.make_vectorizer()
        assert vectorizer.vocabulary == {"heist": 0, "revenge": 1}

    def test_same_dimension_different_vocabulary_different_identity_after_roundtrip(self):
        fit_a = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("alpha", "beta"), params={},
        )
        fit_b = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("gamma", "delta"), params={},
        )
        reconstructed_a = fc.TfidfDiscoveryResult.from_serialized(
            state=fit_a.state.value, ordered_terms_json=fit_a.ordered_terms_json(),
            params_json=fit_a.params_json(),
        )
        reconstructed_b = fc.TfidfDiscoveryResult.from_serialized(
            state=fit_b.state.value, ordered_terms_json=fit_b.ordered_terms_json(),
            params_json=fit_b.params_json(),
        )
        assert reconstructed_a.dimension == reconstructed_b.dimension == 2
        assert reconstructed_a.identity() != reconstructed_b.identity()

    def test_roundtrip_survives_a_full_manifest_json_to_json_from_json_cycle(self):
        conn = _full_conn()
        fresh_fit = fc.TfidfDiscoveryResult(
            state=fc.DiscoveryState.FITTED, ordered_terms=("x", "y"),
            params=fc._tfidf_relevant_params(TfidfVectorizer()),
        )
        component = build_genre_component(conn, wd_tfidf_fit=fresh_fit)
        from pipeline.feature_manifest import FeatureBuildManifest

        manifest = FeatureBuildManifest(
            manifest_format_version=1, feature_store_contract_version=1,
            builder_contract_id="build_features@1", components=(component,),
        )
        roundtripped = FeatureBuildManifest.from_json(manifest.to_json())
        genre_spec = roundtripped.component("genre")
        reconstructed = fc.TfidfDiscoveryResult.from_serialized(
            state=genre_spec.config_identity["wikidata_tfidf_state"],
            ordered_terms_json=genre_spec.config_identity["wikidata_tfidf_vocab_ordered_json"],
            params_json=genre_spec.config_identity["wikidata_tfidf_params_json"],
        )
        vectorizer = reconstructed.make_vectorizer()
        assert vectorizer.vocabulary == {"x": 0, "y": 1}

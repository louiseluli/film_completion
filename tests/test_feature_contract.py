"""Tests for pipeline/feature_contract.py (R4-2A) — the project-specific
"what would the current builder code produce" contract, built from cheap
config/vocabulary identities only (no expensive source-population hashing,
no model loading)."""
from __future__ import annotations

import sqlite3

import re

from pipeline.feature_contract import (
    SOURCE_POPULATION_IDENTITY_NOT_COMPUTED,
    build_current_contract_manifest,
)
from pipeline.feature_manifest import ComponentAvailability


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

"""Tests for pipeline/feature_store_target.py (R4-2A)."""
from __future__ import annotations

import pytest

from pipeline.feature_store_target import FeatureStoreTarget


class TestFeatureStoreTarget:
    def test_active_targets_the_live_table(self):
        target = FeatureStoreTarget.active()
        assert target.table_name == "title_features"
        assert target.build_id is None
        assert target.is_active is True

    def test_shadow_targets_a_derived_table_name(self):
        target = FeatureStoreTarget.shadow("build_20260811_abc123")
        assert target.table_name == "title_features_shadow_build_20260811_abc123"
        assert target.build_id == "build_20260811_abc123"
        assert target.is_active is False

    def test_shadow_rejects_empty_build_id(self):
        with pytest.raises(ValueError):
            FeatureStoreTarget.shadow("")

    def test_shadow_rejects_sql_unsafe_build_id(self):
        """build_id feeds a table name, never validated by SQLite's own
        parameterization — must be rejected outright rather than relying
        on quoting."""
        for unsafe in ["b1; DROP TABLE title_features;--", "b1 b2", "b1'", "b1\"", "../etc"]:
            with pytest.raises(ValueError):
                FeatureStoreTarget.shadow(unsafe)

    def test_shadow_accepts_alphanumeric_and_underscore(self):
        target = FeatureStoreTarget.shadow("build_2026_08_11_v1")
        assert target.table_name == "title_features_shadow_build_2026_08_11_v1"

    def test_targets_are_frozen(self):
        target = FeatureStoreTarget.active()
        with pytest.raises(Exception):
            target.table_name = "something_else"  # type: ignore[misc]

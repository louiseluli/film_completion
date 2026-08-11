"""
pipeline/feature_store_target.py — a narrow seam so a future shadow build
(R4-2C) can write feature vectors into a non-active table without every
encoder function in build_features.py needing to know about shadow
builds individually.

R4-2A scope: this is the minimum safe interface, not a full rewrite of
build_features.py's SQL. No encoder currently routes through this — they
still write `title_features` directly via `build_all_features()`, which
is fine because that function is now gated (feature_manifest.py) and
never reaches a live production store today. What remains for R4-2C:
thread a `FeatureStoreTarget` through `build_all_features()` and each
`_build_*_vectors` writer's final INSERT, replacing the hardcoded
`title_features` table name with `target.table_name`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_SAFE_BUILD_ID_RE = re.compile(r"^[a-zA-Z0-9_]+$")


@dataclass(frozen=True)
class FeatureStoreTarget:
    """Which physical table a feature write should go to.

    `table_name` is never accepted as arbitrary caller-supplied SQL — for
    the `shadow()` constructor it is always derived from a validated
    `build_id` (alphanumeric/underscore only), never interpolated from
    unvalidated input, to keep any future dynamic-table-name SQL free of
    injection risk.
    """

    table_name: str
    build_id: str | None

    @classmethod
    def active(cls) -> "FeatureStoreTarget":
        """The live, product-facing table. R4-2A's gate ensures nothing
        writes here unless the active store's manifest is COMPLETE and
        fingerprint-matches the requested build."""
        return cls(table_name="title_features", build_id=None)

    @classmethod
    def shadow(cls, build_id: str) -> "FeatureStoreTarget":
        """A non-active table for a specific build attempt. Building into
        this target must never affect `title_features` reads — that is
        the whole point of a shadow build (R4-2C implements the actual
        build; this just names where it would go)."""
        if not build_id or not _SAFE_BUILD_ID_RE.match(build_id):
            raise ValueError(
                f"build_id must be non-empty alphanumeric/underscore, got {build_id!r}"
            )
        return cls(table_name=f"title_features_shadow_{build_id}", build_id=build_id)

    @property
    def is_active(self) -> bool:
        return self.build_id is None

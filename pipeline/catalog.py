"""
pipeline/catalog.py — the full Film Completion movie-enrichment universe.

Deliberately separate from `pipeline.semantic_enrich`'s `SemanticTarget`/
`TargetSnapshot`: those describe the *recommendation-reachable* subset
(currently 47,623 titles — the union of each watched anchor's top-10,000
genre-overlapping candidates), a deliberately narrow slice that exists to
bootstrap the current recommender quickly. `MovieCatalog`/`CatalogSnapshot`
describe the complete `movie` + `tvMovie` population (currently 892,060
titles) that Film Completion intends to eventually fully enrich —
independent of rating, vote count, genre overlap, watched-anchor status,
or recommendation reachability. A title belongs to the catalog because of
its `titleType`, and for no other reason.

Never import `pipeline.semantic_enrich`'s `TargetSnapshot` here, and never
import this module's `CatalogSnapshot` there — the two identities must
never be interchangeable, by construction, not just by convention.
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass

FILM_TITLE_TYPES = ("movie", "tvMovie")


class CatalogIdentityMismatchError(Exception):
    """Raised by `verify_catalog_identity` when a live-discovered catalog
    doesn't match the expected snapshot — fail closed before any planned
    network access, same discipline as TargetIdentityMismatchError."""


class UnknownCatalogSnapshotError(Exception):
    """Raised by `get_catalog_snapshot` for a version id not present in
    `CATALOG_SNAPSHOT_HISTORY`."""


@dataclass(frozen=True)
class MovieCatalog:
    """The live, freshly-discovered full movie+tvMovie population."""

    tconsts: tuple[str, ...]
    count: int
    movie_count: int
    tvmovie_count: int
    sha256: str

    def matches(self, snapshot: "CatalogSnapshot") -> bool:
        return (
            self.count == snapshot.count
            and self.movie_count == snapshot.movie_count
            and self.tvmovie_count == snapshot.tvmovie_count
            and self.sha256 == snapshot.sha256
        )


@dataclass(frozen=True)
class CatalogSnapshot:
    """An execution-job identity for a full-catalog enrichment
    generation — same conceptual role as `TargetSnapshot`, but for the
    unfiltered movie+tvMovie population, not the recommendation-reachable
    subset. Cutting a new one is always a deliberate append to
    `CATALOG_SNAPSHOT_HISTORY`, never a mutation of an existing entry."""

    version: str
    count: int
    movie_count: int
    tvmovie_count: int
    sha256: str
    title_types: tuple[str, ...]


# Append-only. No snapshot is hardcoded/registered here yet — the exact
# production count (892,060 as of this batch's investigation) is
# reporting evidence, not a frozen authorization boundary the way
# FROZEN_TARGET_* was for the recommendation target. A future,
# separately-authorized production execution batch computes the live
# catalog via `discover_full_movie_catalog()` and registers the first
# real entry via `register_catalog_snapshot()` below — never hand-typed.
CATALOG_SNAPSHOT_HISTORY: tuple[CatalogSnapshot, ...] = ()


def discover_full_movie_catalog(conn: sqlite3.Connection) -> MovieCatalog:
    """Deterministic, read-only discovery of the complete movie+tvMovie
    population. Intentionally reads ONLY `titles.tconst`/`titles.titleType`
    — never joins against `ratings`, `title_genres`, `title_features`, or
    checks `isWatched`. Membership must never depend on any of those; see
    `tests/test_catalog.py::TestFullMovieCatalogMembership` for the
    regression proof (a fixture with every combination of watched/rating/
    votes/genre-presence, asserting none of it changes membership)."""
    rows = conn.execute(
        "SELECT tconst, titleType FROM titles WHERE titleType IN (?, ?) ORDER BY tconst ASC",
        FILM_TITLE_TYPES,
    ).fetchall()
    tconsts = tuple(r[0] for r in rows)
    movie_count = sum(1 for r in rows if r[1] == "movie")
    tvmovie_count = sum(1 for r in rows if r[1] == "tvMovie")
    sha256 = hashlib.sha256("\n".join(tconsts).encode()).hexdigest()
    return MovieCatalog(
        tconsts=tconsts, count=len(tconsts),
        movie_count=movie_count, tvmovie_count=tvmovie_count, sha256=sha256,
    )


def build_catalog_snapshot(catalog: MovieCatalog, version: str) -> CatalogSnapshot:
    """Construct a new (not-yet-registered) CatalogSnapshot from a live
    discovery — the only correct way to produce one; never hand-write
    the count/sha256 fields."""
    return CatalogSnapshot(
        version=version, count=catalog.count, movie_count=catalog.movie_count,
        tvmovie_count=catalog.tvmovie_count, sha256=catalog.sha256,
        title_types=FILM_TITLE_TYPES,
    )


def get_catalog_snapshot(version: str) -> CatalogSnapshot:
    for snapshot in CATALOG_SNAPSHOT_HISTORY:
        if snapshot.version == version:
            return snapshot
    raise UnknownCatalogSnapshotError(f"unknown catalog snapshot version: {version!r}")


def verify_catalog_identity(catalog: MovieCatalog, snapshot: CatalogSnapshot) -> None:
    """Fail closed: raises CatalogIdentityMismatchError if `catalog`
    doesn't match `snapshot`. Call before any planned bulk network
    access against a specific catalog generation."""
    if not catalog.matches(snapshot):
        raise CatalogIdentityMismatchError(
            f"live catalog (count={catalog.count}, movie={catalog.movie_count}, "
            f"tvMovie={catalog.tvmovie_count}, sha256={catalog.sha256}) does not "
            f"match catalog snapshot {snapshot.version!r} (count={snapshot.count}, "
            f"movie={snapshot.movie_count}, tvMovie={snapshot.tvmovie_count}, "
            f"sha256={snapshot.sha256})"
        )

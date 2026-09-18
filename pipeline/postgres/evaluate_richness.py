"""Redesigned richness gate: separate booleans per readiness dimension
instead of one all-or-nothing AND. The original single gate required
BOTH Wikidata themes and resolved Cinemorgue data, which passed only
521/2,357 (22%) watched titles and systematically favored
heavily-documented and violence/death-themed films. Optional enrichment
(themes, DDD detail, Cinemorgue deaths) must never gate evaluation
readiness -- only genuinely required signals do.

Readiness levels (see the "Correct evaluation readiness levels" table):
  canonical_complete   -- IMDb identity, metadata, genres, ratings, AKAs
  people_complete      -- IMDb principal cast + crew rows exist
  text_ready           -- some plot/synopsis text exists (currently TMDB-only)
  language_country_ready -- language_vector AND country_vector available
  keyword_ready        -- enrichment_keyword_vector available
  provider_states_resolved -- TMDB/DDD/Wikidata/Cinemorgue each resolved
                              to SOME state (matched/no_match/blocked/etc)
                              -- resolution itself is what's required, not
                              a particular outcome
  optional_theme_present, optional_ddd_present, optional_cinemorgue_present
                        -- reported, never gating
  feature_ready         -- core vectors (genre/extended-genre/metadata/quality)
                           generated and every component has a coverage-mask row
  evaluation_ready      -- AND of every REQUIRED boolean above (excludes
                           the three optional_* fields)
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

REQUIRED_COMPONENTS = [
    "imdb_genre_vector", "extended_genre_vector", "theme_vector",
    "imdb_plot_embedding", "tmdb_text_embedding", "omdb_text_embedding",
    "combined_text_embedding", "imdb_keyword_vector", "enrichment_keyword_vector",
    "language_vector", "country_vector", "era_vector", "mood_content_vector",
    "death_content_vector", "quality_vector", "awards_vector", "metadata_vector",
]


@dataclass
class RichnessResult:
    tconst: str
    canonical_complete: bool
    people_complete: bool
    text_ready: bool
    language_country_ready: bool
    keyword_ready: bool
    provider_states_resolved: bool
    optional_theme_present: bool
    optional_ddd_present: bool
    optional_cinemorgue_present: bool
    feature_ready: bool
    evaluation_ready: bool = field(init=False)
    unmet_required: list[str] = field(default_factory=list)

    def __post_init__(self):
        required = {
            "canonical_complete": self.canonical_complete,
            "people_complete": self.people_complete,
            "text_ready": self.text_ready,
            "language_country_ready": self.language_country_ready,
            "keyword_ready": self.keyword_ready,
            "provider_states_resolved": self.provider_states_resolved,
            "feature_ready": self.feature_ready,
        }
        self.unmet_required = [k for k, v in required.items() if not v]
        self.evaluation_ready = not self.unmet_required


def evaluate_title(
    tconst: str, *,
    has_identity: bool, has_full_metadata: bool, has_akas: bool, no_identity_conflict: bool,
    has_principals: bool, has_crew: bool,
    masks: dict[str, bool],
    tmdb_resolved: bool, ddd_resolved: bool, wikidata_resolved: bool, cinemorgue_resolved: bool,
    ddd_matched: bool, cinemorgue_matched: bool,
) -> RichnessResult:
    canonical_complete = has_identity and has_full_metadata and has_akas and no_identity_conflict
    people_complete = has_principals and has_crew
    text_ready = masks.get("tmdb_text_embedding", False)
    language_country_ready = masks.get("language_vector", False) and masks.get("country_vector", False)
    keyword_ready = masks.get("enrichment_keyword_vector", False)
    provider_states_resolved = tmdb_resolved and ddd_resolved and wikidata_resolved and cinemorgue_resolved
    feature_ready = (
        masks.get("imdb_genre_vector", False) and masks.get("extended_genre_vector", False)
        and masks.get("metadata_vector", False) and masks.get("quality_vector", False)
        and len(masks) == len(REQUIRED_COMPONENTS)
    )
    return RichnessResult(
        tconst=tconst,
        canonical_complete=canonical_complete,
        people_complete=people_complete,
        text_ready=text_ready,
        language_country_ready=language_country_ready,
        keyword_ready=keyword_ready,
        provider_states_resolved=provider_states_resolved,
        optional_theme_present=masks.get("theme_vector", False),
        optional_ddd_present=ddd_matched,
        optional_cinemorgue_present=cinemorgue_matched,
        feature_ready=feature_ready,
    )


def coverage_breakdown(results: list[RichnessResult], attribute_by_tconst: dict[str, str]) -> dict:
    """Groups evaluation_ready pass/fail counts by an arbitrary
    attribute (genre, decade, language, country, title_type, ...) to
    surface systematic exclusion -- e.g. "every 1950s title fails" or
    "no French-language title passes"."""
    counts = defaultdict(lambda: {"pass": 0, "fail": 0})
    for r in results:
        attr = attribute_by_tconst.get(r.tconst, "unknown")
        counts[attr]["pass" if r.evaluation_ready else "fail"] += 1
    return dict(counts)

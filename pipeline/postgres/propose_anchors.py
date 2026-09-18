"""Redesigned anchor-packet proposer, replacing the original
diversity-greedy-only prototype (which was seeded by vote count and
optimized pure novelty -- it would never surface a low-rated or
niche-but-important title on its own, and could not "balance across
positive and negative personal ratings" because it never looked at
personal ratings at all).

Selection has two stages:
  1. Mandatory: every evaluation_ready title with a recorded personal
     rating is included first (bounded by MANDATORY_CAP) -- this is
     the only way to guarantee the packet actually reflects Louise's
     own taste signal rather than just what's well-documented publicly.
  2. Quota-filled: the remaining slots are allocated across explicit
     mainstream/mid/obscure popularity tiers (by vote-count percentile
     WITHIN the evaluation_ready pool, not the whole catalog) so the
     packet cannot collapse into "whatever has the most IMDb votes" --
     a well-known failure mode of pure novelty-greedy selection, which
     tends to seed from the most popular candidate and drift only
     slightly from there.

Within each tier, candidates are picked greedily by NOVELTY across
genre/language/country/director/lead-actor/decade/taste-profile
coverage (same idea as the original selector, kept because it *did*
correctly diversify along those axes -- only the missing rating-based
and tier-based balancing needed fixing, not the novelty mechanism
itself).
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field


@dataclass
class AnchorCandidate:
    tconst: str
    genres: frozenset[str] = frozenset()
    language: str | None = None
    country: str | None = None
    directors: frozenset[str] = frozenset()
    lead_actors: frozenset[str] = frozenset()
    decade: int | None = None
    taste_profiles: frozenset[int] = frozenset()
    vote_count: int = 0
    personal_rating: int | None = None


def assign_mainstream_tier(vote_counts: list[int], value: int) -> str:
    """Tiers by percentile WITHIN the given vote_counts population
    (should be the evaluation_ready pool, not the full catalog) --
    bottom third 'obscure', middle third 'mid', top third 'mainstream'."""
    if not vote_counts:
        return "mid"
    sorted_counts = sorted(vote_counts)
    rank = bisect.bisect_left(sorted_counts, value) / len(sorted_counts)
    if rank < 1 / 3:
        return "obscure"
    if rank < 2 / 3:
        return "mid"
    return "mainstream"


@dataclass
class NoveltyState:
    genres: set = field(default_factory=set)
    languages: set = field(default_factory=set)
    countries: set = field(default_factory=set)
    directors: set = field(default_factory=set)
    actors: set = field(default_factory=set)
    decades: set = field(default_factory=set)
    taste_profiles: set = field(default_factory=set)

    def score(self, c: AnchorCandidate) -> int:
        score = len(c.genres - self.genres)
        if c.language and c.language not in self.languages:
            score += 2
        if c.country and c.country not in self.countries:
            score += 2
        if c.directors and not (c.directors & self.directors):
            score += 2
        if c.lead_actors and not (c.lead_actors & self.actors):
            score += 1
        if c.decade is not None and c.decade not in self.decades:
            score += 1
        if c.taste_profiles and not (c.taste_profiles & self.taste_profiles):
            score += 1
        return score

    def update(self, c: AnchorCandidate) -> None:
        self.genres |= c.genres
        if c.language:
            self.languages.add(c.language)
        if c.country:
            self.countries.add(c.country)
        self.directors |= c.directors
        self.actors |= c.lead_actors
        if c.decade is not None:
            self.decades.add(c.decade)
        self.taste_profiles |= c.taste_profiles


def select_mandatory_titles(candidates: list[AnchorCandidate], cap: int) -> list[AnchorCandidate]:
    """Every candidate with a personal rating, most novel-to-include
    first (by taking them in the order given -- callers should sort by
    whatever tie-break they want, e.g. rating extremity), up to `cap`."""
    rated = [c for c in candidates if c.personal_rating is not None]
    return rated[:cap]


def greedy_fill_tier(
    candidates: list[AnchorCandidate], state: NoveltyState, n: int,
) -> list[AnchorCandidate]:
    """Greedily picks up to n candidates from this tier maximizing
    novelty against the running `state` (mutated in place as picks are made)."""
    pool = list(candidates)
    picked = []
    for _ in range(n):
        if not pool:
            break
        best = max(pool, key=state.score)
        picked.append(best)
        state.update(best)
        pool.remove(best)
    return picked


def propose_balanced_anchors(
    candidates: list[AnchorCandidate], *, target: int = 24, mandatory_cap: int = 8,
    tier_quota: dict[str, float] | None = None,
) -> list[AnchorCandidate]:
    """Main entry: mandatory rated titles first, then quota-balanced
    across mainstream/mid/obscure tiers, novelty-greedy within each
    tier. `tier_quota` fractions default to an even split across the
    three tiers for whatever slots remain after mandatory picks."""
    tier_quota = tier_quota or {"mainstream": 1 / 3, "mid": 1 / 3, "obscure": 1 / 3}
    vote_counts = [c.vote_count for c in candidates]

    mandatory = select_mandatory_titles(candidates, mandatory_cap)
    mandatory_ids = {c.tconst for c in mandatory}
    state = NoveltyState()
    for c in mandatory:
        state.update(c)

    remaining_slots = max(0, target - len(mandatory))
    tiers: dict[str, list[AnchorCandidate]] = {"mainstream": [], "mid": [], "obscure": []}
    for c in candidates:
        if c.tconst in mandatory_ids:
            continue
        tiers[assign_mainstream_tier(vote_counts, c.vote_count)].append(c)

    selected = list(mandatory)
    slot_alloc = {tier: round(remaining_slots * frac) for tier, frac in tier_quota.items()}
    # rounding can over/under-shoot target by a slot or two -- correct
    # by trimming/padding the largest tier's allocation.
    diff = remaining_slots - sum(slot_alloc.values())
    if diff != 0:
        largest = max(slot_alloc, key=lambda t: len(tiers[t]))
        slot_alloc[largest] += diff

    for tier, n in slot_alloc.items():
        picked = greedy_fill_tier(tiers[tier], state, n)
        selected.extend(picked)

    # if any tier came up short (not enough candidates), backfill from
    # whichever tier has the most remaining candidates.
    shortfall = target - len(selected)
    if shortfall > 0:
        already = {c.tconst for c in selected}
        leftover = [c for tier in tiers.values() for c in tier if c.tconst not in already]
        selected.extend(greedy_fill_tier(leftover, state, shortfall))

    return selected[:target]

"""Recommendation presets: 6 weight configurations for the 9-scorer system.

Each preset maps scorer names to weights summing to ~1.0.
"""
from __future__ import annotations

import copy
import logging

log = logging.getLogger(__name__)

PRESETS: dict[str, dict] = {
    "default": {
        "description": "Balanced mix of all signals",
        "weights": {
            "genre": 0.20,
            "keyword": 0.15,
            "text": 0.15,
            "metadata": 0.10,
            "person": 0.10,
            "mood": 0.10,
            "quality": 0.05,
            "nn": 0.05,
            "watch2vec": 0.10,
        },
    },
    "vibe_match": {
        "description": "Prioritize mood and atmosphere over plot details",
        "weights": {
            "genre": 0.10,
            "keyword": 0.05,
            "text": 0.10,
            "metadata": 0.05,
            "person": 0.05,
            "mood": 0.35,
            "quality": 0.05,
            "nn": 0.10,
            "watch2vec": 0.15,
        },
    },
    "hidden_gem": {
        "description": "Find less-known films with similar DNA",
        "weights": {
            "genre": 0.15,
            "keyword": 0.20,
            "text": 0.20,
            "metadata": 0.05,
            "person": 0.05,
            "mood": 0.15,
            "quality": 0.00,
            "nn": 0.10,
            "watch2vec": 0.10,
        },
    },
    "award_circuit": {
        "description": "Focus on critically acclaimed and award-winning films",
        "weights": {
            "genre": 0.10,
            "keyword": 0.05,
            "text": 0.10,
            "metadata": 0.05,
            "person": 0.10,
            "mood": 0.10,
            "quality": 0.40,
            "nn": 0.05,
            "watch2vec": 0.05,
        },
    },
    "same_director": {
        "description": "Weight heavily toward shared cast and crew",
        "weights": {
            "genre": 0.10,
            "keyword": 0.05,
            "text": 0.05,
            "metadata": 0.05,
            "person": 0.45,
            "mood": 0.05,
            "quality": 0.10,
            "nn": 0.05,
            "watch2vec": 0.10,
        },
    },
    "genre_deep_dive": {
        "description": "Explore deeply within the same genre and keywords",
        "weights": {
            "genre": 0.35,
            "keyword": 0.25,
            "text": 0.10,
            "metadata": 0.05,
            "person": 0.05,
            "mood": 0.05,
            "quality": 0.05,
            "nn": 0.05,
            "watch2vec": 0.05,
        },
    },
}


def get_preset(name: str) -> dict[str, float]:
    """Get a copy of preset weights by name, falls back to 'default'."""
    preset = PRESETS.get(name, PRESETS["default"])
    return copy.deepcopy(preset["weights"])


def get_preset_info(name: str) -> dict:
    """Get full preset info (description + weights) by name."""
    preset = PRESETS.get(name, PRESETS["default"])
    return copy.deepcopy(preset)


def validate_preset(weights: dict[str, float]) -> dict[str, float]:
    """Validate and normalize custom weights.

    - Clips negative values to 0
    - Renormalizes so weights sum to 1.0
    - Unknown scorer names are silently dropped
    """
    from scorers import ScorerRegistry

    registry = ScorerRegistry()
    valid_names = set(registry.scorer_names)

    cleaned: dict[str, float] = {}
    for name, w in weights.items():
        if name in valid_names and w > 0:
            cleaned[name] = float(w)

    if not cleaned:
        return get_preset("default")

    total = sum(cleaned.values())
    if total > 0:
        cleaned = {k: v / total for k, v in cleaned.items()}

    return cleaned


def list_presets() -> dict[str, dict]:
    """Return all presets with descriptions and weights."""
    return copy.deepcopy(PRESETS)

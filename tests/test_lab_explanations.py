"""Regression tests for the R4-2C.2A.1 controller finding: the Lab
"Top Reasons" explanation copy claimed watch2vec/nn represent
"viewing-pattern"/"structural" behavioral signals. Per
docs/CONTROLLER_HANDOFF.md §8 P0.D/P0.E, neither is a learned
watch-behavior model — watch2vec is deterministic genre co-occurrence +
TruncatedSVD, and nn_embedding is an autoencoder over genre+keyword+
metadata. Neither is trained on chronological watch history.
"""
from __future__ import annotations

from pipeline.feature_lab import _COMPONENT_LABELS, _top_reasons

_FORBIDDEN_TERMS = (
    "viewing history", "viewing pattern", "viewing-pattern",
    "watch behavior", "watch behaviour", "behavioral", "behavioural",
    "taste embedding",
)


def _assert_no_forbidden_terms(label: str) -> None:
    lowered = label.lower()
    for term in _FORBIDDEN_TERMS:
        assert term not in lowered, f"label {label!r} contains forbidden term {term!r}"


def test_no_component_label_uses_forbidden_behavioral_language():
    for name, label in _COMPONENT_LABELS.items():
        _assert_no_forbidden_terms(label)


def test_watch2vec_label_is_accurate_and_distinct():
    assert _COMPONENT_LABELS["watch2vec"] == "Similar genre-co-occurrence representation"
    _assert_no_forbidden_terms(_COMPONENT_LABELS["watch2vec"])


def test_nn_label_is_accurate_and_distinct():
    assert _COMPONENT_LABELS["nn"] == "Similar autoencoder representation"
    _assert_no_forbidden_terms(_COMPONENT_LABELS["nn"])


def test_nn_and_watch2vec_labels_are_not_conflated():
    """The exact bug class the controller flagged twice now (once as a
    display collision, once as a semantic one): nn and watch2vec must
    never share a label."""
    assert _COMPONENT_LABELS["nn"] != _COMPONENT_LABELS["watch2vec"]


def test_core_component_labels_unchanged():
    assert _COMPONENT_LABELS["genre"] == "Similar genres"
    assert _COMPONENT_LABELS["keyword"] == "Similar keywords"
    assert _COMPONENT_LABELS["text"] == "Strong text similarity"
    assert _COMPONENT_LABELS["metadata"] == "Similar metadata"
    assert _COMPONENT_LABELS["mood"] == "Similar mood and tone"
    assert _COMPONENT_LABELS["quality"] == "Comparable quality signals"
    assert _COMPONENT_LABELS["person"] == "Shared people signal"


def test_top_reasons_maps_by_explicit_key_not_position():
    """§8: the mapping must be explicit-by-key, never inferred from
    array position/rank. Feed watch2vec and nn breakdown entries in a
    scrambled, non-alphabetical, non-weight order and confirm each
    still resolves to its OWN correct label regardless of position."""
    breakdown = [
        {"name": "quality", "available": True, "countedInScore": True, "similarity": 0.9, "contribution": 0.05},
        {"name": "nn", "available": True, "countedInScore": True, "similarity": 0.8, "contribution": 0.04},
        {"name": "genre", "available": True, "countedInScore": True, "similarity": 0.95, "contribution": 0.2},
        {"name": "watch2vec", "available": True, "countedInScore": True, "similarity": 0.7, "contribution": 0.09},
    ]
    reasons = _top_reasons(breakdown, limit=4)
    assert "Similar autoencoder representation" in reasons
    assert "Similar genre-co-occurrence representation" in reasons
    assert "Similar structural embedding" not in reasons
    assert "Similar viewing-pattern embedding" not in reasons
    for reason in reasons:
        _assert_no_forbidden_terms(reason)


def test_top_reasons_excludes_unavailable_components():
    breakdown = [
        {"name": "watch2vec", "available": False, "reason": "unavailable_for_build",
         "similarity": None, "weight": 0.1, "countedInScore": False},
        {"name": "genre", "available": True, "countedInScore": True, "similarity": 0.9, "contribution": 0.2},
    ]
    reasons = _top_reasons(breakdown, limit=4)
    assert "Similar genre-co-occurrence representation" not in reasons
    assert "Similar genres" in reasons

"""Regression test for the R4-2C.2A browser-QA finding: the Lab page's
component-label mapping (`frontend/src/components/LabFeatures.jsx`,
`COMPONENT_LABELS`) once mapped the NN/Autoencoder scorer key ("nn") to
the string "Watch2Vec" — so the ranking-preview component breakdown
rendered "Watch2Vec" twice, one of them actually representing the
NN/Autoencoder component.

There is no frontend test runner in this repo (confirmed during
R4-2C.2A architecture mapping: no Jest/RTL/Playwright config, no
`test`/`lint` npm scripts) — per the order's own instruction, this
doesn't introduce one just for a label dictionary. Instead this parses
the actual `COMPONENT_LABELS` object literal out of the live JSX
source and asserts the label invariant directly, so a future edit that
reintroduces the collision fails this test.
"""
from __future__ import annotations

import re
from pathlib import Path

_LAB_JSX_PATH = Path(__file__).resolve().parent.parent / "frontend/src/components/LabFeatures.jsx"


def _parse_component_labels() -> dict[str, str]:
    source = _LAB_JSX_PATH.read_text()
    match = re.search(r"const COMPONENT_LABELS = \{(.*?)\};", source, re.DOTALL)
    assert match, "COMPONENT_LABELS object literal not found in LabFeatures.jsx"
    body = match.group(1)
    pairs = re.findall(r'(\w+):\s*"([^"]+)"', body)
    assert pairs, "no key: \"label\" pairs parsed from COMPONENT_LABELS"
    return dict(pairs)


def test_component_labels_file_exists():
    assert _LAB_JSX_PATH.exists()


def test_nn_and_watch2vec_are_never_the_same_label():
    """The exact R4-2C.2A regression: the scorer-registry key "nn"
    (NN/Autoencoder — see scorers.NNScorer) must never share a label
    with "watch2vec"."""
    labels = _parse_component_labels()
    assert "nn" in labels
    assert "watch2vec" in labels
    assert labels["nn"] != labels["watch2vec"], (
        f"COMPONENT_LABELS['nn'] ({labels['nn']!r}) collides with "
        f"COMPONENT_LABELS['watch2vec'] ({labels['watch2vec']!r}) — "
        f"this is the duplicate 'Watch2Vec' display bug"
    )


def test_nn_and_nn_embedding_share_the_same_label():
    """Two distinct key vocabularies name the same underlying
    component: the ranking breakdown uses the scorer registry's "nn"
    (see scorers.NNScorer), while the component-diagnostics/health-
    matrix API uses the manifest/legacy key "nn_embedding" (see
    pipeline.feature_lab._COMPONENT_TABLE). Both must resolve to the
    same human label so the same component never appears under two
    different names in different parts of the page."""
    labels = _parse_component_labels()
    assert "nn_embedding" in labels
    assert labels["nn"] == labels["nn_embedding"]


def test_every_scorer_and_manifest_component_key_has_a_distinct_label():
    """No two DIFFERENT underlying components may ever collide onto the
    same displayed label (the general form of the bug class found live
    by the controller) — except the intentional nn/nn_embedding alias
    covered by the test above."""
    labels = _parse_component_labels()
    alias_groups = [frozenset({"nn", "nn_embedding"})]

    def canonical(key: str) -> str:
        for group in alias_groups:
            if key in group:
                return next(iter(sorted(group)))
        return key

    label_to_canonical_keys: dict[str, set[str]] = {}
    for key, label in labels.items():
        label_to_canonical_keys.setdefault(label, set()).add(canonical(key))

    for label, canonical_keys in label_to_canonical_keys.items():
        assert len(canonical_keys) == 1, (
            f"label {label!r} is shared by distinct components {canonical_keys!r} "
            f"— each real component must have its own label"
        )

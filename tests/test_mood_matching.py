"""Tests for _mood_keyword_matches (pipeline/build_features.py mood vector builder).

Regression coverage for: mood keyword matching used plain substring
containment (`keyword in text`), which accepted any coincidental
occurrence. Confirmed live against the real DDD trigger topic list and
real TMDB keywords:

  - "wit" (funny) matched inside "without"/"with", misclassifying
    "Does someone leave without saying goodbye" and "Is someone abused
    with a belt" and "Is someone watched without knowing" as funny.
  - "love" (romantic) matched inside "black gloves".
  - "tension" (tense) matched inside "extension ladder".

Fixed by requiring a leading word boundary plus only a whitelisted
inflectional suffix, which still correctly matches genuine inflected
forms (deaths, murderer, hopeful, demonic, morality, ...).
"""

from __future__ import annotations

import pipeline.build_features as build_features

matches = build_features._mood_keyword_matches


class TestMoodKeywordFalsePositives:
    def test_wit_does_not_match_without(self):
        assert matches("wit", "does someone leave without saying goodbye") is False

    def test_wit_does_not_match_with(self):
        assert matches("wit", "is someone abused with a belt") is False

    def test_wit_does_not_match_witness(self):
        assert matches("wit", "search for witnesses") is False

    def test_wit_does_not_match_switch(self):
        assert matches("wit", "body switch") is False

    def test_love_does_not_match_gloves(self):
        assert matches("love", "black gloves") is False

    def test_tension_does_not_match_extension(self):
        assert matches("tension", "extension ladder") is False


class TestMoodKeywordLegitimateInflections:
    def test_death_matches_deaths(self):
        assert matches("death", "bloody deaths") is True

    def test_ghost_matches_ghosts(self):
        assert matches("ghost", "ghosts of the past") is True

    def test_murder_matches_murderer(self):
        assert matches("murder", "convicted murderer") is True

    def test_hope_matches_hopeful(self):
        assert matches("hope", "hopeful ending") is True

    def test_demon_matches_demonic(self):
        assert matches("demon", "demonic possession") is True

    def test_exact_word_still_matches(self):
        assert matches("chase", "a thrilling chase") is True

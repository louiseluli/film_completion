"""Regression tests for R4-2C.2B.2B — Lab evaluation correctness + UX
fixes found during Louise's real interactive review:

1. The COMPLETE shadow build was not auto-selected, so a user could
   unknowingly be looking at a legacy-only comparison (Train to
   Busan / Masquerade in Vienna both showed "SHADOW — none").
2. Ranking rows used single-selection expansion (`expandedKey`), so
   opening one row closed whichever other row was already open.
3. Vector diagnostics were hidden by default on the one page that
   exists specifically to show them.
4. Original-language titles were not displayed even though the API
   payload already carried `originalTitle`.

There is no frontend test runner in this repo (see
tests/test_lab_frontend_labels.py's own note) — this parses the live
JSX source directly, same convention.
"""
from __future__ import annotations

import re
from pathlib import Path

_LAB_JSX_PATH = Path(__file__).resolve().parent.parent / "frontend/src/components/LabFeatures.jsx"


def _source() -> str:
    return _LAB_JSX_PATH.read_text()


def test_lab_jsx_exists():
    assert _LAB_JSX_PATH.exists()


# ── Issue A: shadow auto-select ─────────────────────────────────────


class TestShadowAutoSelect:
    def test_autoselect_effect_present(self):
        """An effect must select the first (newest) selectable build
        when status loads and nothing is selected yet."""
        source = _source()
        assert re.search(r"if\s*\(\s*!status\s*\|\|\s*selectedBuildId\s*\)\s*return", source), (
            "expected an early-return guard so auto-select only fires once, "
            "when status first loads and nothing is selected yet"
        )
        assert "setSelectedBuildId(selectable[0].buildId)" in source, (
            "expected the effect to select the first (newest, per "
            "list_shadow_builds' created_at DESC ordering) selectable build"
        )

    def test_autoselect_filters_to_selectable_only(self):
        """Must filter on `b.selectable` (== COMPLETE, per
        pipeline/feature_lab.py) before picking [0] — never blindly pick
        status.builds[0], which could be a FAILED/BUILDING row."""
        source = _source()
        match = re.search(
            r"const selectable = \(status\.builds \|\| \[\]\)\.filter\(b => b\.selectable\);",
            source,
        )
        assert match, "expected auto-select to filter status.builds by b.selectable"

    def test_manual_none_option_still_present(self):
        """The explicit legacy-only option must remain selectable by the
        user even after auto-select has run."""
        assert '<option value="">' in _source()


# ── Issue B: independent multi-row expansion ────────────────────────


class TestMultiExpand:
    def test_expansion_state_is_a_set_not_a_single_key(self):
        source = _source()
        assert "useState(() => new Set())" in source
        assert "const [expandedKeys, setExpandedKeys]" in source
        # The old single-selection state/prop names must be fully gone
        # from actual CODE (not just renamed in one place while a stale
        # usage lingers) — strip `//` comment lines first so this doesn't
        # false-positive on prose that legitimately discusses the old name.
        code_only = "\n".join(
            line for line in source.splitlines() if not line.strip().startswith("//")
        )
        assert not re.search(r"\bexpandedKey\b(?!s)", code_only), (
            "found a leftover singular `expandedKey` reference in code — "
            "expansion state must be entirely Set-based (`expandedKeys`)"
        )
        assert not re.search(r"\bsetExpandedKey\b(?!s)", code_only)

    def test_ranking_row_toggle_does_not_clear_other_keys(self):
        """The toggle must add/delete only its own key from a copy of
        the previous Set — never replace the whole set with a single
        value (which would silently reintroduce the single-expand bug)."""
        source = _source()
        toggle_fn = re.search(r"function toggle\(\)\s*\{(.*?)\n  \}", source, re.DOTALL)
        assert toggle_fn, "expected a toggle() function in RankingRow"
        body = toggle_fn.group(1)
        assert "new Set(prev)" in body
        assert "next.delete(key)" in body
        assert "next.add(key)" in body

    def test_expand_all_and_collapse_all_controls_present(self):
        source = _source()
        assert "Expand all results" in source
        assert "Collapse all results" in source
        assert "allRankingRowKeys(rankingData)" in source

    def test_expand_all_covers_both_current_and_shadow_rows(self):
        source = _source()
        fn = re.search(r"function allRankingRowKeys\(rankingData\)\s*\{(.*?)\n\}", source, re.DOTALL)
        assert fn, "expected an allRankingRowKeys helper"
        body = fn.group(1)
        assert 'rankingData?.current?.results' in body
        assert 'rankingData?.shadow?.results' in body
        assert '`current:${r.tconst}`' in body
        assert '`shadow:${r.tconst}`' in body


# ── R4-2C.2B.2C.1: bulk "Full component breakdown" controls ─────────
#
# The outer "Expand all"/"Collapse all" from R4-2C.2B.2B only ever
# controlled the outer recommendation row (expandedKeys) — the nested
# "Full component breakdown" was a plain uncontrolled native <details>
# with zero programmatic hook, so bulk-expanding rows still left every
# individual component list closed. Louise's live review asked for a
# SEPARATE pair of controls for this second disclosure level.


class TestBulkBreakdownControls:
    def test_four_distinct_control_labels_present(self):
        source = _source()
        assert "Expand all results" in source
        assert "Collapse all results" in source
        assert "Expand all breakdowns" in source
        assert "Collapse all breakdowns" in source

    def test_breakdown_expansion_state_is_a_separate_set(self):
        source = _source()
        assert "const [expandedBreakdowns, setExpandedBreakdowns] = useState(() => new Set());" in source

    def test_details_element_is_controlled_not_native_uncontrolled(self):
        """The nested breakdown must be a controlled <details> (open=
        prop driven by state, onToggle syncing manual clicks back into
        state) — a bare uncontrolled <details> has no programmatic hook
        for bulk expand/collapse at all."""
        source = _source()
        assert re.search(
            r"<details\s+open=\{breakdownExpanded\}\s+onToggle=\{handleBreakdownToggle\}>",
            source,
        ), "expected a controlled <details open={...} onToggle={...}> element"
        assert "<details>" not in source, (
            "found a bare uncontrolled <details> — the component-breakdown "
            "disclosure must be controlled for bulk expand/collapse to work"
        )

    def test_breakdown_toggle_handler_reads_native_open_state(self):
        source = _source()
        fn = re.search(r"function handleBreakdownToggle\(e\)\s*\{(.*?)\n  \}", source, re.DOTALL)
        assert fn, "expected a handleBreakdownToggle(e) function in RankingRow"
        body = fn.group(1)
        assert "e.target.open" in body
        assert "new Set(prev)" in body

    def test_expand_all_breakdowns_opens_both_rows_and_breakdowns(self):
        """§8: 'Expand all breakdowns' must ensure the outer rows are
        open too (not just the nested breakdowns), since a closed row
        never renders its breakdown at all."""
        source = _source()
        idx = source.index("Expand all breakdowns")
        # the onClick handler is defined just above the button's label
        handler_region = source[max(0, idx - 400):idx]
        assert "setExpandedKeys(allKeys)" in handler_region
        assert "setExpandedBreakdowns(allKeys)" in handler_region
        assert "allRankingRowKeys(rankingData)" in handler_region

    def test_collapse_all_breakdowns_does_not_touch_row_state(self):
        """§8: 'Collapse all breakdowns' only clears breakdown state —
        outer rows may remain open so score/Top-Reasons stay visible."""
        source = _source()
        idx = source.index("Collapse all breakdowns")
        handler_region = source[max(0, idx - 200):idx]
        assert "setExpandedBreakdowns(new Set())" in handler_region
        assert "setExpandedKeys" not in handler_region

    def test_breakdown_state_reset_on_new_title_selection(self):
        source = _source()
        reset_effect = re.search(
            r"if \(!selectedTconst\) return;\s*\n\s*setExpandedKeys\(new Set\(\)\);\s*\n\s*setExpandedBreakdowns\(new Set\(\)\);",
            source,
        )
        assert reset_effect, "expected both expansion Sets reset when selecting a new title"

    def test_stable_keys_include_generation_and_tconst(self):
        """Row/breakdown identity must be `${keyPrefix}:${result.tconst}`
        — generation + tconst, never rank alone (ranks can legitimately
        differ between Current and Shadow for the same title)."""
        source = _source()
        assert 'const key = `${keyPrefix}:${result.tconst}`;' in source


# ── Issue C: vector diagnostics visible by default ──────────────────


class TestAdvancedDiagnosticsDefaultVisible:
    def test_show_advanced_defaults_true(self):
        source = _source()
        assert "const [showAdvanced, setShowAdvanced] = useState(true);" in source

    def test_toggle_label_describes_vector_diagnostics(self):
        assert "vector diagnostics" in _source()

    def test_full_component_breakdown_not_gated_by_show_advanced(self):
        """An expanded ranking row's own explanation (Top reasons + full
        component breakdown) must render regardless of the global
        showAdvanced toggle — only the per-vector ‖v‖ norm figure is
        gated by it."""
        source = _source()
        breakdown_block = source[source.index("Full component breakdown") - 400 : source.index("Full component breakdown") + 400]
        assert "showAdvanced" not in breakdown_block


# ── Issue D: original-language title search/display ─────────────────


class TestOriginalTitleDisplay:
    def test_search_result_shows_original_title_when_distinct(self):
        source = _source()
        assert "hasDistinctOriginal" in source
        assert "t.originalTitle && t.originalTitle !== t.primaryTitle" in source
        assert "Original: {t.originalTitle}" in source

    def test_search_result_shows_year_and_type(self):
        source = _source()
        assert "t.startYear" in source
        assert "t.titleType" in source

    def test_inspector_header_shows_original_title_when_distinct(self):
        source = _source()
        assert "movie?.originalTitle && movie.originalTitle !== movie.primaryTitle" in source
        assert "Original title: {movie.originalTitle}" in source

    def test_original_title_not_duplicated_when_identical(self):
        """Both display sites gate on `!== primaryTitle` — never render
        the redundant line when the two are the same string."""
        source = _source()
        assert source.count("!== t.primaryTitle") >= 1
        assert source.count("!== movie.primaryTitle") >= 1


# ── R4-2C.2B.2C.2: recommendation identity + evidence layer ─────────
#
# Louise could not identify "The Hunt" from the ranking row alone, and
# could not see WHY a component matched beyond a bare "sim 0.xx"
# label — this made judging Current vs. Shadow a memory test rather
# than an evidence-based one.


class TestRecommendationClickability:
    def test_title_is_a_link_to_existing_title_detail_route(self):
        """Reuses the existing /title/:tconst route (frontend/src/App.jsx)
        — no redundant detail architecture — opened in a new tab so the
        Lab's comparison state is never lost."""
        source = _source()
        assert 'href={`/title/${result.tconst}`}' in source
        assert 'target="_blank"' in source
        assert 'rel="noopener noreferrer"' in source

    def test_title_click_does_not_also_toggle_the_row(self):
        source = _source()
        assert "onClick={e => e.stopPropagation()}" in source

    def test_row_shows_year_type_country_genres(self):
        source = _source()
        assert "identityBits" in source
        assert "title.startYear" in source
        assert "title.titleType" in source
        assert "title.originCountry" in source
        assert "title.genres" in source


class TestComponentEvidenceRendering:
    def test_component_evidence_component_exists(self):
        source = _source()
        assert "function ComponentEvidence(" in source

    def test_genre_evidence_shows_shared_canonical_list(self):
        source = _source()
        assert "ev.sharedCanonicalGenres" in source

    def test_genre_evidence_legacy_branch_returns_early_before_shadow_only_keys(self):
        """R4-2C.2B.2C.2B: the UI must never imply Shadow-only genre
        evidence (coordinate provenance, Wikidata QID layer) explained
        a Current score. Legacy must return from a dedicated early
        branch, structurally incapable of reaching the
        seedCanonicalCoordinates/seedWikidataGenres rendering below it."""
        source = _source()
        assert 'ev.representation === "legacy"' in source
        legacy_branch = re.search(
            r'if \(ev\.representation === "legacy"\) \{(.*?)\n    \}', source, re.DOTALL,
        )
        assert legacy_branch, "expected a dedicated legacy early-return branch"
        assert "seedCanonicalCoordinates" not in legacy_branch.group(1)
        assert "seedWikidataGenres" not in legacy_branch.group(1)

    def test_genre_evidence_shadow_shows_coordinate_provenance_and_qid_layer(self):
        """R4-2C.2B.2C.2B: Shadow's genre evidence shows canonical
        coordinates WITH their source(s) — never requiring matching
        provenance for the shared-coordinate list — plus the separate
        Wikidata QID subgenre layer."""
        source = _source()
        assert "ev.seedCanonicalCoordinates" in source
        assert "ev.sharedWikidataGenres" in source
        assert "c.sources.join" in source

    def test_quality_evidence_renders_real_source_values(self):
        """R4-2C.2B.2C.2B: quality is decomposable (unlike watch2vec/nn)
        — must render real IMDb/RT/Metacritic/ceremony-flag values, not
        fall through to a generic disclosure note."""
        source = _source()
        assert 'entry.name === "quality"' in source
        assert "f.encoded.imdbRating" in source
        assert "f.encoded.rottenTomatoes" in source

    def test_quality_evidence_separates_encoded_from_context(self):
        """R4-2C.2B.2C.2B: TMDB average rating and total award-row
        counts were never encoded into the 18d vector — must render
        under a distinct "context" section, never merged with encoded
        evidence, so the UI doesn't imply causality the vector lacks."""
        source = _source()
        assert "Encoded quality evidence" in source
        assert "not directly encoded" in source
        assert "f.context.tmdbRating" in source

    def test_critical_consensus_label_not_shown_to_user(self):
        """R4-2C.2B.2C.2C: coordinate 17 is verified to mean only "RT or
        Metacritic evidence is present" — it is NOT a critic-agreement
        score. "Critical consensus yes/no" implies the opposite, so
        that exact human-facing wording must never appear (the internal
        `criticalConsensus` field name is fine — only the rendered
        label changes)."""
        source = _source()
        assert "Critical consensus yes" not in source
        assert "Critical consensus no" not in source
        assert "RT/Metacritic evidence present" in source

    def test_text_evidence_fallback_wording_includes_title(self):
        """R4-2C.2B.2C.2A: the honest wording is 'title + genres only',
        not bare 'genres only' — title is always part of the frozen
        embedding input recipe even when tagline/overview are absent."""
        source = _source()
        assert "this title, genres only" not in source, (
            "found the old wording that omits title from the input description"
        )
        assert "title + genres only" in source

    def test_keyword_evidence_discloses_zero_data_case(self):
        source = _source()
        assert "No shared keyword evidence in this representation" in source

    def test_metadata_evidence_shows_seed_and_candidate(self):
        source = _source()
        assert "ev.seed" in source
        assert "ev.candidate" in source

    def test_people_evidence_shows_shared_or_disclosure(self):
        source = _source()
        assert "No shared people evidence." in source

    def test_legacy_components_use_disclosure_note_not_fabricated_evidence(self):
        source = _source()
        assert "entry.evidenceNote" in source

    def test_breakdown_passes_entry_and_text_evidence_to_component(self):
        source = _source()
        assert "<ComponentEvidence entry={e} textEvidence={result.textEvidence} />" in source

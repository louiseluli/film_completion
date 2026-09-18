from pipeline.postgres.evaluate_richness import coverage_breakdown, evaluate_title

FULL_MASKS = {c: True for c in [
    "imdb_genre_vector", "extended_genre_vector", "theme_vector",
    "imdb_plot_embedding", "tmdb_text_embedding", "omdb_text_embedding",
    "combined_text_embedding", "imdb_keyword_vector", "enrichment_keyword_vector",
    "language_vector", "country_vector", "era_vector", "mood_content_vector",
    "death_content_vector", "quality_vector", "awards_vector", "metadata_vector",
]}


def full_pass_kwargs(**overrides):
    kwargs = dict(
        has_identity=True, has_full_metadata=True, has_akas=True, no_identity_conflict=True,
        has_principals=True, has_crew=True, masks=dict(FULL_MASKS),
        tmdb_resolved=True, ddd_resolved=True, wikidata_resolved=True, cinemorgue_resolved=True,
        ddd_matched=True, cinemorgue_matched=True,
    )
    kwargs.update(overrides)
    return kwargs


class TestEvaluateTitle:
    def test_fully_ready_title_passes(self):
        r = evaluate_title("tt1", **full_pass_kwargs())
        assert r.evaluation_ready
        assert r.unmet_required == []

    def test_missing_theme_does_not_block_evaluation_ready(self):
        masks = dict(FULL_MASKS)
        masks["theme_vector"] = False
        r = evaluate_title("tt1", **full_pass_kwargs(masks=masks))
        assert r.evaluation_ready
        assert r.optional_theme_present is False

    def test_cinemorgue_blocked_but_resolved_does_not_block_evaluation_ready(self):
        # 'blocked' still counts as "resolved" (provider_states_resolved
        # only requires SOME resolution state, not a particular outcome)
        r = evaluate_title("tt1", **full_pass_kwargs(cinemorgue_resolved=True, cinemorgue_matched=False))
        assert r.evaluation_ready
        assert r.optional_cinemorgue_present is False

    def test_missing_identity_blocks_evaluation_ready(self):
        r = evaluate_title("tt1", **full_pass_kwargs(has_identity=False))
        assert not r.evaluation_ready
        assert "canonical_complete" in r.unmet_required

    def test_identity_conflict_blocks_canonical_complete(self):
        r = evaluate_title("tt1", **full_pass_kwargs(no_identity_conflict=False))
        assert not r.canonical_complete
        assert not r.evaluation_ready

    def test_missing_principals_blocks_people_complete_only(self):
        r = evaluate_title("tt1", **full_pass_kwargs(has_principals=False))
        assert not r.people_complete
        assert r.canonical_complete
        assert not r.evaluation_ready
        assert r.unmet_required == ["people_complete"]

    def test_missing_text_blocks_text_ready(self):
        masks = dict(FULL_MASKS)
        masks["tmdb_text_embedding"] = False
        r = evaluate_title("tt1", **full_pass_kwargs(masks=masks))
        assert not r.text_ready
        assert not r.evaluation_ready

    def test_missing_language_or_country_blocks_language_country_ready(self):
        masks = dict(FULL_MASKS)
        masks["country_vector"] = False
        r = evaluate_title("tt1", **full_pass_kwargs(masks=masks))
        assert not r.language_country_ready

    def test_unresolved_provider_blocks_provider_states_resolved(self):
        r = evaluate_title("tt1", **full_pass_kwargs(wikidata_resolved=False))
        assert not r.provider_states_resolved
        assert not r.evaluation_ready

    def test_incomplete_coverage_masks_blocks_feature_ready(self):
        masks = dict(FULL_MASKS)
        del masks["awards_vector"]
        r = evaluate_title("tt1", **full_pass_kwargs(masks=masks))
        assert not r.feature_ready
        assert not r.evaluation_ready


class TestCoverageBreakdown:
    def test_groups_pass_fail_by_attribute(self):
        r1 = evaluate_title("tt1", **full_pass_kwargs())
        r2 = evaluate_title("tt2", **full_pass_kwargs(has_identity=False))
        r3 = evaluate_title("tt3", **full_pass_kwargs())
        attrs = {"tt1": "Drama", "tt2": "Drama", "tt3": "Comedy"}
        result = coverage_breakdown([r1, r2, r3], attrs)
        assert result["Drama"] == {"pass": 1, "fail": 1}
        assert result["Comedy"] == {"pass": 1, "fail": 0}

    def test_unknown_attribute_bucketed_separately(self):
        r1 = evaluate_title("tt1", **full_pass_kwargs())
        result = coverage_breakdown([r1], {})
        assert result["unknown"] == {"pass": 1, "fail": 0}

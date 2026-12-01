"""Decade enrichment batch: grouping, fixed-order selection and the isolated-database guard. Pure tests (no database)."""
import hashlib

import pytest

from pipeline.postgres import decade_batch as db


def test_features_and_shorts_are_separate_groups_and_tv_is_out():
    assert db.group_of("movie") == db.group_of("video") == "feature"
    assert db.group_of("short") == "short"
    for tv in ("tvMovie", "tvSeries", "tvMiniSeries", "tvEpisode", "tvSpecial", "tvShort", "videoGame"):
        assert db.group_of(tv) is None


def _inv(members):
    counts = {}
    for g, decades in members.items():
        counts[g] = {d: {"available_to_import": len(m)} for d, m in decades.items()}
    return {"counts": counts, "members": members}


def test_the_batch_is_the_earliest_nonempty_decade_in_a_fixed_hash_order_capped_at_25():
    early = [(f"tt{n:07d}", f"T{n}", 1895, "movie", "available_to_import") for n in range(40)]
    later = [(f"tt{n:07d}", f"L{n}", 1905, "movie", "available_to_import") for n in range(100, 110)]
    b = db.select_batch(_inv({"feature": {1890: early, 1900: later}}))
    assert b["decade"] == 1890 and b["available_in_decade"] == 40 and b["selected"] == 25
    expected = sorted((m[0] for m in early), key=lambda t: hashlib.sha256(f"{db.BATCH_SALT}:{t}".encode()).hexdigest())[:25]
    assert [t["tconst"] for t in b["titles"]] == expected
    assert db.select_batch(_inv({"feature": {1890: early, 1900: later}})) == b               # reproducible


def test_a_short_decade_is_processed_as_it_is_and_reports_the_actual_count():
    few = [(f"tt{n:07d}", f"T{n}", 1897, "movie", "available_to_import") for n in range(18)]
    b = db.select_batch(_inv({"feature": {1890: few}}))
    assert b["selected"] == 18 and b["available_in_decade"] == 18


def test_selection_ignores_popularity_and_existing_metadata_fields():
    # the members carry no votes/rating/metadata at all: only id, title, year, type, status -- nothing to select on
    m = [("tt0000009", "Miss Jerry", 1894, "movie", "available_to_import")]
    b = db.select_batch(_inv({"feature": {1890: m}}))
    assert set(b["titles"][0]) == {"tconst", "title", "year", "title_type", "status"}


@pytest.mark.parametrize("url", [
    "postgresql://u:p@localhost:5432/film_completion_v2",
    "postgresql://u:p@localhost:5432/film_completion_v2_test",
    "postgresql://u:p@localhost:5432/film_completion_v2_decade",
    "postgresql://u:p@localhost:5432/something_decade1",
])
def test_writes_are_refused_anywhere_but_an_isolated_decade_database(url):
    with pytest.raises(RuntimeError):
        db.isolated_db_guard(url)


def test_the_isolated_decade_database_is_accepted():
    assert db.isolated_db_guard("postgresql://u:p@localhost:5432/film_completion_v2_decade1") == "film_completion_v2_decade1"


def test_copies_must_be_named_as_isolated():
    with pytest.raises(RuntimeError):
        db.create_isolated_copy("film_completion_v2", "/nonexistent")


def test_a_named_decade_can_be_chosen_and_an_empty_one_is_refused():
    early = [(f"tt{n:07d}", f"T{n}", 1895, "movie", "available_to_import") for n in range(3)]
    tens = [(f"tt{n:07d}", f"L{n}", 1913, "movie", "available_to_import") for n in range(100, 140)]
    inv = _inv({"feature": {1890: early, 1910: tens}})
    b = db.select_batch(inv, decade=1910)
    assert b["decade"] == 1910 and b["selected"] == 25 and b["available_in_decade"] == 40
    expected = sorted((m[0] for m in tens), key=lambda t: hashlib.sha256(f"{db.BATCH_SALT}:{t}".encode()).hexdigest())[:25]
    assert [t["tconst"] for t in b["titles"]] == expected
    with pytest.raises(ValueError):
        db.select_batch(inv, decade=1950)


def test_shared_evidence_is_split_into_specific_broad_period_and_production():
    c = db.classify_shared({
        "shared_imdb_genres": ["Comedy"], "shared_extended_genres": ["Comedy", "comedy film", "silent film", "slapstick film"],
        "shared_keywords": ["boxing"], "shared_themes": ["marriage"], "same_decade": True, "decade": 1910,
        "same_language": True, "language": "en", "shared_countries": ["US"], "shared_directors": ["Mack Sennett"]})
    assert c["specific"] == ["slapstick film", "keyword: boxing", "theme: marriage"]
    assert c["broad_genres"] == ["Comedy", "comedy film"]
    assert c["period_format"] == ["silent film", "same decade (1910s)"]
    assert c["production"] == ["language label en", "country US", "director Mack Sennett"]
    assert db.classify_shared({}) == {"specific": [], "broad_genres": [], "period_format": [], "production": []}


def test_fiction_and_silent_labels_are_never_counted_as_specific_subjects():
    c = db.classify_shared({"shared_extended_genres": ["fiction film", "silent film", "drama film", "documentary film"]})
    assert c["specific"] == [] and c["period_format"] == ["silent film"]


def test_the_rule_drops_only_ineligible_imports_and_never_pads():
    ranked = [{"tconst": t} for t in ("imp_thin", "old1", "imp_ok", "imp_thin2", "old2", "old3", "old4")]
    fam = {"imp_thin": {"eligible": False}, "imp_ok": {"eligible": True}, "imp_thin2": {"eligible": False}}
    kept = [r["tconst"] for r in db.apply_rule(ranked, {"imp_thin", "imp_ok", "imp_thin2"}, fam)]
    assert kept == ["old1", "imp_ok", "old2", "old3", "old4"]
    assert [r["tconst"] for r in db.apply_rule(ranked[:3], {"imp_thin", "imp_ok", "imp_thin2"}, fam)] == ["old1", "imp_ok"]


def test_the_rule_text_is_fixed_and_survival_tags_are_not_content():
    assert db.MIN_EVIDENCE_RULE["id"] == "import-min-evidence@1"
    assert {"lost film", "silent film"} <= db.WATCHABILITY_TAGS
    assert "taglines do not count" in db.MIN_EVIDENCE_RULE["eligible_if"]


def test_a_shared_format_or_survival_keyword_is_period_not_a_specific_connection():
    c = db.classify_shared({"shared_keywords": ["silent film", "magic"], "shared_extended_genres": ["silent film"]})
    assert c["specific"] == ["keyword: magic"] and "silent film" in c["period_format"]


def test_historical_is_a_broad_genre_and_production_keywords_are_not_shared_subjects():
    c = db.classify_shared({"shared_extended_genres": ["historical film"], "shared_keywords": ["woman director", "circus"]})
    assert c["specific"] == ["keyword: circus"] and "historical film" in c["broad_genres"]

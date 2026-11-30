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

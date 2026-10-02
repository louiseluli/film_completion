from pilot.dedup import exclude_anchor_and_duplicate_titles


def test_excludes_anchor_itself_by_key():
    candidates = [{"tconst": "tt1"}, {"tconst": "tt2"}]
    key_fn = {"tt1": ("Same Film", 2000), "tt2": ("Other Film", 2001)}.get
    out = exclude_anchor_and_duplicate_titles(("Same Film", 2000), candidates, key_fn)
    assert [c["tconst"] for c in out] == ["tt2"]


def test_excludes_duplicate_title_year_keeping_first():
    # tt2 and tt3 are really the same film under two tconsts (e.g. a
    # rewatch logged separately) -- only the higher-ranked one (tt2,
    # appearing first) should survive.
    candidates = [{"tconst": "tt2"}, {"tconst": "tt3"}, {"tconst": "tt4"}]
    key_fn = {
        "tt2": ("Duplicate Film", 1999), "tt3": ("Duplicate Film", 1999), "tt4": ("Unique Film", 2005),
    }.get
    out = exclude_anchor_and_duplicate_titles(("Anchor", 1990), candidates, key_fn)
    assert [c["tconst"] for c in out] == ["tt2", "tt4"]


def test_no_duplicates_passes_everything_through():
    candidates = [{"tconst": "tt1"}, {"tconst": "tt2"}]
    key_fn = {"tt1": ("A", 2000), "tt2": ("B", 2001)}.get
    out = exclude_anchor_and_duplicate_titles(("Anchor", 1990), candidates, key_fn)
    assert len(out) == 2

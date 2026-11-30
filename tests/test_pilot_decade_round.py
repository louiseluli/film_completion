"""The live-minus-decade blind round: pinned inputs, a fixed anchor rule, verification before freezing, shared picks
shown once, nothing about the rankings visible before reveal, and the pre-declared reading rule. Test database only."""
import hashlib
import json
import math

import pytest

from pilot import blind_review as br
from pilot import decade_comparison as dc
from pilot import decade_round as dr
from pilot import watched_membership as watched_membership_mod
from pilot.similarity import SIMILARITY_COMPONENTS
from tests.conftest import requires_pg

BUILD = "pytest-decade-round"
ANCHOR = "tt9000001"
CANDS = [f"tt90000{n:02d}" for n in range(2, 11)]            # nine unwatched fixture films
NO_DECADE = "tt9000010"                                       # the one candidate with no decade vector
OTHER_SET = "pytest-decade-other"


def _unit(deg):
    r = math.radians(deg)
    return [math.cos(r), math.sin(r)]


# ---- pure rules --------------------------------------------------------------------------------------------------
class TestRulesAreFixed:
    def test_the_selection_rule_is_coverage_only_and_the_reading_rule_names_exclusive_picks(self):
        assert dr.ANCHOR_COUNT == 3 and dr.MIN_SCORED_COMPONENTS == 10
        assert "ranking" not in dr.SELECTION_RULE["require"].replace("anchors", "")
        assert "never replaced" in dr.SELECTION_RULE["anchors_are_kept"]
        assert "MORE Good and FEWER Poor" in dr.READING_RULE["per_anchor"]
        assert "never a scoring change" in dr.READING_RULE["consequence"]

    def test_the_rules_fingerprint_changes_if_either_rule_changes(self):
        base = dr.rules_fingerprint()
        dr.READING_RULE["round"] = "changed"
        try:
            assert dr.rules_fingerprint() != base
        finally:
            dr.READING_RULE["round"] = "the variant 'shows promise' only if it wins at least 2 of the 3 anchors (live promise is reported the same way)."
        assert dr.rules_fingerprint() == base


def C(good=0, maybe=0, poor=0, not_sure=0):
    return {"good_match": good, "maybe": maybe, "poor_match": poor, "not_sure": not_sure, "labelled": good + maybe + poor + not_sure}


class TestReadingRule:
    def test_a_win_needs_more_good_and_fewer_poor_among_exclusive_picks(self):
        assert dr.anchor_verdict(C(good=0, poor=2, maybe=1), C(good=2, poor=0, maybe=1))["winner"] == "variant"
        assert dr.anchor_verdict(C(good=2, poor=0, maybe=1), C(good=0, poor=2, maybe=1))["winner"] == "live"
        assert dr.anchor_verdict(C(good=2, poor=2), C(good=1, poor=1))["winner"] is None      # more Good but not fewer Poor
        assert dr.anchor_verdict(C(good=1, poor=1), C(good=1, poor=0))["winner"] is None      # fewer Poor but not more Good
        assert dr.anchor_verdict(C(), C())["result"] == "no_difference_to_judge"

    def test_maybe_and_not_sure_are_never_merged_with_good_or_poor(self):
        v = dr.anchor_verdict(C(good=0, poor=1, maybe=2), C(good=1, poor=0, maybe=0, not_sure=2))
        assert v["winner"] == "variant"                     # Not sure did not count as Good for the winner
        assert dr.anchor_verdict(C(maybe=3), C(not_sure=3))["winner"] is None

    def test_a_win_that_not_sure_marks_could_erase_is_flagged_fragile(self):
        # variant 1 Good / 0 Poor / 2 Not sure vs live 0 Good / 1 Poor: if the loser's... (none) and the winner's two Not sures were Poor, it fails
        assert dr.anchor_verdict(C(good=0, poor=1), C(good=1, poor=0, not_sure=2))["fragile"] is True
        assert dr.anchor_verdict(C(good=0, poor=2, not_sure=0), C(good=3, poor=0, not_sure=0))["fragile"] is False
        # the loser's Not sure counted as Good would tie it
        assert dr.anchor_verdict(C(good=0, poor=2, not_sure=2), C(good=2, poor=0))["fragile"] is True

    def test_the_round_needs_two_of_three_anchors_and_reports_fragility(self):
        win, lose, none = {"winner": "variant", "fragile": False}, {"winner": "live", "fragile": False}, {"winner": None, "fragile": False}
        assert dr.round_verdict([win, win, none])["status"] == "variant_shows_promise"
        assert dr.round_verdict([win, win, none])["fragile"] is False
        assert dr.round_verdict([win, none, none])["status"] == "no_promise"
        assert dr.round_verdict([win, lose, none])["status"] == "no_promise"
        assert dr.round_verdict([lose, lose, win])["status"] == "live_shows_promise"
        fragile = {"winner": "variant", "fragile": True}
        assert dr.round_verdict([win, fragile, none])["fragile"] is True
        assert dr.round_verdict([win, win])["status"] == "incomplete"
        assert "never a scoring change" in dr.round_verdict([win, win, none])["consequence"]


# ---- database fixtures -----------------------------------------------------------------------------------------
@pytest.fixture
def round_build(pg_conn):
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO features.feature_builds (build_id, status, builder_contract_id, completed_at, manifest) "
                "VALUES (%s, 'complete', 'decade-round-fixture', now() + interval '4 days', '{}')", (BUILD,))
    genre = {ANCHOR: _unit(0), **{t: _unit((i) * 8) for i, t in enumerate(CANDS)}}                  # genre fit falls with i
    era = {ANCHOR: _unit(0), **{t: _unit((len(CANDS) - 1 - i) * 7) for i, t in enumerate(CANDS) if t != NO_DECADE}}   # decade fit rises with i
    plan = {"imdb_genre_vector": genre, "era_vector": era}
    for component in SIMILARITY_COMPONENTS:
        for t in [ANCHOR, *CANDS]:
            vec = plan.get(component, {}).get(t)
            cur.execute("INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,%s)",
                        (BUILD, t, component, vec is not None))
            if vec is not None:
                cur.execute("INSERT INTO features.title_vectors (build_id, tconst, component, vector) VALUES (%s,%s,%s,%s)", (BUILD, t, component, vec))
    pg_conn.commit()
    yield cur
    pg_conn.rollback()
    _wipe(cur)
    pg_conn.commit()


def _wipe(cur):
    sets = (dr.ROUND_SET, OTHER_SET)
    cur.execute("DELETE FROM personal.ranking_review_labels WHERE item_id IN (SELECT item_id FROM personal.ranking_review_items WHERE review_set = ANY(%s))", (list(sets),))
    cur.execute("DELETE FROM personal.ranking_review_items WHERE review_set = ANY(%s)", (list(sets),))
    cur.execute("DELETE FROM personal.ranking_review_rounds WHERE review_set = ANY(%s)", (list(sets),))
    cur.execute("DELETE FROM features.title_vectors WHERE build_id=%s", (BUILD,))
    cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s", (BUILD,))
    cur.execute("DELETE FROM features.feature_builds WHERE build_id=%s", (BUILD,))


def _build(cur, pg_conn, **kw):
    created = dr.build_round(cur, dr.ROUND_SET, [ANCHOR], check_watched=False, **kw)
    pg_conn.commit()
    return created


@requires_pg
class TestAnchorSelection:
    def test_selection_is_a_fixed_hash_order_over_covered_watched_films_and_skips_existing_anchors(self, pg_conn, monkeypatch):
        cur = pg_conn.cursor()
        scored = list(SIMILARITY_COMPONENTS)
        cur.execute("INSERT INTO features.feature_builds (build_id, status, builder_contract_id, completed_at, manifest) "
                    "VALUES (%s, 'complete', 'decade-select-fixture', now() + interval '5 days', '{}')", (BUILD,))
        # tt..02 full coverage; ..03 ten of eleven + decade; ..04 nine only; ..05 no decade; ..06 full but already an anchor elsewhere
        have = {"tt9000002": scored, "tt9000003": [c for c in scored if c != scored[0] or c == "era_vector"][:10] if False else
                [c for c in scored if c != "imdb_genre_vector"],
                "tt9000004": [c for c in scored if c not in ("imdb_genre_vector", "theme_vector")],
                "tt9000005": [c for c in scored if c != "era_vector"], "tt9000006": scored, "tt9000007": scored}
        assert len(have["tt9000003"]) == len(scored) - 1 >= dr.MIN_SCORED_COMPONENTS and "era_vector" in have["tt9000003"]
        for t, comps in have.items():
            for c in comps:
                cur.execute("INSERT INTO features.coverage_masks (build_id, tconst, component, available) VALUES (%s,%s,%s,true)", (BUILD, t, c))
        cur.execute("INSERT INTO personal.users (email) VALUES ('fixture-decade@example.com') RETURNING user_id")
        uid = cur.fetchone()[0]
        monkeypatch.setattr(watched_membership_mod, "PILOT_USER_ID", uid)
        cur.executemany("INSERT INTO personal.watch_sessions (user_id, tconst, started_at, current_status, source_platform) VALUES (%s,%s,now(),'watched','fixture')",
                        [(uid, t) for t in have])
        cur.execute("INSERT INTO personal.ranking_review_items (review_set, anchor_tconst, candidate_tconst, display_order, surfaced_by, build_id, snapshot) "
                    "VALUES (%s,'tt9000006','tt9000010',1,ARRAY['live'],%s,'{}')", (OTHER_SET, BUILD))
        pg_conn.commit()
        try:
            picked = [a["tconst"] for a in dr.select_anchors(cur)]
            eligible = ["tt9000002", "tt9000003", "tt9000007"]            # 04 (nine), 05 (no decade), 06 (existing anchor) are out
            expected = sorted(eligible, key=lambda t: hashlib.sha256(f"{dr.ROUND_SET}:{t}".encode()).hexdigest())[:dr.ANCHOR_COUNT]
            assert picked == expected and len(picked) == 3
            assert [a["tconst"] for a in dr.select_anchors(cur)] == picked                 # deterministic
            # selection never touches a ranking: it does not even need an eligible candidate pool to exist
            assert all(a["build_id"] == BUILD for a in dr.select_anchors(cur))
        finally:
            pg_conn.rollback()
            cur.execute("DELETE FROM personal.ranking_review_items WHERE review_set=%s", (OTHER_SET,))
            cur.execute("DELETE FROM personal.watch_sessions WHERE user_id=%s", (uid,))
            cur.execute("DELETE FROM personal.users WHERE user_id=%s", (uid,))
            cur.execute("DELETE FROM features.coverage_masks WHERE build_id=%s", (BUILD,))
            cur.execute("DELETE FROM features.feature_builds WHERE build_id=%s", (BUILD,))
            pg_conn.commit()


@requires_pg
class TestVerificationBeforeFreezing:
    def test_the_baseline_reproduces_the_live_endpoint_and_only_era_vector_differs(self, round_build, pg_conn):
        v = dr.verify_round_anchor(round_build, ANCHOR)["report"]
        assert v["baseline_top5_matches_live_endpoint"] and v["baseline_first_10_matches_live_endpoint"]
        assert v["only_era_vector_omitted"] and v["same_candidate_set_in_both_runs"] and v["pins_match_current_inputs"]
        assert v["candidates_with_decade_score"] == len(CANDS) - 1 and v["candidates_without_decade_score"] == 1
        assert v["list_sizes"] == {"live": 5, "without_decade": 5}
        assert v["shared"] + v["live_only"] == 5 and v["shared"] + v["variant_only"] == 5

    def test_a_baseline_that_differs_from_the_endpoint_blocks_the_freeze_and_leaves_nothing_behind(self, round_build, pg_conn, monkeypatch):
        import pilot.decade_round as mod

        real = mod.get_recommendations

        def swapped(*a, **k):
            out = real(*a, **k)
            out["results"] = list(reversed(out["results"]))
            return out
        monkeypatch.setattr(mod, "get_recommendations", swapped)
        with pytest.raises(dr.RoundVerificationError, match="differs from the live endpoint"):
            dr.build_round(round_build, dr.ROUND_SET, [ANCHOR], check_watched=False)
        pg_conn.rollback()
        round_build.execute("SELECT count(*) FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        assert round_build.fetchone()[0] == 0
        round_build.execute("SELECT count(*) FROM personal.ranking_review_rounds WHERE review_set=%s", (dr.ROUND_SET,))
        assert round_build.fetchone()[0] == 0

    def test_an_anchor_of_an_existing_review_is_refused_so_reviews_one_and_two_are_preserved(self, round_build, pg_conn):
        round_build.execute("INSERT INTO personal.ranking_review_items (review_set, anchor_tconst, candidate_tconst, display_order, surfaced_by, build_id, snapshot) "
                            "VALUES (%s,%s,'tt9000002',1,ARRAY['live'],%s,'{}')", (OTHER_SET, ANCHOR, BUILD))
        pg_conn.commit()
        with pytest.raises(dr.RoundVerificationError, match="existing review set"):
            dr.build_round(round_build, dr.ROUND_SET, [ANCHOR], check_watched=False)

    def test_every_anchor_must_be_a_watched_film_by_default(self, round_build):
        with pytest.raises(dr.RoundVerificationError, match="watched"):
            dr.build_round(round_build, dr.ROUND_SET, [ANCHOR])


@requires_pg
class TestFrozenRound:
    def test_inputs_are_pinned_and_the_round_is_frozen_once(self, round_build, pg_conn):
        assert _build(round_build, pg_conn) is True
        assert _build(round_build, pg_conn) is False                                  # idempotent: never rebuilt
        round_build.execute("SELECT variant_id, variant_fingerprint, rules_fingerprint, build_id, eligible_count, eligible_fingerprint, anchors, "
                            "selection_rule, reading_rule, verification FROM personal.ranking_review_rounds WHERE review_set=%s", (dr.ROUND_SET,))
        vid, vfp, rfp, build_id, n, efp, anchors, sel, rule, ver = round_build.fetchone()
        assert vid == dc.VARIANT_ID and vfp == dc.spec_fingerprint() and rfp == dr.rules_fingerprint()
        assert build_id == BUILD and anchors == [ANCHOR] and sel == dr.SELECTION_RULE and rule == dr.READING_RULE
        pool = dr.pin_inputs(round_build)
        assert (n, efp) == (pool["eligible_count"], pool["eligible_fingerprint"]) and n >= len(CANDS)
        assert len(efp) == 64 and not any(c in json.dumps(ver) for c in CANDS) and ver[0]["baseline_top5_matches_live_endpoint"] is True
        round_build.execute("SELECT DISTINCT build_id FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        assert [r[0] for r in round_build.fetchall()] == [BUILD]

    def test_shared_picks_appear_once_and_the_frozen_record_says_which_ranking_picked_each(self, round_build, pg_conn):
        _build(round_build, pg_conn)
        round_build.execute("SELECT candidate_tconst, surfaced_by, snapshot FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        rows = round_build.fetchall()
        cands = [r[0] for r in rows]
        assert len(cands) == len(set(cands))                                          # nothing shown twice
        both = [r for r in rows if sorted(r[1]) == ["live", "no_decade"]]
        live_only = [r for r in rows if r[1] == ["live"]]
        var_only = [r for r in rows if r[1] == ["no_decade"]]
        assert len(both) + len(live_only) == 5 and len(both) + len(var_only) == 5
        assert live_only and var_only                                                  # the fixture makes the rankings differ
        for _t, _s, snap in rows:
            assert snap["variant"] == dc.VARIANT_ID and snap["group"] in dr.GROUPS
            assert snap["live_rank"] >= 1 and snap["variant_rank"] >= 1
        assert all(r[2]["live_rank"] <= 5 for r in both + live_only) and all(r[2]["variant_rank"] <= 5 for r in both + var_only)

    def test_the_order_is_shuffled_deterministically_and_not_grouped_by_ranking(self, round_build, pg_conn):
        _build(round_build, pg_conn)
        round_build.execute("SELECT display_order, surfaced_by FROM personal.ranking_review_items WHERE review_set=%s ORDER BY display_order", (dr.ROUND_SET,))
        order = [tuple(r[1]) for r in round_build.fetchall()]
        assert len(set(order)) >= 2
        grouped = sorted(order, key=lambda g: g)
        assert order != grouped or len(set(order)) == 1

    def test_nothing_about_the_rankings_is_visible_before_reveal(self, round_build, pg_conn):
        _build(round_build, pg_conn)
        payload = json.dumps(br.blind_payload(round_build, dr.ROUND_SET))
        for leaked in ("surfaced_by", "no_decade", "live_rank", "variant_rank", "live_score", "variant_score", "snapshot", "reasons",
                       "live-minus-decade", "without decade", "group", "shared", "live_only", "variant_only"):
            assert leaked not in payload, leaked
        p = json.loads(payload)
        assert p["started"] and len(p["anchors"]) == 1 and all(not a["revealed"] for a in p["anchors"])

    def test_the_start_endpoint_path_never_creates_the_round(self, pg_conn):
        cur = pg_conn.cursor()
        assert br.ensure_set(cur, dr.ROUND_SET, (ANCHOR,)) is False
        cur.execute("SELECT count(*) FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        assert cur.fetchone()[0] == 0

    def test_reveal_requires_every_mark_then_shows_both_rankings_and_locks(self, round_build, pg_conn):
        _build(round_build, pg_conn)
        items = br.blind_payload(round_build, dr.ROUND_SET)["anchors"][0]["items"]
        br.save_label(round_build, items[0]["item_id"], "good_match")
        with pytest.raises(br.BlindReviewError):
            br.reveal(round_build, dr.ROUND_SET, ANCHOR)
        for it in items[1:]:
            br.save_label(round_build, it["item_id"], "maybe")
        r = br.reveal(round_build, dr.ROUND_SET, ANCHOR)
        texts = {x["surfaced_by_text"] for x in r["items"]}
        assert texts <= {"both rankings", "live ranking only", "the ranking without decade only"} and len(texts) >= 2
        assert all(x["snapshot"]["variant"] == dc.VARIANT_ID for x in r["items"])
        with pytest.raises(br.BlindReviewError):
            br.save_label(round_build, items[0]["item_id"], "poor_match")

    def test_outcomes_count_the_four_labels_separately_per_group_and_apply_the_rule(self, round_build, pg_conn):
        _build(round_build, pg_conn)
        items = br.blind_payload(round_build, dr.ROUND_SET)["anchors"][0]["items"]
        round_build.execute("SELECT item_id, surfaced_by FROM personal.ranking_review_items WHERE review_set=%s", (dr.ROUND_SET,))
        by_id = {i: s for i, s in round_build.fetchall()}
        for it in items:                                                                # variant-only Good, live-only Poor, shared Maybe
            s = by_id[it["item_id"]]
            br.save_label(round_build, it["item_id"], "good_match" if s == ["no_decade"] else ("poor_match" if s == ["live"] else "maybe"))
        br.reveal(round_build, dr.ROUND_SET, ANCHOR)
        o = br.outcomes(round_build, dr.ROUND_SET)
        a = o["by_anchor"][ANCHOR]
        assert o["round"] and a["groups"]["variant_only"]["good_match"] == sum(1 for s in by_id.values() if s == ["no_decade"])
        assert a["groups"]["live_only"]["poor_match"] == sum(1 for s in by_id.values() if s == ["live"])
        assert a["groups"]["shared"]["maybe"] == sum(1 for s in by_id.values() if len(s) == 2)
        assert a["verdict"]["winner"] == "variant"
        full_live = a["each_rankings_full_top5"]["live"]
        assert full_live["labelled"] == 5 and sum(full_live[k] for k in br.LABELS) == 5   # shared + live-only = its whole top five
        assert o["round_verdict"]["status"] == "incomplete"                               # one anchor of three read
        assert "no pooled" in json.dumps(o["reading_rule"]).lower() or "no_pooling" in o["reading_rule"]


@requires_pg
class TestPreview:
    def test_the_preview_names_no_candidate_and_does_not_map_group_to_display_position(self, round_build, pg_conn):
        plan = dr.plan_round(round_build, dr.ROUND_SET, [ANCHOR], check_watched=False)
        text = dr.masked_preview(round_build, plan)
        round_build.execute("SELECT primary_title FROM core.titles WHERE tconst = ANY(%s)", (CANDS,))
        assert not any(t and t in text for (t,) in round_build.fetchall())
        assert not any(c in text for c in CANDS)
        assert "Controller-only structure" in text and "not in display order" in text
        # the reviewer-view lines carry no group word
        reviewer_lines = [l for l in text.splitlines() if l.startswith("- Film ")]
        assert reviewer_lines and not any(w in l for l in reviewer_lines for w in ("shared", "live_only", "variant_only", "rank"))

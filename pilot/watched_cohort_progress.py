"""Point 5 of this round: a watched-cohort progress view covering every
watched title, by source, separating four distinct questions that must
never be collapsed into one another:

  identity_resolution   -- for this title's cast mentions, how many are
                            a confirmed identity vs still unresolved?
  processing_completion -- reporting.title_cinemorgue_status's six-state
                            vocabulary (migration 031): whether the
                            title's own Cinemorgue page was matched and
                            fully processed. 'complete' here means the
                            PAGE was processed, never that every
                            character's death or ending is known --
                            that is what available_data and
                            unresolved_evidence answer separately.
  available_data         -- whether this title actually has any
                            recorded outcome_claims/death_events at all,
                            and from TMDB/Wikidata/DDD too.
  unresolved_evidence    -- the actual queue of unresolved mentions,
                            kept accessible in detail (not just a count)
                            so it can be worked from this same view.

Reuses a2_coverage_report.py's assert-verified, mutually exclusive
bucket queries for processing_completion/available_data rather than
reimplementing them -- those buckets are already battle-tested against
real data; duplicating them here would risk the two reports silently
drifting apart.
"""
from __future__ import annotations

from pilot.enrichment_field_matrix import build_enrichment_field_matrix, frozen_feature_build_coverage
from pipeline.postgres.a2_coverage_report import _cinemorgue_counts, _tmdb_wikidata_ddd_counts


def _identity_resolution_counts(cur, tconsts: list[str]) -> dict:
    """Counted at (mentioned_name, tconst) granularity, not per-title --
    a single title can have some cast confirmed and some still
    unresolved at the same time, and collapsing to a single per-title
    bucket would hide that."""
    cur.execute(
        "SELECT COUNT(DISTINCT (um.mentioned_name, tm.tconst)) "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE tm.tconst = ANY(%s)",
        (tconsts,),
    )
    unresolved_mention_pairs = cur.fetchone()[0]

    cur.execute(
        "SELECT COUNT(DISTINCT tm.tconst) "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "WHERE tm.tconst = ANY(%s)",
        (tconsts,),
    )
    titles_with_unresolved_mentions = cur.fetchone()[0]

    # Current (non-superseded, non-undo) correction per (mentioned_name,
    # tconst) -- the highest correction_id per pair can never itself be
    # superseded (nothing newer exists to point back at it), so this is
    # the bulk equivalent of pilot.identity_review.get_current_correction
    # called once per pair, verified to agree with it (see
    # tests/test_watched_cohort_progress.py::test_bulk_current_correction_matches_per_pair_helper).
    cur.execute(
        "SELECT COUNT(*) FROM ( "
        "  SELECT DISTINCT ON (mentioned_name, tconst) action "
        "  FROM personal.identity_corrections WHERE tconst = ANY(%s) "
        "  ORDER BY mentioned_name, tconst, correction_id DESC "
        ") latest WHERE latest.action != 'undo'",
        (tconsts,),
    )
    confirmed_identity_pairs = cur.fetchone()[0]

    return {
        "unresolved_mention_pairs": unresolved_mention_pairs,
        "titles_with_unresolved_mentions": titles_with_unresolved_mentions,
        "confirmed_identity_pairs": confirmed_identity_pairs,
    }


def _available_data_counts(cur, tconsts: list[str]) -> dict:
    """Whether a title has any recorded Cinemorgue outcome evidence at
    all, independent of whether its page is 'complete' -- a title can
    be page_matched_no_death_information (complete processing, zero
    death data) or person_claims_only (page never matched, but cast
    evidence exists anyway from an actor's own page)."""
    cur.execute(
        "SELECT COUNT(DISTINCT tconst) FROM cinemorgue.outcome_claims WHERE tconst = ANY(%s)",
        (tconsts,),
    )
    titles_with_any_claim = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(DISTINCT tconst) FROM cinemorgue.death_events WHERE tconst = ANY(%s)",
        (tconsts,),
    )
    titles_with_any_death_event = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(*) FROM cinemorgue.death_events WHERE tconst = ANY(%s) AND certainty = 'disputed'",
        (tconsts,),
    )
    disputed_events_pending_review = cur.fetchone()[0]
    return {
        "titles_with_any_cinemorgue_claim": titles_with_any_claim,
        "titles_with_any_death_event": titles_with_any_death_event,
        "disputed_events_pending_review": disputed_events_pending_review,
    }


def _unresolved_evidence_queue(cur, tconsts: list[str], limit: int) -> list[dict]:
    """The actual detail queue, not just a count -- kept accessible so
    this view can be worked from directly rather than only pointing
    elsewhere."""
    cur.execute(
        "SELECT tm.tconst, t.primary_title, um.mentioned_name, um.character_name, "
        "COUNT(*) OVER (PARTITION BY tm.tconst) AS title_unresolved_count "
        "FROM cinemorgue.unresolved_mentions um "
        "JOIN cinemorgue.source_pages sp ON sp.id = um.source_page_id "
        "JOIN cinemorgue.title_matches tm ON tm.source_page_id = sp.id "
        "JOIN core.titles t ON t.tconst = tm.tconst "
        "WHERE tm.tconst = ANY(%s) "
        "ORDER BY title_unresolved_count DESC, tm.tconst, um.mentioned_name "
        "LIMIT %s",
        (tconsts, limit),
    )
    return [
        {
            "tconst": row[0], "primary_title": row[1], "mentioned_name": row[2],
            "character_name": row[3], "title_unresolved_count": row[4],
        }
        for row in cur.fetchall()
    ]


PINNED_IMDB_SNAPSHOT_ID = "2026-09-17"


def _source_snapshots(cur) -> dict:
    """The actual pinned dump(s) every Cinemorgue/identity figure below
    is computed against -- shown so a viewer can tell "checked against
    this snapshot" apart from "checked against the live website today".
    Cinemorgue is a single offline MediaWiki dump; Wikidata/TMDB/DDD are
    live-queried APIs with no single pinned dump, so only a Cinemorgue
    snapshot date applies -- the other three report the IMDb snapshot
    their identity resolution reads against instead."""
    cur.execute(
        "SELECT snapshot_id, downloaded_at, page_count FROM cinemorgue.source_snapshots "
        "ORDER BY downloaded_at DESC LIMIT 1",
    )
    row = cur.fetchone()
    cinemorgue = (
        {"snapshot_id": row[0], "downloaded_at": row[1], "page_count": row[2]} if row else None
    )
    return {
        "cinemorgue": cinemorgue,
        "pinned_imdb_name_basics_snapshot_id": PINNED_IMDB_SNAPSHOT_ID,
        "note": (
            "Cinemorgue coverage below is checked against ONE pinned, offline snapshot of the site "
            "(see 'cinemorgue' above), never the live website -- a title whose Cinemorgue processing "
            "state is 'source_absent' means no matching page exists in THIS snapshot, not that the "
            "current live Cinemorgue website has no article for it. Wikidata/TMDB/DDD below are live-"
            "queried APIs with no single pinned dump of their own; identity resolution for all of them "
            "reads against the pinned IMDb name.basics snapshot above."
        ),
    }


def build_watched_cohort_progress(cur, *, unresolved_queue_limit: int = 200, media: str = "all") -> dict:
    """media: "all" (every watched title), or "films" / "tv" to follow the selected media view."""
    cur.execute("SELECT DISTINCT tconst FROM personal.watch_sessions")
    watched = [r[0] for r in cur.fetchall()]
    if media != "all":
        from pilot.media import filter_tconsts_by_media
        watched = filter_tconsts_by_media(cur, watched, media)

    return {
        "watched_total": len(watched),
        "media": media,
        "source_snapshots": _source_snapshots(cur),
        "concepts": {
            "source_processing_finished": "processing_completion -- whether this title's own Cinemorgue "
                "page (or a cast member's person page) was matched and run through the parser at all.",
            "identities_resolved": "identity_resolution -- of the actor-name mentions Cinemorgue's own "
                "page text contains, how many have a confirmed real-person identity versus still none.",
            "enrichment_fields_populated": "enrichment_field_matrix -- actual per-FIELD presence (plot "
                "text, keywords, themes, DDD data, Cinemorgue evidence, character/ending assessments), "
                "never a source-level processing-status proxy. 'sources' below is kept only as the "
                "coarser source-processing-state view ('source_processing_finished' above); it does NOT "
                "say whether the fields something actually reads came back populated -- that's what "
                "enrichment_field_matrix measures. A successfully-processed EMPTY response (e.g. TMDB "
                "matched with no overview) is reported as 'source_returned_empty', a valid result, never "
                "conflated with a gap.",
            "deaths_and_endings_documented": "available_data / unresolved_evidence_queue -- whether an "
                "actual death/survival claim or event has been recorded for this title's cast, and the "
                "specific mentions still queued for manual review.",
        },
        "sources": _tmdb_wikidata_ddd_counts(cur, watched),
        "processing_completion": _cinemorgue_counts(cur, watched),
        "identity_resolution": _identity_resolution_counts(cur, watched),
        "available_data": _available_data_counts(cur, watched),
        "enrichment_field_matrix": {
            "current_live_coverage": build_enrichment_field_matrix(cur, watched),
            "frozen_feature_build_coverage": frozen_feature_build_coverage(cur, watched),
            "note": (
                "current_live_coverage reflects what enrichment HAS TODAY, computed fresh on every call. "
                "frozen_feature_build_coverage reflects what the ACTIVE recommendation feature build "
                "actually has -- the build these two batches ran after (watched_identity_13 onward) has "
                "NOT been rebuilt, so any newly-enriched field above has NOT entered recommendation "
                "scoring yet. These two are never the same number and must never be presented as if they were."
            ),
        },
        "unresolved_evidence_queue": _unresolved_evidence_queue(cur, watched, unresolved_queue_limit),
        "note": (
            "processing_completion='complete' means this title's own Cinemorgue page "
            "was matched and fully processed. It does NOT mean every character's death "
            "or ending is known -- see available_data and unresolved_evidence_queue for "
            "what has actually been captured versus what remains open. These four concepts "
            "(see 'concepts' above) are kept separate on purpose and must never be collapsed "
            "into a single pass/fail 'done' flag."
        ),
    }

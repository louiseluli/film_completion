"""CLI for the watch ledger:

    python3 -m pipeline.postgres.watch_cli start <IMDb URL or tconst>
    python3 -m pipeline.postgres.watch_cli progress <session_id> --minutes 45
    python3 -m pipeline.postgres.watch_cli pause <session_id>
    python3 -m pipeline.postgres.watch_cli resume <session_id>
    python3 -m pipeline.postgres.watch_cli complete <session_id> [--rating N] [--notes TEXT]
    python3 -m pipeline.postgres.watch_cli abandon <session_id> [--notes TEXT]
    python3 -m pipeline.postgres.watch_cli status
    python3 -m pipeline.postgres.watch_cli history <tconst>

Future API surface (not implemented here, just the intended shape for
a later FastAPI/chat integration -- this CLI's functions map directly
onto these, so wiring them up later is a thin routing layer, not a
rewrite):
    POST /watch/start          {imdb_url_or_tconst, occurred_at?}
    POST /watch/{id}/progress  {minutes?, percent?}
    POST /watch/{id}/pause
    POST /watch/{id}/resume
    POST /watch/{id}/complete  {rating?, notes?, occurred_at?}
    POST /watch/{id}/abandon   {notes?, occurred_at?}
    GET  /watch/status
    GET  /watch/history/{tconst}
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, ".")

DEFAULT_USER_ID = 1  # single-user app -- see personal.users


def _connect():
    import psycopg2

    return psycopg2.connect(
        f"dbname=film_completion_v2 user=film_completion_admin host=localhost "
        f"password={os.environ['FILM_COMPLETION_PG_ADMIN_PASSWORD']}"
    )


def cmd_start(args):
    from pipeline.postgres.watch_ledger import TitleNotYetAcquiredError, start_watch

    conn = _connect()
    try:
        session = start_watch(conn, DEFAULT_USER_ID, args.reference)
        print(f"session {session.session_id}: {session.tconst} -> {session.current_status}")
    except TitleNotYetAcquiredError as exc:
        print(f"Not yet acquired: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_progress(args):
    from pipeline.postgres.watch_ledger import update_progress

    conn = _connect()
    session = update_progress(conn, args.session_id, minutes=args.minutes, percent=args.percent)
    print(f"session {session.session_id}: progress updated")


def cmd_pause(args):
    from pipeline.postgres.watch_ledger import pause_watch

    conn = _connect()
    session = pause_watch(conn, args.session_id)
    print(f"session {session.session_id}: {session.current_status}")


def cmd_resume(args):
    from pipeline.postgres.watch_ledger import resume_watch

    conn = _connect()
    session = resume_watch(conn, args.session_id)
    print(f"session {session.session_id}: {session.current_status}")


def cmd_complete(args):
    from pipeline.postgres.watch_ledger import complete_watch

    conn = _connect()
    session = complete_watch(conn, args.session_id, rating=args.rating, notes=args.notes)
    print(f"session {session.session_id}: {session.current_status} (rating={args.rating})")


def cmd_abandon(args):
    from pipeline.postgres.watch_ledger import abandon_watch

    conn = _connect()
    session = abandon_watch(conn, args.session_id, notes=args.notes)
    print(f"session {session.session_id}: {session.current_status}")


def cmd_status(args):
    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "SELECT cws.tconst, t.primary_title, cws.current_status, cws.current_progress_percent "
        "FROM personal.current_watch_state cws JOIN core.titles t ON t.tconst = cws.tconst "
        "WHERE cws.user_id = %s AND cws.current_status IN ('watching', 'paused') "
        "ORDER BY cws.last_started_at DESC", (DEFAULT_USER_ID,),
    )
    rows = cur.fetchall()
    if not rows:
        print("Nothing currently in progress.")
        return
    for tconst, title, status, pct in rows:
        pct_str = f" ({pct:.0f}%)" if pct is not None else ""
        print(f"  {tconst}  {title}  [{status}]{pct_str}")


def cmd_history(args):
    from pipeline.postgres.watch_ledger import describe_rewatch_frequency

    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "SELECT current_status, completion_count, first_started_at, last_completed_at "
        "FROM personal.current_watch_state WHERE user_id=%s AND tconst=%s", (DEFAULT_USER_ID, args.tconst),
    )
    row = cur.fetchone()
    if row is None:
        print("No watch history for this title.")
        return
    status, completion_count, first_started, last_completed = row
    print(f"current status: {status}")
    print(f"frequency: {describe_rewatch_frequency(completion_count)}")
    cur.execute(
        "SELECT session_id, started_at, current_status, completed_at, rating FROM personal.watch_sessions "
        "WHERE user_id=%s AND tconst=%s ORDER BY started_at", (DEFAULT_USER_ID, args.tconst),
    )
    for session_id, started_at, s_status, completed_at, rating in cur.fetchall():
        rating_str = f", rating={rating}" if rating is not None else ""
        print(f"  session {session_id}: started {started_at} -> {s_status} "
              f"(completed {completed_at}){rating_str}")


def _print_parsed(parsed):
    print("Parsed interpretation:")
    for field_name in ("overall_response", "engagement", "more_like_this", "rewatch_intent", "recommendation_intent"):
        value = getattr(parsed, field_name)
        if value:
            print(f"  {field_name}: {value}")
    for dimension, tag, stance in parsed.tags:
        print(f"  tag: {dimension}/{tag} ({stance})")
    if parsed.unmatched_hint:
        print(f"  note: {parsed.unmatched_hint}")


def cmd_react(args):
    from pipeline.postgres.watch_reactions import parse_natural_language_reaction, record_reaction

    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT user_id, tconst FROM personal.watch_sessions WHERE session_id=%s", (args.session_id,))
    row = cur.fetchone()
    if row is None:
        print(f"No session {args.session_id}", file=sys.stderr)
        sys.exit(1)
    user_id, tconst = row

    tags = []
    if args.text:
        parsed = parse_natural_language_reaction(args.text)
        _print_parsed(parsed)
        if not args.save:
            print("\n(dry run -- pass --save to store this)")
            return
        reaction_id = record_reaction(
            conn, args.session_id, user_id, tconst,
            overall_response=parsed.overall_response, engagement=parsed.engagement,
            more_like_this=parsed.more_like_this, rewatch_intent=parsed.rewatch_intent,
            recommendation_intent=parsed.recommendation_intent, free_text=args.text, tags=parsed.tags,
        )
        print(f"saved reaction {reaction_id}")
        return

    for raw in args.tag or []:
        dimension, tag, stance = raw.split(":")
        tags.append((dimension, tag, stance))
    reaction_id = record_reaction(
        conn, args.session_id, user_id, tconst,
        overall_response=args.overall, engagement=args.engagement, more_like_this=args.more_like_this,
        rewatch_intent=args.rewatch_intent, recommendation_intent=args.recommendation_intent, tags=tags,
    )
    print(f"saved reaction {reaction_id}")


def cmd_reaction(args):
    from pipeline.postgres.watch_reactions import get_reaction_history

    conn = _connect()
    history = get_reaction_history(conn, DEFAULT_USER_ID, args.tconst)
    if not history:
        print("No reaction recorded for this title.")
        return
    latest = [r for r in history if r["supersedes_reaction_id"] is None or
              not any(h["reaction_id"] == r["supersedes_reaction_id"] for h in history)][-1]
    _print_reaction(latest)


def cmd_reaction_history(args):
    from pipeline.postgres.watch_reactions import get_reaction_history

    conn = _connect()
    history = get_reaction_history(conn, DEFAULT_USER_ID, args.tconst)
    if not history:
        print("No reaction recorded for this title.")
        return
    for r in history:
        superseded_note = f" (supersedes {r['supersedes_reaction_id']})" if r["supersedes_reaction_id"] else ""
        print(f"-- session {r['session_id']}, reaction {r['reaction_id']}{superseded_note} --")
        _print_reaction(r)


def _print_reaction(r):
    for field_name in ("overall_response", "engagement", "more_like_this", "rewatch_intent", "recommendation_intent"):
        if r.get(field_name):
            print(f"  {field_name}: {r[field_name]}")
    for tag in r.get("tags", []):
        custom_note = " [custom]" if tag["is_custom"] else ""
        print(f"  tag: {tag['dimension']}/{tag['tag']} ({tag['stance']}){custom_note}")
    if r.get("free_text"):
        print(f"  original text: {r['free_text']!r}")


def main():
    parser = argparse.ArgumentParser(prog="watch")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("start")
    p.add_argument("reference", help="IMDb URL or tconst")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("progress")
    p.add_argument("session_id", type=int)
    p.add_argument("--minutes", type=float, default=None)
    p.add_argument("--percent", type=float, default=None)
    p.set_defaults(func=cmd_progress)

    p = sub.add_parser("pause")
    p.add_argument("session_id", type=int)
    p.set_defaults(func=cmd_pause)

    p = sub.add_parser("resume")
    p.add_argument("session_id", type=int)
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("complete")
    p.add_argument("session_id", type=int)
    p.add_argument("--rating", type=int, default=None)
    p.add_argument("--notes", type=str, default=None)
    p.set_defaults(func=cmd_complete)

    p = sub.add_parser("abandon")
    p.add_argument("session_id", type=int)
    p.add_argument("--notes", type=str, default=None)
    p.set_defaults(func=cmd_abandon)

    p = sub.add_parser("status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("history")
    p.add_argument("tconst")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("react")
    p.add_argument("session_id", type=int)
    p.add_argument("--text", type=str, default=None, help="natural-language reaction, parsed for confirmation")
    p.add_argument("--save", action="store_true", help="actually store a --text reaction (otherwise dry run)")
    p.add_argument("--overall", choices=[
        "new_favorite", "loved_it", "enjoyed_it", "admired_more_than_enjoyed", "mixed_feelings",
        "interesting_not_for_me", "disliked_it", "need_time_to_process", "unfair_to_judge",
    ], default=None)
    p.add_argument("--engagement", choices=[
        "completely_absorbed", "consistently_engaged", "engaged_in_parts",
        "struggled_to_stay_interested", "bored", "stopped_watching",
    ], default=None)
    p.add_argument("--more-like-this", dest="more_like_this", choices=[
        "yes_very_similar", "yes_certain_aspects", "maybe_right_mood", "no", "actively_avoid_similar",
    ], default=None)
    p.add_argument("--rewatch-intent", dest="rewatch_intent", choices=[
        "rewatch_soon", "rewatch_someday", "rewatch_with_someone", "worth_seeing_once",
        "would_not_rewatch", "never_again",
    ], default=None)
    p.add_argument("--recommendation-intent", dest="recommendation_intent", choices=[
        "recommend_enthusiastically", "recommend_to_right_person", "recommend_with_caveats",
        "would_not_recommend", "not_sure_yet",
    ], default=None)
    p.add_argument("--tag", action="append", metavar="dimension:tag:stance", default=None)
    p.set_defaults(func=cmd_react)

    p = sub.add_parser("reaction")
    p.add_argument("tconst")
    p.set_defaults(func=cmd_reaction)

    p = sub.add_parser("reaction-history")
    p.add_argument("tconst")
    p.set_defaults(func=cmd_reaction_history)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

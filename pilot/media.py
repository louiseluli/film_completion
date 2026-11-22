"""Films-versus-TV split for the pilot, from IMDb's own canonical title type
(core.titles.title_type) -- never inferred from a title, a genre or a runtime.

  Films : movie, tvMovie (a feature-length TV movie; always labelled "TV movie"),
          video (direct-to-video feature), short
  TV    : tvSeries, tvMiniSeries, tvEpisode, tvSpecial, tvShort

The split changes browsing, search and ranking only: every watched entry and
every piece of enrichment stays exactly where it is. The media filter is
applied BEFORE anchors are selected and candidates are ranked (like the
watched-status selector, which is a separate control: "all" there means all
watch statuses within the chosen media view).
"""
from __future__ import annotations

FILMS = "films"
TV = "tv"
VALID_MEDIA = (FILMS, TV)
ANY_MEDIA = "any"          # catalog-wide search only -- never a ranking or shortlist scope

FILM_TYPES = ("movie", "tvMovie", "video", "short")
TV_TYPES = ("tvSeries", "tvMiniSeries", "tvEpisode", "tvSpecial", "tvShort")

TYPE_LABELS = {
    "movie": "Film", "tvMovie": "TV movie", "video": "Video", "short": "Short film",
    "tvSeries": "TV series", "tvMiniSeries": "TV miniseries", "tvEpisode": "TV episode",
    "tvSpecial": "TV special", "tvShort": "TV short",
}
TYPE_PLURALS = {
    "movie": "films", "tvMovie": "TV movies", "video": "videos", "short": "short films",
    "tvSeries": "TV series", "tvMiniSeries": "TV miniseries", "tvEpisode": "TV episodes",
    "tvSpecial": "TV specials", "tvShort": "TV shorts",
}
# Display order inside the TV view: series, then miniseries, then episodes.
TV_TYPE_ORDER = ("tvSeries", "tvMiniSeries", "tvEpisode", "tvSpecial", "tvShort")


class MediaError(ValueError):
    pass


def check_media(media: str, *, allow_any: bool = False) -> str:
    allowed = VALID_MEDIA + ((ANY_MEDIA,) if allow_any else ())
    if media not in allowed:
        raise MediaError(f"media must be one of {allowed}, got {media!r}")
    return media


def types_for(media: str) -> tuple[str, ...]:
    check_media(media)
    return FILM_TYPES if media == FILMS else TV_TYPES


def type_label(title_type: str | None) -> str:
    return TYPE_LABELS.get(title_type or "", title_type or "Unknown type")


def media_of(title_type: str | None) -> str | None:
    if title_type in FILM_TYPES:
        return FILMS
    if title_type in TV_TYPES:
        return TV
    return None


def tconsts_in_media(cur, media: str) -> set[str]:
    """Every tconst whose canonical IMDb type belongs to the media view."""
    cur.execute("SELECT tconst FROM core.titles WHERE title_type = ANY(%s)", (list(types_for(media)),))
    return {r[0] for r in cur.fetchall()}


def filter_tconsts_by_media(cur, tconsts: list[str], media: str) -> list[str]:
    """Order-preserving. Applied before status filtering, limiting and ranking."""
    cur.execute(
        "SELECT tconst FROM core.titles WHERE tconst = ANY(%s) AND title_type = ANY(%s)",
        (list(tconsts), list(types_for(media))),
    )
    keep = {r[0] for r in cur.fetchall()}
    return [t for t in tconsts if t in keep]


def media_counts(cur) -> dict:
    """Titles by media view and by canonical IMDb type, each split into
    watched / unwatched (watched = any watch_sessions row, as everywhere)."""
    from pilot.watched_membership import get_watched_tconsts

    watched = get_watched_tconsts(cur)
    cur.execute("SELECT tconst, title_type FROM core.titles")
    by_type: dict[str, dict] = {}
    for tconst, title_type in cur.fetchall():
        row = by_type.setdefault(title_type or "unknown", {"total": 0, "watched": 0, "unwatched": 0})
        row["total"] += 1
        row["watched" if tconst in watched else "unwatched"] += 1

    def roll(types):
        out = {"total": 0, "watched": 0, "unwatched": 0}
        for t in types:
            for k in out:
                out[k] += by_type.get(t, {}).get(k, 0)
        return out

    return {
        "films": {**roll(FILM_TYPES), "by_type": {t: by_type[t] | {"label": type_label(t), "plural": TYPE_PLURALS.get(t, t)} for t in FILM_TYPES if t in by_type}},
        "tv": {**roll(TV_TYPES), "by_type": {t: by_type[t] | {"label": type_label(t), "plural": TYPE_PLURALS.get(t, t)} for t in TV_TYPE_ORDER if t in by_type}},
        "other_types": {t: v for t, v in by_type.items() if t not in FILM_TYPES and t not in TV_TYPES},
        "all_titles": sum(v["total"] for v in by_type.values()),
    }

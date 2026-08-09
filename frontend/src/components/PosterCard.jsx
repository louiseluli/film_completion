import React, { useState } from "react";
import { Link } from "react-router-dom";
import { markWatched, markUnwatched } from "../api";

/**
 * Poster-forward film card: full poster image, title + rating below,
 * optional genre chips, optional watched-toggle overlay, optional match
 * reason caption. Used both in responsive grids (DiscoverPage) and fixed-
 * width horizontal-scroll rows (RecommendationRow) — the poster area uses
 * aspect-ratio sizing rather than a fixed height so it adapts to whatever
 * width its container gives it.
 *
 * Consolidated from what were previously two independent, near-identical
 * implementations (DiscoverPage's local FilmCard and RecommendationRow's
 * first-draft card) into one shared component.
 */
export default function PosterCard({
  film,
  onWatchedChange,
  matchReason,
  showGenres = true,
  className = "",
}) {
  const [toggling, setToggling] = useState(false);

  async function handleToggle(e) {
    e.preventDefault();
    e.stopPropagation();
    setToggling(true);
    try {
      const res = film.isWatched
        ? await markUnwatched(film.tconst)
        : await markWatched(film.tconst);
      onWatchedChange(film.tconst, res.isWatched);
    } catch {
      /* swallow — badge just won't change */
    } finally {
      setToggling(false);
    }
  }

  return (
    <Link
      to={`/title/${film.tconst}`}
      className={`group block bg-fc-card border border-fc-border rounded-lg overflow-hidden
                 hover:bg-fc-card-hover hover:border-fc-gold/30
                 transition-all duration-200 animate-fade-in-up ${className}`}
    >
      <div className="relative aspect-[2/3] w-full">
        {film.posterUrl ? (
          <img
            src={film.posterUrl}
            alt=""
            className="w-full h-full object-cover group-hover:scale-105 transition-transform duration-200"
            loading="lazy"
          />
        ) : (
          <div className="w-full h-full flex items-center justify-center p-3 bg-fc-bg-sec text-fc-text-sec/30">
            <span className="text-4xl">🎬</span>
          </div>
        )}
        {onWatchedChange && (
          <button
            onClick={handleToggle}
            disabled={toggling}
            className={`absolute top-2 right-2 w-7 h-7 rounded-full flex items-center justify-center text-xs transition-all cursor-pointer ${
              film.isWatched
                ? "bg-fc-green/90 text-white"
                : "bg-black/50 text-white/60 hover:bg-black/70 hover:text-white"
            }`}
            title={film.isWatched ? "Mark unwatched" : "Mark watched"}
          >
            {toggling ? "…" : film.isWatched ? "✓" : "○"}
          </button>
        )}
      </div>

      <div className="p-3">
        <h3 className="font-display text-sm text-fc-text group-hover:text-fc-gold transition-colors line-clamp-2">
          {film.primaryTitle}
        </h3>
        <p className="text-xs text-fc-text-sec mt-1">
          {film.startYear || "—"}
          {film.averageRating != null && (
            <span className="ml-2">
              <span className="text-fc-amber">★</span> {film.averageRating}
            </span>
          )}
          {film.numVotes != null && (
            <span className="ml-1 text-fc-text-sec/50">
              ({film.numVotes.toLocaleString()})
            </span>
          )}
        </p>
        {showGenres && film.genres && film.genres.length > 0 && (
          <div className="flex flex-wrap gap-1 mt-1.5">
            {film.genres.slice(0, 3).map(g => (
              <span
                key={g}
                className="text-[10px] bg-fc-bg-sec border border-fc-border rounded px-1.5 py-0.5 text-fc-text-sec"
              >
                {g}
              </span>
            ))}
          </div>
        )}
        {matchReason && (
          <p className="text-[10px] text-fc-gold/70 mt-1.5 line-clamp-2 leading-tight">
            {matchReason}
          </p>
        )}
      </div>
    </Link>
  );
}

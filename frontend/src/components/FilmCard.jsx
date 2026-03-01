import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { markWatched, markUnwatched } from "../api";

/**
 * Individual film card used in FilmographyGrid.
 * Shows watched/unseen badge, rating, year, genres,
 * and optional per-person roles when used in intersection view.
 *
 * If `onWatchedChange` is provided, a toggle button lets the user
 * mark / unmark the film as watched directly from the card.
 */
export default function FilmCard({ film, showPersonRoles, onWatchedChange }) {
  const navigate = useNavigate();
  const [toggling, setToggling] = useState(false);

  async function handleToggle(e) {
    e.stopPropagation(); // don't navigate to title detail
    setToggling(true);
    try {
      const res = film.isWatched
        ? await markUnwatched(film.tconst)
        : await markWatched(film.tconst);
      if (onWatchedChange) onWatchedChange(film.tconst, res.isWatched);
    } catch {
      // silently fail — the badge won't change
    } finally {
      setToggling(false);
    }
  }

  return (
    <div
      onClick={() => navigate(`/title/${film.tconst}`)}
      role="link"
      tabIndex={0}
      onKeyDown={e => e.key === "Enter" && navigate(`/title/${film.tconst}`)}
      className="group bg-fc-card border border-fc-border rounded-lg overflow-hidden
                 hover:bg-fc-card-hover hover:border-fc-gold/30
                 transition-all duration-200 animate-fade-in-up block cursor-pointer"
    >
      <div className={`flex ${film.posterUrl ? "gap-3" : ""}`}>
        {/* Poster thumbnail */}
        {film.posterUrl && (
          <div className="flex-shrink-0 w-16 min-h-[96px]">
            <img
              src={film.posterUrl}
              alt=""
              className="w-full h-full object-cover"
              loading="lazy"
            />
          </div>
        )}

        <div className="flex-1 min-w-0 p-4">
          {/* Top row: toggle badge + year + type */}
          <div className="flex items-start justify-between gap-2 mb-2">
            {onWatchedChange ? (
              <button
                onClick={handleToggle}
                disabled={toggling}
                className={`text-[10px] font-medium px-2 py-0.5 rounded transition-all
                       ${toggling ? "opacity-50 cursor-not-allowed" : "cursor-pointer"}
                       ${
                         film.isWatched
                           ? "bg-fc-gold/20 text-fc-gold hover:bg-fc-red/20 hover:text-fc-red"
                           : "bg-fc-bg-sec text-fc-text-sec hover:bg-fc-gold/20 hover:text-fc-gold"
                       }`}
              >
                {toggling ? "…" : film.isWatched ? "✓ Watched" : "Not seen"}
              </button>
            ) : (
              <span
                className={`text-[10px] font-medium px-2 py-0.5 rounded ${
                  film.isWatched
                    ? "bg-fc-gold/20 text-fc-gold"
                    : "bg-fc-bg-sec text-fc-text-sec"
                }`}
              >
                {film.isWatched ? "✓ Watched" : "Not seen"}
              </span>
            )}
            <span className="text-xs text-fc-text-sec whitespace-nowrap">
              {film.startYear || "—"}
              {film.titleType && film.titleType !== "movie" && (
                <span className="ml-1.5 uppercase tracking-wider text-[10px] text-fc-text-sec/60">
                  {film.titleType}
                </span>
              )}
            </span>
          </div>

          {/* Title */}
          <h3 className="font-display text-base text-fc-text group-hover:text-fc-gold transition-colors line-clamp-2 mb-1">
            {film.primaryTitle}
          </h3>
          {film.originalTitle && film.originalTitle !== film.primaryTitle && (
            <p className="text-xs text-fc-text-sec italic truncate mb-2">
              {film.originalTitle}
            </p>
          )}

          {/* Rating */}
          {film.averageRating != null && (
            <div className="flex items-center gap-1 text-sm mb-2">
              <span className="text-fc-amber">★</span>
              <span className="text-fc-text font-medium">
                {film.averageRating}
              </span>
              {film.numVotes != null && (
                <span className="text-xs text-fc-text-sec ml-1">
                  ({film.numVotes.toLocaleString()})
                </span>
              )}
            </div>
          )}

          {/* Genres */}
          {film.genres?.length > 0 && (
            <div className="flex flex-wrap gap-1 mb-2">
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

          {/* Roles (single-person filmography) */}
          {!showPersonRoles && film.roles?.length > 0 && (
            <div className="text-xs text-fc-text-sec mt-1">
              {film.roles.map((r, i) => (
                <span key={i}>
                  {i > 0 && " · "}
                  <span className="capitalize">{r.category}</span>
                  {r.characters && r.characters !== "\\N" && (
                    <span className="text-fc-gold/60 ml-0.5">
                      ({r.characters.replace(/[\[\]"]/g, "")})
                    </span>
                  )}
                </span>
              ))}
            </div>
          )}

          {/* Roles by person (intersection view) */}
          {showPersonRoles && film.rolesByPerson && (
            <div className="text-xs text-fc-text-sec mt-1 space-y-0.5">
              {Object.entries(film.rolesByPerson).map(([, roles]) =>
                roles.map((r, i) => (
                  <div key={i} className="capitalize">
                    {r.category}
                    {r.characters && r.characters !== "\\N" && (
                      <span className="text-fc-gold/60 ml-0.5">
                        ({r.characters.replace(/[\[\]"]/g, "")})
                      </span>
                    )}
                  </div>
                )),
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

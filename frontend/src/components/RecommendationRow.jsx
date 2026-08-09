import React from "react";
import PosterCard from "./PosterCard";

/**
 * A themed section of recommendations ("Because you watched…", "Hidden
 * gems", etc.) rendered as a horizontally scrolling row of poster cards.
 */
export default function RecommendationRow({ section }) {
  if (!section.films || section.films.length === 0) return null;

  return (
    <section className="space-y-3">
      <h2 className="font-display text-xl text-fc-text">{section.title}</h2>
      <div className="flex gap-4 overflow-x-auto pb-3 -mx-1 px-1">
        {section.films.map(film => (
          <PosterCard
            key={film.tconst}
            film={film}
            matchReason={film.matchReasons?.[0]}
            showGenres={false}
            className="flex-shrink-0 w-[140px]"
          />
        ))}
      </div>
    </section>
  );
}

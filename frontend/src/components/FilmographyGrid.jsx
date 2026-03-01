import React from "react";
import FilmCard from "./FilmCard";

export default function FilmographyGrid({
  films,
  showPersonRoles,
  onWatchedChange,
}) {
  if (!films || films.length === 0) {
    return (
      <div className="text-center py-12 text-fc-text-sec">
        <p className="text-lg">No films found</p>
        <p className="text-sm mt-1">Try adjusting the filters.</p>
      </div>
    );
  }

  return (
    <div>
      <p className="text-sm text-fc-text-sec mb-3">
        <span className="text-fc-gold font-medium">{films.length}</span> film
        {films.length !== 1 ? "s" : ""}
      </p>
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4 stagger">
        {films.map(film => (
          <FilmCard
            key={film.tconst}
            film={film}
            showPersonRoles={showPersonRoles}
            onWatchedChange={onWatchedChange}
          />
        ))}
      </div>
    </div>
  );
}

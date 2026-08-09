import React from "react";
import FilmCard from "./FilmCard";

// Movies first (the primary content), then progressively lesser formats.
// Anything not listed falls back to its raw titleType at the end.
const TYPE_ORDER = [
  "movie", "tvMovie", "tvMiniSeries", "tvSeries",
  "short", "tvShort", "video", "videoGame", "tvSpecial", "tvPilot", "tvEpisode",
];
const TYPE_LABELS = {
  movie: "Movies",
  tvMovie: "TV Movies",
  tvMiniSeries: "Mini-Series",
  tvSeries: "TV Series",
  short: "Shorts",
  tvShort: "TV Shorts",
  video: "Videos",
  videoGame: "Video Games",
  tvSpecial: "TV Specials",
  tvPilot: "TV Pilots",
  tvEpisode: "TV Episodes",
};

function groupByType(films) {
  const buckets = new Map();
  for (const film of films) {
    const key = film.titleType || "movie";
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(film);
  }
  const ordered = [...TYPE_ORDER.filter(t => buckets.has(t)),
                   ...[...buckets.keys()].filter(t => !TYPE_ORDER.includes(t))];
  return ordered.map(type => ({
    type,
    label: TYPE_LABELS[type] || type,
    films: buckets.get(type),
  }));
}

function FilmGrid({ films, showPersonRoles, onWatchedChange }) {
  return (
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
  );
}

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

  const groups = groupByType(films);
  // Only one type present (e.g. the "Movie" filter is active) — a single
  // section header would just repeat the count with no new information.
  const showGroupHeaders = groups.length > 1;

  return (
    <div>
      <p className="text-sm text-fc-text-sec mb-3">
        <span className="text-fc-gold font-medium">{films.length}</span> film
        {films.length !== 1 ? "s" : ""}
      </p>
      {showGroupHeaders ? (
        <div className="space-y-8">
          {groups.map(({ type, label, films: groupFilms }) => (
            <div key={type}>
              <h3 className="text-sm font-medium text-fc-text-sec mb-3 flex items-center gap-2">
                {label}
                <span className="text-fc-text-sec/50">({groupFilms.length})</span>
              </h3>
              <FilmGrid
                films={groupFilms}
                showPersonRoles={showPersonRoles}
                onWatchedChange={onWatchedChange}
              />
            </div>
          ))}
        </div>
      ) : (
        <FilmGrid films={films} showPersonRoles={showPersonRoles} onWatchedChange={onWatchedChange} />
      )}
    </div>
  );
}

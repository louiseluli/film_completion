import React, { useState, useEffect, useRef } from "react";
import { getGenres } from "../api";

const TYPE_PRESETS = [
  { titleType: null, excludeTypes: "tvEpisode,tvSeries,tvSpecial", label: "Films" },
  { titleType: null, excludeTypes: null, label: "All" },
  { titleType: "movie", excludeTypes: null, label: "Movie" },
  { titleType: "tvMovie", excludeTypes: null, label: "TV Movie" },
  { titleType: "short", excludeTypes: null, label: "Short" },
  { titleType: "video", excludeTypes: null, label: "Video" },
  { titleType: "tvMiniSeries", excludeTypes: null, label: "Mini-Series" },
];

const SORT_OPTIONS = [
  { value: "year", label: "Year" },
  { value: "title", label: "Title" },
  { value: "rating", label: "Rating" },
];

export default function FilterPanel({ filters, onChange }) {
  const [allGenres, setAllGenres] = useState([]);
  const [genreOpen, setGenreOpen] = useState(false);
  const genreRef = useRef(null);

  useEffect(() => {
    getGenres()
      .then(d => setAllGenres(d.genres || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    function handleClick(e) {
      if (genreRef.current && !genreRef.current.contains(e.target)) {
        setGenreOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  const selectedGenres = filters.genres
    ? filters.genres
        .split(",")
        .map(g => g.trim())
        .filter(Boolean)
    : [];

  function toggleGenre(genre) {
    const next = selectedGenres.includes(genre)
      ? selectedGenres.filter(g => g !== genre)
      : [...selectedGenres, genre];
    onChange({ ...filters, genres: next.length > 0 ? next.join(",") : null });
  }

  function update(key, value) {
    onChange({ ...filters, [key]: value });
  }

  return (
    <div className="bg-fc-card border border-fc-border rounded-lg p-4 space-y-4">
      <h3 className="text-sm font-semibold text-fc-text-sec uppercase tracking-wider">
        Filters
      </h3>

      {/* Watched status */}
      <div>
        <label className="text-xs text-fc-text-sec block mb-1.5">Status</label>
        <div className="flex gap-1">
          {[
            { val: null, label: "All" },
            { val: true, label: "Watched" },
            { val: false, label: "Unwatched" },
          ].map(({ val, label }) => (
            <button
              key={label}
              onClick={() => update("watchedOnly", val)}
              className={`flex-1 text-xs py-1.5 px-2 rounded transition-colors ${
                filters.watchedOnly === val
                  ? "bg-fc-gold/20 text-fc-gold border border-fc-gold/30"
                  : "bg-fc-bg-sec text-fc-text-sec border border-fc-border hover:bg-fc-card-hover"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {/* Title type */}
      <div>
        <label className="text-xs text-fc-text-sec block mb-1.5">Type</label>
        <div className="flex flex-wrap gap-1">
          {TYPE_PRESETS.map(preset => {
            const isActive =
              filters.titleType === preset.titleType &&
              filters.excludeTypes === preset.excludeTypes;
            return (
              <button
                key={preset.label}
                onClick={() =>
                  onChange({
                    ...filters,
                    titleType: preset.titleType,
                    excludeTypes: preset.excludeTypes,
                  })
                }
                className={`text-xs py-1 px-2 rounded transition-colors ${
                  isActive
                    ? "bg-fc-gold/20 text-fc-gold border border-fc-gold/30"
                    : "bg-fc-bg-sec text-fc-text-sec border border-fc-border hover:bg-fc-card-hover"
                }`}
              >
                {preset.label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Year range */}
      <div className="grid grid-cols-2 gap-2">
        <div>
          <label className="text-xs text-fc-text-sec block mb-1.5">
            From year
          </label>
          <input
            type="number"
            min="1888"
            max="2030"
            value={filters.yearFrom || ""}
            onChange={e =>
              update(
                "yearFrom",
                e.target.value ? parseInt(e.target.value) : null,
              )
            }
            placeholder="1888"
            className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                       text-sm text-fc-text placeholder:text-fc-text-sec/40
                       focus:outline-none focus:border-fc-gold/50"
          />
        </div>
        <div>
          <label className="text-xs text-fc-text-sec block mb-1.5">
            To year
          </label>
          <input
            type="number"
            min="1888"
            max="2030"
            value={filters.yearTo || ""}
            onChange={e =>
              update("yearTo", e.target.value ? parseInt(e.target.value) : null)
            }
            placeholder="2026"
            className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                       text-sm text-fc-text placeholder:text-fc-text-sec/40
                       focus:outline-none focus:border-fc-gold/50"
          />
        </div>
      </div>

      {/* Genres */}
      <div ref={genreRef} className="relative">
        <label className="text-xs text-fc-text-sec block mb-1.5">Genres</label>
        {selectedGenres.length > 0 && (
          <div className="flex flex-wrap gap-1 mb-1.5">
            {selectedGenres.map(g => (
              <span
                key={g}
                onClick={() => toggleGenre(g)}
                className="text-[10px] bg-fc-gold/20 text-fc-gold rounded px-1.5 py-0.5
                           cursor-pointer hover:bg-fc-red/20 hover:text-fc-red transition-colors"
              >
                {g} ✕
              </span>
            ))}
          </div>
        )}
        <button
          onClick={() => setGenreOpen(!genreOpen)}
          type="button"
          className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                     text-sm text-left text-fc-text-sec/60 hover:border-fc-gold/30 transition-colors"
        >
          {selectedGenres.length > 0
            ? `${selectedGenres.length} selected`
            : "Select genres…"}
        </button>
        {genreOpen && allGenres.length > 0 && (
          <div
            className="absolute z-50 left-0 right-0 mt-1 bg-fc-card border border-fc-border
                          rounded-lg shadow-xl max-h-48 overflow-auto"
          >
            {allGenres.map(g => (
              <button
                key={g}
                type="button"
                onClick={() => toggleGenre(g)}
                className={`w-full text-left px-3 py-1.5 text-xs transition-colors ${
                  selectedGenres.includes(g)
                    ? "bg-fc-gold/20 text-fc-gold"
                    : "text-fc-text-sec hover:bg-fc-card-hover"
                }`}
              >
                {g}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Sort */}
      <div className="grid grid-cols-2 gap-2">
        <div>
          <label className="text-xs text-fc-text-sec block mb-1.5">
            Sort by
          </label>
          <select
            value={filters.sortBy || "year"}
            onChange={e => update("sortBy", e.target.value)}
            className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                       text-sm text-fc-text focus:outline-none focus:border-fc-gold/50"
          >
            {SORT_OPTIONS.map(s => (
              <option key={s.value} value={s.value}>
                {s.label}
              </option>
            ))}
          </select>
        </div>
        <div>
          <label className="text-xs text-fc-text-sec block mb-1.5">Order</label>
          <select
            value={filters.sortOrder || "asc"}
            onChange={e => update("sortOrder", e.target.value)}
            className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                       text-sm text-fc-text focus:outline-none focus:border-fc-gold/50"
          >
            <option value="asc">Ascending</option>
            <option value="desc">Descending</option>
          </select>
        </div>
      </div>

      {/* Reset */}
      <button
        onClick={() =>
          onChange({
            watchedOnly: null,
            titleType: null,
            excludeTypes: "tvEpisode,tvSeries,tvSpecial",
            excludeGenres: "Documentary",
            yearFrom: null,
            yearTo: null,
            genres: null,
            sortBy: "year",
            sortOrder: "asc",
          })
        }
        className="w-full text-xs text-fc-text-sec hover:text-fc-text py-1.5 transition-colors"
      >
        Reset filters
      </button>
    </div>
  );
}

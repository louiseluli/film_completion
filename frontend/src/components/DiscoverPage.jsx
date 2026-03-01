import React, { useState, useEffect, useRef, useCallback } from "react";
import { Link } from "react-router-dom";
import {
  discover,
  getGenres,
  searchPerson,
  searchKeywords,
  markWatched,
  markUnwatched,
} from "../api";

const SORT_OPTIONS = [
  { value: "rating", label: "Rating" },
  { value: "year", label: "Year" },
  { value: "votes", label: "Popularity" },
  { value: "title", label: "Title" },
];

function FilmCard({ film, onWatchedChange }) {
  const [toggling, setToggling] = useState(false);

  const handleToggle = async (e) => {
    e.preventDefault();
    e.stopPropagation();
    setToggling(true);
    try {
      if (film.isWatched) {
        await markUnwatched(film.tconst);
        onWatchedChange(film.tconst, false);
      } else {
        await markWatched(film.tconst);
        onWatchedChange(film.tconst, true);
      }
    } catch {
      /* swallow */
    } finally {
      setToggling(false);
    }
  };

  return (
    <Link
      to={`/title/${film.tconst}`}
      className="group bg-fc-card border border-fc-border rounded-lg overflow-hidden
                 hover:bg-fc-card-hover hover:border-fc-gold/30
                 transition-all duration-200 animate-fade-in-up block"
    >
      {/* Poster */}
      <div className="relative">
        {film.posterUrl ? (
          <img
            src={film.posterUrl}
            alt=""
            className="w-full h-64 object-cover"
            loading="lazy"
          />
        ) : (
          <div className="w-full h-64 bg-fc-bg-sec flex items-center justify-center text-fc-text-sec/30">
            <span className="text-4xl">🎬</span>
          </div>
        )}
        {/* Watched badge */}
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
        {film.genres && film.genres.length > 0 && (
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
      </div>
    </Link>
  );
}

function PersonChipInput({ selected, onAdd, onRemove }) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState([]);
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  const abortRef = useRef(null);

  useEffect(() => {
    function handleClick(e) {
      if (ref.current && !ref.current.contains(e.target)) setOpen(false);
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  useEffect(() => {
    if (query.length < 2) {
      setResults([]);
      setOpen(false);
      return;
    }
    if (abortRef.current) abortRef.current.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;

    const timer = setTimeout(() => {
      searchPerson(query, ctrl.signal)
        .then(d => {
          setResults(d.results || []);
          setOpen(true);
        })
        .catch(() => {});
    }, 250);

    return () => clearTimeout(timer);
  }, [query]);

  return (
    <div ref={ref} className="relative">
      <label className="text-xs text-fc-text-sec block mb-1.5">People</label>
      <div className="flex flex-wrap gap-1 mb-1.5">
        {selected.map(p => (
          <span
            key={p.nconst}
            className="text-xs bg-fc-gold/20 text-fc-gold rounded px-2 py-0.5 flex items-center gap-1"
          >
            {p.name}
            <button
              onClick={() => onRemove(p.nconst)}
              className="hover:text-fc-red transition-colors cursor-pointer"
            >
              ✕
            </button>
          </span>
        ))}
      </div>
      <input
        type="text"
        value={query}
        onChange={e => setQuery(e.target.value)}
        placeholder="Search for actor/director…"
        className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                   text-sm text-fc-text placeholder:text-fc-text-sec/40
                   focus:outline-none focus:border-fc-gold/50"
      />
      {open && results.length > 0 && (
        <div className="absolute z-50 left-0 right-0 mt-1 bg-fc-card border border-fc-border rounded-lg shadow-xl max-h-48 overflow-auto">
          {results.map(r => (
            <button
              key={r.nconst}
              onClick={() => {
                onAdd({ nconst: r.nconst, name: r.primaryName || r.name });
                setQuery("");
                setOpen(false);
              }}
              className="w-full text-left px-3 py-1.5 text-xs text-fc-text-sec hover:bg-fc-card-hover transition-colors cursor-pointer"
            >
              {r.primaryName || r.name}
              {r.knownFor && (
                <span className="text-fc-text-sec/50 ml-2">{r.knownFor}</span>
              )}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function KeywordInput({ selected, onAdd, onRemove }) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState([]);
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  const abortRef = useRef(null);

  useEffect(() => {
    function handleClick(e) {
      if (ref.current && !ref.current.contains(e.target)) setOpen(false);
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  useEffect(() => {
    if (query.length < 2) {
      setResults([]);
      setOpen(false);
      return;
    }
    if (abortRef.current) abortRef.current.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;

    const timer = setTimeout(() => {
      searchKeywords(query, ctrl.signal)
        .then(d => {
          setResults(d || []);
          setOpen(true);
        })
        .catch(() => {});
    }, 250);

    return () => clearTimeout(timer);
  }, [query]);

  return (
    <div ref={ref} className="relative">
      <label className="text-xs text-fc-text-sec block mb-1.5">Keywords</label>
      <div className="flex flex-wrap gap-1 mb-1.5">
        {selected.map(kw => (
          <span
            key={kw}
            className="text-xs bg-purple-500/20 text-purple-400 rounded px-2 py-0.5 flex items-center gap-1"
          >
            {kw}
            <button
              onClick={() => onRemove(kw)}
              className="hover:text-fc-red transition-colors cursor-pointer"
            >
              ✕
            </button>
          </span>
        ))}
      </div>
      <input
        type="text"
        value={query}
        onChange={e => setQuery(e.target.value)}
        placeholder="Search keywords (e.g., heist, time travel)…"
        className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                   text-sm text-fc-text placeholder:text-fc-text-sec/40
                   focus:outline-none focus:border-fc-gold/50"
      />
      {open && results.length > 0 && (
        <div className="absolute z-50 left-0 right-0 mt-1 bg-fc-card border border-fc-border rounded-lg shadow-xl max-h-48 overflow-auto">
          {results.map(r => (
            <button
              key={r.keywordId}
              onClick={() => {
                onAdd(r.keyword);
                setQuery("");
                setOpen(false);
              }}
              className="w-full text-left px-3 py-1.5 text-xs text-fc-text-sec hover:bg-fc-card-hover transition-colors cursor-pointer"
            >
              {r.keyword}
              <span className="text-fc-text-sec/50 ml-2">({r.titleCount} titles)</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export default function DiscoverPage() {
  const [allGenres, setAllGenres] = useState([]);
  const [selectedGenres, setSelectedGenres] = useState([]);
  const [selectedKeywords, setSelectedKeywords] = useState([]);
  const [selectedPersons, setSelectedPersons] = useState([]);
  const [yearFrom, setYearFrom] = useState(null);
  const [yearTo, setYearTo] = useState(null);
  const [ratingMin, setRatingMin] = useState(null);
  const [votesMin, setVotesMin] = useState(500);
  const [sortBy, setSortBy] = useState("rating");
  const [sortOrder, setSortOrder] = useState("desc");
  const [watchedOnly, setWatchedOnly] = useState(false);
  const [mood, setMood] = useState("");
  const [results, setResults] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [hasSearched, setHasSearched] = useState(false);

  useEffect(() => {
    document.title = "Discover — Film Completion";
    getGenres()
      .then(d => setAllGenres(d.genres || []))
      .catch(() => {});
    return () => { document.title = "Film Completion"; };
  }, []);

  const handleSearch = useCallback(async () => {
    setLoading(true);
    setError(null);
    setHasSearched(true);
    try {
      const filters = {
        genres: selectedGenres.length > 0 ? selectedGenres.join(",") : null,
        keywords: selectedKeywords.length > 0 ? selectedKeywords.join(",") : null,
        persons: selectedPersons.length > 0 ? selectedPersons.map(p => p.nconst).join(",") : null,
        yearFrom,
        yearTo,
        ratingMin,
        votesMin,
        sortBy,
        sortOrder,
        watchedOnly,
        mood: mood || null,
        titleType: "movie,tvMovie",
        excludeGenres: "Documentary",
        limit: 100,
      };
      const data = await discover(filters);
      setResults(data);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [selectedGenres, selectedKeywords, selectedPersons, yearFrom, yearTo, ratingMin, votesMin, sortBy, sortOrder, watchedOnly, mood]);

  const handleWatchedChange = useCallback((tconst, isWatched) => {
    setResults(prev => {
      if (!prev) return prev;
      const films = prev.films.map(f =>
        f.tconst === tconst ? { ...f, isWatched } : f
      );
      return { ...prev, films };
    });
  }, []);

  const handleReset = () => {
    setSelectedGenres([]);
    setSelectedKeywords([]);
    setSelectedPersons([]);
    setYearFrom(null);
    setYearTo(null);
    setRatingMin(null);
    setVotesMin(500);
    setSortBy("rating");
    setSortOrder("desc");
    setWatchedOnly(false);  // default: show unwatched
    setMood("");
    setResults(null);
    setHasSearched(false);
  };

  const toggleGenre = (genre) => {
    setSelectedGenres(prev =>
      prev.includes(genre) ? prev.filter(g => g !== genre) : [...prev, genre]
    );
  };

  return (
    <div className="space-y-6 max-w-7xl mx-auto animate-fade-in-up">
      <div>
        <h1 className="font-display text-3xl text-fc-text">Discover Movies</h1>
        <p className="text-sm text-fc-text-sec mt-1">
          Search for movies by genre, keywords, people, year, and rating.
        </p>
      </div>

      <div className="flex flex-col lg:flex-row gap-6">
        {/* Search Panel */}
        <aside className="lg:w-80 flex-shrink-0">
          <div className="bg-fc-card border border-fc-border rounded-xl p-5 space-y-5 sticky top-20">
            {/* Genres */}
            <div>
              <label className="text-xs text-fc-text-sec block mb-1.5">Genres</label>
              <div className="flex flex-wrap gap-1">
                {allGenres.filter(g => g !== "Documentary").map(g => (
                  <button
                    key={g}
                    onClick={() => toggleGenre(g)}
                    className={`text-xs py-1 px-2 rounded transition-colors cursor-pointer ${
                      selectedGenres.includes(g)
                        ? "bg-fc-gold/20 text-fc-gold border border-fc-gold/30"
                        : "bg-fc-bg-sec text-fc-text-sec border border-fc-border hover:bg-fc-card-hover"
                    }`}
                  >
                    {g}
                  </button>
                ))}
              </div>
            </div>

            {/* Keywords */}
            <KeywordInput
              selected={selectedKeywords}
              onAdd={kw => !selectedKeywords.includes(kw) && setSelectedKeywords(prev => [...prev, kw])}
              onRemove={kw => setSelectedKeywords(prev => prev.filter(k => k !== kw))}
            />

            {/* People */}
            <PersonChipInput
              selected={selectedPersons}
              onAdd={p => !selectedPersons.find(x => x.nconst === p.nconst) && setSelectedPersons(prev => [...prev, p])}
              onRemove={nconst => setSelectedPersons(prev => prev.filter(p => p.nconst !== nconst))}
            />

            {/* Year range */}
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="text-xs text-fc-text-sec block mb-1.5">From year</label>
                <input
                  type="number"
                  min="1888"
                  max="2030"
                  value={yearFrom || ""}
                  onChange={e => setYearFrom(e.target.value ? parseInt(e.target.value) : null)}
                  placeholder="1888"
                  className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                             text-sm text-fc-text placeholder:text-fc-text-sec/40
                             focus:outline-none focus:border-fc-gold/50"
                />
              </div>
              <div>
                <label className="text-xs text-fc-text-sec block mb-1.5">To year</label>
                <input
                  type="number"
                  min="1888"
                  max="2030"
                  value={yearTo || ""}
                  onChange={e => setYearTo(e.target.value ? parseInt(e.target.value) : null)}
                  placeholder="2026"
                  className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                             text-sm text-fc-text placeholder:text-fc-text-sec/40
                             focus:outline-none focus:border-fc-gold/50"
                />
              </div>
            </div>

            {/* Rating + Votes */}
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="text-xs text-fc-text-sec block mb-1.5">Min rating</label>
                <input
                  type="number"
                  min="0"
                  max="10"
                  step="0.5"
                  value={ratingMin || ""}
                  onChange={e => setRatingMin(e.target.value ? parseFloat(e.target.value) : null)}
                  placeholder="e.g. 7.0"
                  className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                             text-sm text-fc-text placeholder:text-fc-text-sec/40
                             focus:outline-none focus:border-fc-gold/50"
                />
              </div>
              <div>
                <label className="text-xs text-fc-text-sec block mb-1.5">Min votes</label>
                <input
                  type="number"
                  min="0"
                  value={votesMin || ""}
                  onChange={e => setVotesMin(e.target.value ? parseInt(e.target.value) : null)}
                  placeholder="1000"
                  className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                             text-sm text-fc-text placeholder:text-fc-text-sec/40
                             focus:outline-none focus:border-fc-gold/50"
                />
              </div>
            </div>

            {/* Sort */}
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="text-xs text-fc-text-sec block mb-1.5">Sort by</label>
                <select
                  value={sortBy}
                  onChange={e => setSortBy(e.target.value)}
                  className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                             text-sm text-fc-text focus:outline-none focus:border-fc-gold/50"
                >
                  {SORT_OPTIONS.map(s => (
                    <option key={s.value} value={s.value}>{s.label}</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="text-xs text-fc-text-sec block mb-1.5">Order</label>
                <select
                  value={sortOrder}
                  onChange={e => setSortOrder(e.target.value)}
                  className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                             text-sm text-fc-text focus:outline-none focus:border-fc-gold/50"
                >
                  <option value="desc">Descending</option>
                  <option value="asc">Ascending</option>
                </select>
              </div>
            </div>

            {/* Mood filter */}
            <div>
              <label className="text-xs text-fc-text-sec block mb-1.5">Mood / Vibe</label>
              <select
                value={mood}
                onChange={e => setMood(e.target.value)}
                className="w-full bg-fc-bg-sec border border-fc-border rounded px-2 py-1.5
                           text-sm text-fc-text focus:outline-none focus:border-fc-gold/50"
              >
                <option value="">Any mood</option>
                <option value="dark">Dark</option>
                <option value="uplifting">Uplifting</option>
                <option value="tense">Tense</option>
                <option value="funny">Funny</option>
                <option value="romantic">Romantic</option>
                <option value="scary">Scary</option>
              </select>
            </div>

            {/* Watched toggle */}
            <div>
              <label className="text-xs text-fc-text-sec block mb-1.5">Status</label>
              <div className="flex gap-1">
                {[
                  { val: null, label: "All" },
                  { val: false, label: "Unwatched" },
                  { val: true, label: "Watched" },
                ].map(({ val, label }) => (
                  <button
                    key={label}
                    onClick={() => setWatchedOnly(val)}
                    className={`flex-1 text-xs py-1.5 px-2 rounded transition-colors cursor-pointer ${
                      watchedOnly === val
                        ? "bg-fc-gold/20 text-fc-gold border border-fc-gold/30"
                        : "bg-fc-bg-sec text-fc-text-sec border border-fc-border hover:bg-fc-card-hover"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            {/* Search + Reset buttons */}
            <div className="flex gap-2">
              <button
                onClick={handleSearch}
                disabled={loading}
                className="flex-1 py-2 px-4 rounded-lg bg-fc-gold text-fc-bg font-semibold text-sm
                           hover:bg-fc-amber transition-colors disabled:opacity-50 cursor-pointer"
              >
                {loading ? "Searching…" : "🔍 Search"}
              </button>
              <button
                onClick={handleReset}
                className="py-2 px-3 rounded-lg bg-fc-bg-sec text-fc-text-sec border border-fc-border
                           hover:bg-fc-card-hover text-sm transition-colors cursor-pointer"
              >
                Reset
              </button>
            </div>
          </div>
        </aside>

        {/* Results */}
        <section className="flex-1">
          {error && (
            <div className="text-fc-red text-sm p-4 bg-fc-card border border-fc-border rounded-xl">
              Error: {error}
            </div>
          )}

          {!hasSearched && !loading && (
            <div className="flex flex-col items-center justify-center py-20 text-fc-text-sec/60">
              <span className="text-6xl mb-4">🔍</span>
              <p className="text-lg">Set your criteria and hit Search</p>
              <p className="text-sm mt-1">Combine genres, keywords, people, years, and more</p>
            </div>
          )}

          {loading && (
            <div className="flex items-center justify-center py-20 text-fc-text-sec animate-pulse">
              Searching…
            </div>
          )}

          {hasSearched && !loading && results && (
            <>
              <div className="flex items-center justify-between mb-4">
                <p className="text-sm text-fc-text-sec">
                  {results.total} results
                </p>
              </div>
              {results.films.length === 0 ? (
                <div className="text-center py-16 text-fc-text-sec">
                  <span className="text-4xl block mb-2">🤷</span>
                  <p>No movies found. Try broadening your search.</p>
                </div>
              ) : (
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-4">
                  {results.films.map(film => (
                    <FilmCard
                      key={film.tconst}
                      film={film}
                      onWatchedChange={handleWatchedChange}
                    />
                  ))}
                </div>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  );
}

import React, { useState, useEffect, useMemo, useCallback } from "react";
import { useSearchParams } from "react-router-dom";
import { getPerson, getIntersection, batchToggleWatched } from "../api";
import SearchBar from "./SearchBar";
import PersonChip from "./PersonChip";
import FilterPanel from "./FilterPanel";
import FilmographyGrid from "./FilmographyGrid";
import CompletionBar from "./CompletionBar";

const DEFAULT_FILTERS = {
  watchedOnly: null,
  titleType: null,
  excludeTypes: "tvEpisode,tvSeries,tvSpecial",
  excludeGenres: "Documentary",
  yearFrom: null,
  yearTo: null,
  genres: null,
  sortBy: "year",
  sortOrder: "asc",
};

export default function IntersectionView() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [persons, setPersons] = useState([]); // [{nconst, name, …}]
  const [data, setData] = useState(null);
  const [filters, setFilters] = useState(DEFAULT_FILTERS);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [batchLoading, setBatchLoading] = useState(false);

  // Restore persons from URL on initial mount
  useEffect(() => {
    const nconstsParam = searchParams.get("nconsts");
    if (!nconstsParam) return;
    const ids = nconstsParam.split(",").filter(Boolean);
    if (ids.length === 0) return;

    Promise.all(ids.map(nc => getPerson(nc).catch(() => null))).then(
      results => {
        const valid = results.filter(Boolean);
        if (valid.length > 0) setPersons(valid);
      },
    );
    // Only run on mount
  }, []); // eslint-disable-line

  // Stable serialisation of filters to avoid object-identity re-render loops
  const filtersKey = useMemo(() => JSON.stringify(filters), [filters]);
  // Stable serialisation of the selected nconst list — triggers new fetch
  // when the *identity* of any person changes, not just the count
  const nconstsKey = useMemo(
    () => persons.map(p => p.nconst).join(","),
    [persons],
  );

  // Sync URL with selected persons
  useEffect(() => {
    if (persons.length > 0) {
      setSearchParams({ nconsts: nconstsKey }, { replace: true });
    } else {
      setSearchParams({}, { replace: true });
    }
  }, [nconstsKey, persons.length, setSearchParams]);

  // Update browser tab title
  useEffect(() => {
    document.title =
      persons.length >= 2
        ? `${persons.map(p => p.name).join(" × ")} — Film Completion`
        : "Compare — Film Completion";
    return () => {
      document.title = "Film Completion";
    };
  }, [persons]);

  useEffect(() => {
    if (persons.length < 2) {
      setData(null);
      return;
    }
    setLoading(true);
    setError(null);

    const nconsts = nconstsKey.split(",");
    const parsed = JSON.parse(filtersKey);

    getIntersection(nconsts, parsed)
      .then(d => {
        setData(d);
        setLoading(false);
      })
      .catch(err => {
        setError(err.message);
        setLoading(false);
      });
  }, [nconstsKey, filtersKey, persons.length]);

  const handleSelect = useCallback(
    person => {
      if (persons.find(p => p.nconst === person.nconst)) return; // already added
      setPersons(prev => [...prev, person]);
    },
    [persons],
  );

  const handleRemove = useCallback(nconst => {
    setPersons(prev => prev.filter(p => p.nconst !== nconst));
  }, []);

  const handleFilterChange = useCallback(newFilters => {
    setFilters(newFilters);
  }, []);

  const handleWatchedChange = useCallback((tconst, isWatched) => {
    setData(prev => {
      if (!prev) return prev;
      const films = prev.films.map(f =>
        f.tconst === tconst ? { ...f, isWatched } : f,
      );
      const watched = films.filter(f => f.isWatched).length;
      return {
        ...prev,
        films,
        watched,
        unwatched: films.length - watched,
        total: films.length,
        completionPercent:
          films.length > 0
            ? Math.round((watched / films.length) * 1000) / 10
            : 0,
      };
    });
  }, []);

  const handleBatchMark = useCallback(
    async watched => {
      if (!data?.films) return;
      const tconsts = data.films
        .filter(f => f.isWatched !== watched)
        .map(f => f.tconst);
      if (tconsts.length === 0) return;
      setBatchLoading(true);
      try {
        await batchToggleWatched(tconsts, watched);
        setData(prev => {
          if (!prev) return prev;
          const films = prev.films.map(f => ({ ...f, isWatched: watched }));
          const w = watched ? films.length : 0;
          return {
            ...prev,
            films,
            watched: w,
            unwatched: films.length - w,
            total: films.length,
            completionPercent: films.length > 0 ? (watched ? 100 : 0) : 0,
          };
        });
      } catch {
        /* ignore */
      } finally {
        setBatchLoading(false);
      }
    },
    [data],
  );

  return (
    <div className="space-y-6 animate-fade-in-up">
      {/* Header */}
      <div>
        <h1 className="font-display text-3xl text-fc-text">
          Compare Filmographies
        </h1>
        <p className="text-sm text-fc-text-sec mt-1">
          Select two or more filmmakers to see which titles they share.
        </p>
      </div>

      {/* Search + selected chips */}
      <div className="space-y-3">
        <SearchBar placeholder="Add a filmmaker…" onSelect={handleSelect} />
        {persons.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {persons.map(p => (
              <PersonChip
                key={p.nconst}
                name={p.name}
                nconst={p.nconst}
                profileUrl={p.profileUrl}
                professions={p.professions}
                creditCount={p.creditCount}
                onRemove={handleRemove}
              />
            ))}
          </div>
        )}
        {persons.length === 1 && (
          <p className="text-sm text-fc-text-sec">
            Add at least one more person.
          </p>
        )}
      </div>

      {/* Results */}
      {persons.length >= 2 && (
        <>
          {error && (
            <div className="text-center py-8 text-fc-red text-sm">{error}</div>
          )}

          {data && (
            <div className="flex items-center gap-4 animate-fade-in-up">
              <div className="flex-1">
                <CompletionBar watched={data.watched} total={data.total} />
              </div>
              <div className="flex gap-2 flex-shrink-0">
                <button
                  onClick={() => handleBatchMark(true)}
                  disabled={batchLoading || data.unwatched === 0}
                  className="text-xs px-3 py-1.5 rounded bg-fc-gold/20 text-fc-gold border border-fc-gold/30
                             hover:bg-fc-gold/30 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                >
                  {batchLoading ? "…" : "Mark all watched"}
                </button>
                <button
                  onClick={() => handleBatchMark(false)}
                  disabled={batchLoading || data.watched === 0}
                  className="text-xs px-3 py-1.5 rounded bg-fc-bg-sec text-fc-text-sec border border-fc-border
                             hover:bg-fc-card-hover disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                >
                  {batchLoading ? "…" : "Clear all"}
                </button>
              </div>
            </div>
          )}

          <div className="flex flex-col lg:flex-row gap-6">
            <aside className="lg:w-64 flex-shrink-0">
              <FilterPanel filters={filters} onChange={handleFilterChange} />
            </aside>

            <section className="flex-1">
              {loading ? (
                <div className="flex items-center justify-center py-16 text-fc-text-sec animate-pulse">
                  Loading shared films…
                </div>
              ) : (
                <FilmographyGrid
                  films={data?.films || []}
                  showPersonRoles
                  onWatchedChange={handleWatchedChange}
                />
              )}
            </section>
          </div>
        </>
      )}
    </div>
  );
}

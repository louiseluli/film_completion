import React, { useState, useEffect, useMemo, useCallback } from "react";
import { useParams, Link } from "react-router-dom";
import {
  getPerson,
  getFilmography,
  batchToggleWatched,
  enrichPerson,
  enrichCinemorguePerson,
} from "../api";
import PersonCard from "./PersonCard";
import FilterPanel from "./FilterPanel";
import FilmographyGrid from "./FilmographyGrid";
import CompletionBar from "./CompletionBar";
import SearchBar from "./SearchBar";

function PersonDeathSection({ person, nconst, onRefresh }) {
  const [expanded, setExpanded] = useState(false);
  const [enriching, setEnriching] = useState(false);

  const deaths = person?.deaths || [];
  const categories = person?.deathCategories || [];
  const hasCinemorgue = deaths.length > 0 || categories.length > 0;

  const handleEnrich = async () => {
    setEnriching(true);
    try {
      // force=true once data already exists — otherwise "Refresh" was a
      // silent no-op, since the scraper always skipped already-scraped
      // pages regardless of what the button was labeled.
      await enrichCinemorguePerson(nconst, hasCinemorgue);
      if (onRefresh) onRefresh();
    } catch (e) {
      console.error("Cinemorgue person enrichment failed:", e);
    } finally {
      setEnriching(false);
    }
  };

  const deathDetails = person?.deathDetails;
  const DeathDetailLine = () =>
    deathDetails ? (
      <p className="text-xs text-fc-text-sec/70 -mt-1">
        {deathDetails.date && `Died ${deathDetails.date}`}
        {deathDetails.manner && ` · ${deathDetails.manner}`}
        {deathDetails.cause && ` (${deathDetails.cause})`}
      </p>
    ) : null;

  if (!hasCinemorgue) {
    return (
      <div className="bg-fc-card border border-fc-border rounded-xl p-6">
        <div className="flex items-center justify-between">
          <h2 className="font-display text-xl text-fc-text flex items-center gap-2">
            💀 Death Filmography
          </h2>
          <button
            onClick={handleEnrich}
            disabled={enriching}
            className="text-xs bg-fc-bg-sec border border-fc-border rounded-lg px-3 py-1.5 text-fc-text-sec hover:text-fc-gold hover:border-fc-gold/30 transition-colors cursor-pointer disabled:opacity-50"
          >
            {enriching ? "Searching…" : "Search Cinemorgue"}
          </button>
        </div>
        <DeathDetailLine />
        <p className="text-fc-text-sec text-sm mt-2">
          No death data yet. Click to search Cinemorgue wiki for this person's on-screen deaths.
        </p>
      </div>
    );
  }

  const displayCount = expanded ? deaths.length : 6;

  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-6 space-y-4">
      <div className="flex items-center justify-between">
        <h2 className="font-display text-xl text-fc-text flex items-center gap-2">
          💀 Death Filmography
          <span className="text-sm text-fc-text-sec font-normal">({deaths.length} deaths)</span>
        </h2>
        <button
          onClick={handleEnrich}
          disabled={enriching}
          className="text-xs bg-fc-bg-sec border border-fc-border rounded-lg px-3 py-1.5 text-fc-text-sec hover:text-fc-gold hover:border-fc-gold/30 transition-colors cursor-pointer disabled:opacity-50"
        >
          {enriching ? "Updating…" : "🔄 Refresh"}
        </button>
      </div>
      <DeathDetailLine />

      {/* Death categories */}
      {categories.length > 0 && (
        <div>
          <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/50 font-semibold mb-2">
            Causes of Death
          </h3>
          <div className="flex flex-wrap gap-1.5">
            {categories.map((cat, i) => (
              <span
                key={i}
                className="text-xs bg-red-500/10 text-red-400 border border-red-500/20 rounded px-2 py-0.5 capitalize"
              >
                {cat.category}
                {cat.count > 1 && (
                  <span className="ml-1 text-red-400/60">×{cat.count}</span>
                )}
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Individual deaths */}
      <div>
        <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/50 font-semibold mb-2">
          Film Deaths
        </h3>
        <div className="space-y-0">
          {deaths.slice(0, displayCount).map((d, i) => (
            <div key={i} className="flex items-start gap-3 py-2 border-b border-fc-border/20 last:border-0">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2 flex-wrap">
                  {d.tconst ? (
                    <Link
                      to={`/title/${d.tconst}`}
                      className="text-sm text-fc-text hover:text-fc-gold transition-colors font-medium"
                    >
                      {d.filmTitle || d.tconst}
                    </Link>
                  ) : (
                    <span className="text-sm text-fc-text font-medium">
                      {d.filmTitle || "Unknown film"}
                    </span>
                  )}
                  {d.filmYear && (
                    <span className="text-xs text-fc-text-sec/50">({d.filmYear})</span>
                  )}
                  {d.characterName && (
                    <span className="text-xs text-fc-text-sec/70">
                      as <em>{d.characterName}</em>
                    </span>
                  )}
                </div>
                {d.deathDescription && (
                  <p className="text-xs text-fc-text-sec/60 mt-0.5 line-clamp-2">
                    {d.deathDescription}
                  </p>
                )}
              </div>
            </div>
          ))}
        </div>
        {deaths.length > 6 && (
          <button
            onClick={() => setExpanded(!expanded)}
            className="text-xs text-fc-gold hover:text-fc-amber mt-2 transition-colors cursor-pointer"
          >
            {expanded ? "Show less" : `Show all ${deaths.length} deaths`}
          </button>
        )}
      </div>
    </div>
  );
}

function PersonRelationsSection({ relations }) {
  if (!relations || relations.length === 0) return null;

  const grouped = relations.reduce((acc, r) => {
    (acc[r.typeLabel] ??= []).push(r);
    return acc;
  }, {});

  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-6">
      <h2 className="font-display text-xl text-fc-text mb-4">Family &amp; Connections</h2>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-3">
        {Object.entries(grouped).map(([typeLabel, items]) => (
          <div key={typeLabel}>
            <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/50 font-semibold mb-1.5">
              {typeLabel}{items.length > 1 ? "s" : ""}
            </h3>
            <div className="flex flex-wrap gap-1.5">
              {items.map((r, i) =>
                r.nconst ? (
                  <Link
                    key={i}
                    to={`/person/${r.nconst}`}
                    className="text-xs bg-fc-bg-sec border border-fc-border rounded-full px-2.5 py-1 text-fc-text hover:text-fc-gold hover:border-fc-gold/30 transition-colors"
                  >
                    {r.label}
                  </Link>
                ) : (
                  <span
                    key={i}
                    className="text-xs bg-fc-bg-sec border border-fc-border rounded-full px-2.5 py-1 text-fc-text-sec"
                  >
                    {r.label}
                  </span>
                ),
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function PersonAwardsSection({ awards }) {
  if (!awards || awards.length === 0) return null;
  const won = awards.filter(a => a.result === "won");
  const nominated = awards.filter(a => a.result === "nominated");

  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-6">
      <h2 className="font-display text-xl text-fc-text mb-4 flex items-center gap-2">
        Awards
        {won.length > 0 && (
          <span className="text-sm font-normal text-fc-gold">{won.length} won</span>
        )}
        {nominated.length > 0 && (
          <span className="text-sm font-normal text-fc-text-sec">· {nominated.length} nominated</span>
        )}
      </h2>
      <div className="space-y-2 max-h-80 overflow-y-auto">
        {won.map((a, i) => (
          <div key={`won-${i}`} className="flex items-center gap-2 text-sm">
            <span className="text-fc-gold flex-shrink-0">&#9733;</span>
            <span className="text-fc-text">{a.award}</span>
            {a.year && <span className="text-fc-text-sec text-xs ml-auto flex-shrink-0">{a.year}</span>}
          </div>
        ))}
        {nominated.map((a, i) => (
          <div key={`nom-${i}`} className="flex items-center gap-2 text-sm">
            <span className="text-fc-text-sec/40 flex-shrink-0">&#9734;</span>
            <span className="text-fc-text-sec">{a.award}</span>
            {a.year && <span className="text-fc-text-sec/50 text-xs ml-auto flex-shrink-0">{a.year}</span>}
          </div>
        ))}
      </div>
    </div>
  );
}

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

export default function PersonPage() {
  const { nconst } = useParams();
  const [person, setPerson] = useState(null);
  const [data, setData] = useState(null);
  const [filters, setFilters] = useState(DEFAULT_FILTERS);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [batchLoading, setBatchLoading] = useState(false);
  const [enrichLoading, setEnrichLoading] = useState(false);

  // Serialize filters to a stable string for use as a dependency.
  // This avoids the infinite-re-render bug from using the `filters` object directly.
  const filtersKey = useMemo(() => JSON.stringify(filters), [filters]);

  // Update browser tab title
  useEffect(() => {
    if (person) document.title = `${person.name} — Film Completion`;
    return () => {
      document.title = "Film Completion";
    };
  }, [person]);

  // Fetch person info once when nconst changes
  useEffect(() => {
    setPerson(null);
    setData(null);
    setFilters(DEFAULT_FILTERS);
    setLoading(true);
    setError(null);

    getPerson(nconst)
      .then(setPerson)
      .catch(err => {
        setError(err.message);
        setLoading(false);
      });
  }, [nconst]);

  // Fetch filmography whenever nconst or filters change
  useEffect(() => {
    if (!nconst) return;
    setLoading(true);

    const parsed = JSON.parse(filtersKey);
    getFilmography(nconst, parsed)
      .then(d => {
        setData(d);
        setLoading(false);
      })
      .catch(err => {
        setError(err.message);
        setLoading(false);
      });
  }, [nconst, filtersKey]);

  const handleFilterChange = useCallback(newFilters => {
    setFilters(newFilters);
  }, []);

  const handleBatchMark = useCallback(
    async watched => {
      if (!data?.films?.length) return;
      const tconsts = data.films
        .filter(f => (watched ? !f.isWatched : f.isWatched))
        .map(f => f.tconst);
      if (!tconsts.length) return;
      setBatchLoading(true);
      try {
        await batchToggleWatched(tconsts, watched);
        setData(prev => {
          const films = prev.films.map(f =>
            tconsts.includes(f.tconst) ? { ...f, isWatched: watched } : f,
          );
          const w = films.filter(f => f.isWatched).length;
          return { ...prev, films, watched: w, unwatched: films.length - w };
        });
      } catch (err) {
        console.error("Batch toggle failed", err);
      } finally {
        setBatchLoading(false);
      }
    },
    [data],
  );

  const handleEnrich = useCallback(async () => {
    if (enrichLoading || !nconst) return;
    setEnrichLoading(true);
    try {
      await enrichPerson(nconst);
      const fresh = await getPerson(nconst);
      setPerson(fresh);
    } catch {
      /* swallow */
    } finally {
      setEnrichLoading(false);
    }
  }, [nconst, enrichLoading]);

  // Update local film state when watched status is toggled from a card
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

  if (error) {
    return (
      <div className="text-center py-20 text-fc-red">
        <p className="text-lg">Error</p>
        <p className="text-sm mt-1">{error}</p>
      </div>
    );
  }

  if (!person) {
    return (
      <div className="flex items-center justify-center py-20 text-fc-text-sec animate-pulse">
        Loading…
      </div>
    );
  }

  return (
    <div className="space-y-6 max-w-6xl mx-auto animate-fade-in-up">
      {/* Breadcrumb */}
      <nav className="text-xs text-fc-text-sec">
        <Link to="/" className="hover:text-fc-text transition-colors">
          Home
        </Link>
        <span className="mx-2">›</span>
        <span className="text-fc-text">{person.name}</span>
      </nav>

      {/* Header: search + person card */}
      <div className="flex flex-col lg:flex-row gap-6">
        <div className="flex-1 space-y-4">
          <SearchBar placeholder="Search another filmmaker…" />
          <PersonCard
            person={person}
            watched={data?.watched ?? 0}
            total={data?.total ?? 0}
            onEnrich={handleEnrich}
            enriching={enrichLoading}
            citizenship={person.citizenship}
          />
        </div>
      </div>

      {/* Death filmography */}
      <PersonDeathSection
        person={person}
        nconst={nconst}
        onRefresh={async () => {
          const fresh = await getPerson(nconst);
          setPerson(fresh);
        }}
      />

      {/* Family & connections, awards (Wikidata) */}
      <PersonRelationsSection relations={person.relations} />
      <PersonAwardsSection awards={person.awards} />

      {/* Completion bar + batch actions */}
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

      {/* Filters + grid */}
      <div className="flex flex-col lg:flex-row gap-6">
        <aside className="lg:w-64 flex-shrink-0">
          <FilterPanel filters={filters} onChange={handleFilterChange} />
        </aside>

        <section className="flex-1">
          {loading ? (
            <div className="flex items-center justify-center py-16 text-fc-text-sec animate-pulse">
              Loading filmography…
            </div>
          ) : (
            <FilmographyGrid
              films={data?.films || []}
              showPersonRoles={false}
              onWatchedChange={handleWatchedChange}
            />
          )}
        </section>
      </div>
    </div>
  );
}

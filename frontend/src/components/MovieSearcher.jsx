import React, { useState, useCallback, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { searchSemantic, buildSearchIndex } from "../api";

/**
 * Hybrid semantic movie search — "describe a movie and find it".
 *
 * Combines sentence-transformer embeddings with TMDB keyword matching,
 * person name matching, and year/decade detection for richer results.
 */
export default function MovieSearcher() {
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [searched, setSearched] = useState(false);
  const [watchedFilter, setWatchedFilter] = useState("all");
  const [queryAnalysis, setQueryAnalysis] = useState(null);
  const [usingSearchIndex, setUsingSearchIndex] = useState(false);
  const [indexBuilding, setIndexBuilding] = useState(false);
  const [indexMessage, setIndexMessage] = useState(null);
  const abortRef = useRef(null);

  const handleSearch = useCallback(async () => {
    if (query.trim().length < 3) return;

    if (abortRef.current) abortRef.current.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setLoading(true);
    setError(null);
    setSearched(true);

    try {
      const watchedOnly =
        watchedFilter === "watched"
          ? true
          : watchedFilter === "unwatched"
            ? false
            : null;

      const data = await searchSemantic(query, {
        n: 40,
        watchedOnly,
        signal: controller.signal,
      });
      setResults(data.results || []);
      setTotal(data.total || 0);
      setQueryAnalysis(data.queryAnalysis || null);
      setUsingSearchIndex(data.usingSearchIndex || false);
    } catch (err) {
      if (err.name !== "AbortError") {
        setError(err.message || "Search failed");
        setResults([]);
      }
    } finally {
      setLoading(false);
    }
  }, [query, watchedFilter]);

  const handleKeyDown = (e) => {
    if (e.key === "Enter") handleSearch();
  };

  const handleBuildIndex = useCallback(async () => {
    setIndexBuilding(true);
    setIndexMessage(null);
    try {
      const data = await buildSearchIndex();
      setIndexMessage(data.message || "Index built successfully!");
      setUsingSearchIndex(true);
    } catch (err) {
      setIndexMessage(`Error: ${err.message}`);
    } finally {
      setIndexBuilding(false);
    }
  }, []);

  return (
    <div className="animate-fade-in-up">
      <h1 className="font-display text-3xl text-fc-text mb-2">Movie Searcher</h1>
      <p className="text-fc-text-sec text-sm mb-6">
        Describe any movie in your own words — a plot, a vibe, a scene, an
        actor, a director — and we'll find the closest matches using AI
        embeddings, keyword matching, and cast/crew lookup.
      </p>

      {/* Search input */}
      <div className="flex gap-3 mb-4">
        <input
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder='e.g. "Leonardo DiCaprio movie about a diamond smuggler" or "1980s sci-fi with robots"'
          className="flex-1 bg-fc-card border border-fc-border rounded-lg px-4 py-3
                     text-fc-text placeholder:text-fc-text-sec/50
                     focus:outline-none focus:border-fc-gold/60 transition-colors"
        />
        <button
          onClick={handleSearch}
          disabled={loading || query.trim().length < 3}
          className="bg-fc-gold text-fc-bg font-medium px-6 py-3 rounded-lg
                     hover:bg-fc-amber transition-colors disabled:opacity-40 disabled:cursor-not-allowed
                     whitespace-nowrap"
        >
          {loading ? "Searching…" : "Search"}
        </button>
      </div>

      {/* Filter bar */}
      <div className="flex items-center gap-4 mb-4 text-sm">
        <span className="text-fc-text-sec">Show:</span>
        {["all", "unwatched", "watched"].map((f) => (
          <button
            key={f}
            onClick={() => setWatchedFilter(f)}
            className={`px-3 py-1 rounded-full border transition-colors capitalize ${
              watchedFilter === f
                ? "border-fc-gold text-fc-gold"
                : "border-fc-border text-fc-text-sec hover:text-fc-text hover:border-fc-text-sec"
            }`}
          >
            {f}
          </button>
        ))}
        {searched && !loading && (
          <span className="ml-auto text-fc-text-sec text-xs">
            Searched {total.toLocaleString()} titles
          </span>
        )}
      </div>

      {/* Query analysis */}
      {queryAnalysis && searched && !loading && (
        <div className="flex flex-wrap items-center gap-2 mb-4 text-xs">
          <span className="text-fc-text-sec/60">Analyzing:</span>
          {queryAnalysis.tokens?.length > 0 && (
            <span className="text-fc-text-sec/60">
              keywords [{queryAnalysis.tokens.join(", ")}]
            </span>
          )}
          {queryAnalysis.detectedPeople?.length > 0 && (
            <span className="text-blue-400/80">
              {queryAnalysis.detectedPeople.join(", ")}
            </span>
          )}
          {queryAnalysis.detectedYear && (
            <span className="text-emerald-400/80">
              {queryAnalysis.detectedYear[0] === queryAnalysis.detectedYear[1]
                ? queryAnalysis.detectedYear[0]
                : `${queryAnalysis.detectedYear[0]}–${queryAnalysis.detectedYear[1]}`}
            </span>
          )}
          {!usingSearchIndex && (
            <span className="text-fc-text-sec/40 ml-auto">
              basic embeddings ·{" "}
              <button
                onClick={handleBuildIndex}
                disabled={indexBuilding}
                className="underline hover:text-fc-gold transition-colors"
              >
                {indexBuilding ? "building…" : "build rich index"}
              </button>
            </span>
          )}
          {usingSearchIndex && (
            <span className="text-emerald-400/40 ml-auto">rich index ✓</span>
          )}
        </div>
      )}

      {/* Index build message */}
      {indexMessage && (
        <div className={`rounded-lg p-3 mb-4 text-sm ${
          indexMessage.startsWith("Error")
            ? "bg-red-500/10 border border-red-500/30 text-red-400"
            : "bg-emerald-500/10 border border-emerald-500/30 text-emerald-400"
        }`}>
          {indexMessage}
        </div>
      )}

      {/* Error */}
      {error && (
        <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 mb-6 text-red-400 text-sm">
          {error}
        </div>
      )}

      {/* Results */}
      {searched && !loading && results.length === 0 && !error && (
        <p className="text-fc-text-sec text-center py-12">
          No matches found. Try a different description.
        </p>
      )}

      <div className="space-y-2">
        {results.map((r, i) => (
          <div
            key={r.tconst}
            onClick={() => navigate(`/title/${r.tconst}`)}
            role="link"
            tabIndex={0}
            onKeyDown={(e) => e.key === "Enter" && navigate(`/title/${r.tconst}`)}
            className="group bg-fc-card border border-fc-border rounded-lg p-4
                       hover:bg-fc-card-hover hover:border-fc-gold/30
                       transition-all duration-200 cursor-pointer flex gap-4 items-start"
          >
            {/* Rank number */}
            <span className="text-fc-text-sec/40 font-mono text-sm w-6 pt-0.5 shrink-0 text-right">
              {i + 1}
            </span>

            {/* Poster */}
            {r.posterUrl && (
              <div className="flex-shrink-0 w-12 h-[72px] rounded overflow-hidden">
                <img
                  src={r.posterUrl}
                  alt=""
                  className="w-full h-full object-cover"
                  loading="lazy"
                />
              </div>
            )}

            {/* Title info */}
            <div className="flex-1 min-w-0">
              <div className="flex items-center gap-2">
                <h3 className="font-medium text-fc-text group-hover:text-fc-gold transition-colors truncate">
                  {r.primaryTitle}
                </h3>
                {r.isWatched && (
                  <span className="text-[10px] font-bold uppercase tracking-wider text-fc-gold bg-fc-gold/10 px-1.5 py-0.5 rounded shrink-0">
                    Seen
                  </span>
                )}
              </div>
              <div className="flex items-center gap-3 text-xs text-fc-text-sec mt-1 flex-wrap">
                {r.startYear && <span>{r.startYear}</span>}
                {r.runtimeMinutes && <span>{r.runtimeMinutes} min</span>}
                {r.averageRating && (
                  <span className="text-fc-gold">★ {r.averageRating}</span>
                )}
                {r.countries && r.countries.length > 0 && (
                  <span className="uppercase tracking-wide">
                    {r.countries.join(", ")}
                  </span>
                )}
                {r.genres && r.genres.length > 0 && (
                  <span className="truncate">{r.genres.join(", ")}</span>
                )}
              </div>

              {/* Overview */}
              {r.overview && (
                <p className="text-xs text-fc-text-sec/70 mt-1.5 line-clamp-2">
                  {r.overview}
                </p>
              )}

              {/* Match reasons: keywords, people, year */}
              {(r.matchedKeywords?.length > 0 || r.matchedPeople?.length > 0 || r.yearMatch) && (
                <div className="flex flex-wrap gap-1 mt-2">
                  {r.matchedKeywords?.map((kw) => (
                    <span
                      key={kw}
                      className="text-[10px] bg-fc-gold/10 text-fc-gold/80 px-1.5 py-0.5 rounded"
                    >
                      {kw}
                    </span>
                  ))}
                  {r.matchedPeople?.map((p, j) => (
                    <span
                      key={j}
                      className="text-[10px] bg-blue-500/10 text-blue-400/80 px-1.5 py-0.5 rounded"
                    >
                      {p.name} ({p.role})
                    </span>
                  ))}
                  {r.yearMatch && (
                    <span className="text-[10px] bg-emerald-500/10 text-emerald-400/80 px-1.5 py-0.5 rounded">
                      year match
                    </span>
                  )}
                </div>
              )}
            </div>

            {/* Similarity score */}
            <div className="shrink-0 text-right">
              <div className="text-fc-gold font-mono text-sm font-medium">
                {(r.similarity * 100).toFixed(1)}%
              </div>
              <div className="text-fc-text-sec/40 text-[10px]">match</div>
              {r.embeddingSimilarity !== undefined &&
                Math.abs(r.similarity - r.embeddingSimilarity) > 0.01 && (
                <div className="text-fc-text-sec/30 text-[9px] mt-0.5">
                  {(r.embeddingSimilarity * 100).toFixed(0)}% text
                </div>
              )}
            </div>
          </div>
        ))}
      </div>

      {/* Example queries */}
      {!searched && (
        <div className="mt-8">
          <h3 className="text-fc-text-sec text-sm font-medium mb-3">
            Try something like:
          </h3>
          <div className="flex flex-wrap gap-2">
            {[
              "a transatlantic ship hits an iceberg and sinks",
              "Leonardo DiCaprio movie about a con artist",
              "dark psychological thriller about identity",
              "1980s sci-fi adventure with robots",
              "animated film about growing up and emotions",
              "directed by Christopher Nolan about dreams",
              "war movie set in Vietnam",
              "romantic comedy in New York",
            ].map((example) => (
              <button
                key={example}
                onClick={() => setQuery(example)}
                className="text-xs bg-fc-card border border-fc-border rounded-full px-3 py-1.5
                           text-fc-text-sec hover:text-fc-gold hover:border-fc-gold/30 transition-colors"
              >
                "{example}"
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

import React, { useState, useRef, useCallback, useEffect } from "react";
import { Link } from "react-router-dom";
import { searchTitle, markWatched, markUnwatched } from "../api";

/**
 * Full-page view for searching any title in the database and toggling
 * its watched status.  Features:
 *   - Debounced autocomplete title search with AbortController
 *   - One-click watched / unwatched toggle per result
 *   - Visual feedback (spinner, toast-style confirmation)
 *   - Duplicate-proof: the backend rejects repeat toggles gracefully
 */
export default function AddWatched() {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState([]);
  const [loading, setLoading] = useState(false);
  const [toggling, setToggling] = useState({}); // {tconst: true} while in-flight
  const [toast, setToast] = useState(null);
  const debounceRef = useRef(null);
  const abortRef = useRef(null);
  const toastRef = useRef(null);

  // Cleanup timers + abort on unmount, set page title
  useEffect(() => {
    document.title = "Add Films — Film Completion";
    return () => {
      document.title = "Film Completion";
      clearTimeout(debounceRef.current);
      clearTimeout(toastRef.current);
      abortRef.current?.abort();
    };
  }, []);

  // ── Search ──
  const doSearch = useCallback(async q => {
    if (q.length < 2) {
      setResults([]);
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setLoading(true);
    try {
      const data = await searchTitle(q, controller.signal);
      if (!controller.signal.aborted) {
        setResults(data.results || []);
      }
    } catch (err) {
      if (err.name !== "AbortError") setResults([]);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);

  function handleChange(e) {
    const val = e.target.value;
    setQuery(val);
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => doSearch(val), 300);
  }

  // ── Toggle watched ──
  async function handleToggle(tconst, currentlyWatched) {
    setToggling(prev => ({ ...prev, [tconst]: true }));
    try {
      const res = currentlyWatched
        ? await markUnwatched(tconst)
        : await markWatched(tconst);

      // Update local results list
      setResults(prev =>
        prev.map(r =>
          r.tconst === tconst ? { ...r, isWatched: res.isWatched } : r,
        ),
      );

      showToast(res.isWatched ? "Marked as watched ✓" : "Removed from watched");
    } catch (err) {
      showToast(`Error: ${err.message}`);
    } finally {
      setToggling(prev => {
        const next = { ...prev };
        delete next[tconst];
        return next;
      });
    }
  }

  // ── Toast ──
  function showToast(msg) {
    setToast(msg);
    clearTimeout(toastRef.current);
    toastRef.current = setTimeout(() => setToast(null), 2500);
  }

  return (
    <div className="space-y-6 max-w-3xl mx-auto animate-fade-in-up">
      {/* Header */}
      <div>
        <h1 className="font-display text-3xl text-fc-text">
          Add Watched Films
        </h1>
        <p className="text-sm text-fc-text-sec mt-1">
          Search any title and mark it as watched or unwatched. Changes are
          saved to the database and your CSV instantly.
        </p>
      </div>

      {/* Search input */}
      <div className="relative">
        <input
          type="text"
          value={query}
          onChange={handleChange}
          placeholder="Search a title… e.g. Stalker, Persona, 2001"
          className="w-full bg-fc-bg-sec border border-fc-border rounded-lg px-4 py-3
                     text-fc-text placeholder:text-fc-text-sec/50
                     focus:outline-none focus:border-fc-gold/50 transition-colors"
        />
        {loading && (
          <div className="absolute right-3 top-1/2 -translate-y-1/2">
            <div className="w-4 h-4 border-2 border-fc-gold border-t-transparent rounded-full animate-spin" />
          </div>
        )}
      </div>

      {/* Results */}
      {results.length > 0 && (
        <div className="space-y-2 stagger">
          <p className="text-xs text-fc-text-sec">
            {results.length} result{results.length !== 1 && "s"}
          </p>

          {results.map(r => (
            <div
              key={r.tconst}
              className="flex items-center gap-4 bg-fc-card border border-fc-border
                         rounded-lg p-4 hover:bg-fc-card-hover transition-colors
                         animate-fade-in-up"
            >
              {/* Info */}
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 mb-0.5">
                  <Link
                    to={`/title/${r.tconst}`}
                    className="font-display text-base text-fc-text
                               hover:text-fc-gold transition-colors truncate"
                  >
                    {r.primaryTitle}
                  </Link>
                  {r.titleType && r.titleType !== "movie" && (
                    <span className="text-[10px] uppercase tracking-wider text-fc-text-sec/60 flex-shrink-0">
                      {r.titleType}
                    </span>
                  )}
                </div>

                {r.originalTitle && r.originalTitle !== r.primaryTitle && (
                  <p className="text-xs text-fc-text-sec italic truncate">
                    {r.originalTitle}
                  </p>
                )}

                <div className="flex items-center gap-2 mt-1 text-xs text-fc-text-sec">
                  {r.startYear && <span>{r.startYear}</span>}
                  {r.averageRating != null && (
                    <span>
                      <span className="text-fc-amber">★</span> {r.averageRating}
                    </span>
                  )}
                  {r.genres?.length > 0 && (
                    <span className="truncate">
                      {r.genres.slice(0, 3).join(", ")}
                    </span>
                  )}
                </div>
              </div>

              {/* Toggle button */}
              <button
                onClick={() => handleToggle(r.tconst, r.isWatched)}
                disabled={!!toggling[r.tconst]}
                className={`flex-shrink-0 px-4 py-2 rounded-lg text-sm font-medium
                           transition-all duration-200 min-w-[120px] text-center
                           ${
                             r.isWatched
                               ? "bg-fc-gold/20 text-fc-gold border border-fc-gold/30 hover:bg-fc-red/20 hover:text-fc-red hover:border-fc-red/30"
                               : "bg-fc-bg-sec text-fc-text-sec border border-fc-border hover:bg-fc-gold/20 hover:text-fc-gold hover:border-fc-gold/30"
                           }
                           disabled:opacity-50 disabled:cursor-not-allowed`}
              >
                {toggling[r.tconst] ? (
                  <span className="inline-flex items-center gap-1.5">
                    <span className="w-3 h-3 border-2 border-current border-t-transparent rounded-full animate-spin" />
                    Saving…
                  </span>
                ) : r.isWatched ? (
                  "✓ Watched"
                ) : (
                  "Mark watched"
                )}
              </button>
            </div>
          ))}
        </div>
      )}

      {/* Empty state */}
      {query.length >= 2 && !loading && results.length === 0 && (
        <div className="text-center py-12 text-fc-text-sec">
          <p className="text-lg">No titles found</p>
          <p className="text-sm mt-1">
            Try a different spelling or a shorter query.
          </p>
        </div>
      )}

      {/* Idle state */}
      {query.length < 2 && results.length === 0 && (
        <div className="text-center py-16 text-fc-text-sec space-y-3">
          <div className="text-5xl opacity-30">🎬</div>
          <p className="text-lg">Start typing to search</p>
          <p className="text-sm">
            Find any film, series, or short in the IMDb database and add it to
            your watched list.
          </p>
        </div>
      )}

      {/* Toast notification */}
      {toast && (
        <div
          className="fixed bottom-6 left-1/2 -translate-x-1/2 z-50
                        bg-fc-card border border-fc-gold/30 rounded-lg
                        px-5 py-3 text-sm text-fc-gold shadow-xl
                        animate-fade-in-up"
        >
          {toast}
        </div>
      )}
    </div>
  );
}

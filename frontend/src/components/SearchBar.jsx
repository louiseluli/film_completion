import React, { useState, useRef, useEffect, useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { searchPerson } from "../api";

/**
 * Debounced autocomplete search bar for persons.
 * Supports keyboard navigation (ArrowUp/Down, Enter, Escape).
 * Shows known-for titles and supports direct nconst lookup.
 * Optional `onSelect` callback — if provided, the selected person
 * is passed back instead of navigating to /person/:nconst.
 */
export default function SearchBar({
  placeholder = "Search a filmmaker… (name or nconst)",
  onSelect,
}) {
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState([]);
  const [open, setOpen] = useState(false);
  const [activeIdx, setActiveIdx] = useState(-1);
  const [loading, setLoading] = useState(false);
  const containerRef = useRef(null);
  const debounceRef = useRef(null);
  const abortRef = useRef(null);
  const listRef = useRef(null);

  // Close dropdown when clicking outside
  useEffect(() => {
    function handleClick(e) {
      if (containerRef.current && !containerRef.current.contains(e.target)) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  // Cleanup timers + abort on unmount
  useEffect(() => {
    return () => {
      clearTimeout(debounceRef.current);
      abortRef.current?.abort();
    };
  }, []);

  const doSearch = useCallback(async q => {
    if (q.length < 2) {
      setResults([]);
      setOpen(false);
      return;
    }
    // Cancel previous in-flight request
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setLoading(true);
    try {
      const data = await searchPerson(q, controller.signal);
      if (!controller.signal.aborted) {
        setResults(data.results || []);
        setOpen(true);
        setActiveIdx(-1);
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
    debounceRef.current = setTimeout(() => doSearch(val), 220);
  }

  function pick(person) {
    setQuery("");
    setResults([]);
    setOpen(false);
    if (onSelect) {
      onSelect(person);
    } else {
      navigate(`/person/${person.nconst}`);
    }
  }

  function handleKeyDown(e) {
    if (!open) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIdx(prev => {
        const next = Math.min(prev + 1, results.length - 1);
        scrollToItem(next);
        return next;
      });
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIdx(prev => {
        const next = Math.max(prev - 1, 0);
        scrollToItem(next);
        return next;
      });
    } else if (e.key === "Enter" && activeIdx >= 0) {
      e.preventDefault();
      pick(results[activeIdx]);
    } else if (e.key === "Escape") {
      setOpen(false);
    }
  }

  function scrollToItem(idx) {
    const list = listRef.current;
    if (!list) return;
    const item = list.children[idx];
    if (item) item.scrollIntoView({ block: "nearest" });
  }

  return (
    <div ref={containerRef} className="relative w-full max-w-xl">
      <input
        type="text"
        value={query}
        onChange={handleChange}
        onKeyDown={handleKeyDown}
        onFocus={() => results.length > 0 && setOpen(true)}
        placeholder={placeholder}
        aria-label="Search filmmakers"
        aria-autocomplete="list"
        aria-expanded={open}
        className="w-full bg-fc-bg-sec border border-fc-border rounded-lg px-4 py-3
                   text-fc-text placeholder:text-fc-text-sec/50
                   focus:outline-none focus:border-fc-gold/50 transition-colors"
      />

      {loading && (
        <div className="absolute right-3 top-1/2 -translate-y-1/2">
          <div className="w-4 h-4 border-2 border-fc-gold border-t-transparent rounded-full animate-spin" />
        </div>
      )}

      {open && results.length > 0 && (
        <ul
          ref={listRef}
          role="listbox"
          className="absolute z-50 left-0 right-0 mt-1 bg-fc-card border border-fc-border
                       rounded-lg shadow-xl max-h-96 overflow-auto"
        >
          {results.map((person, idx) => (
            <li
              key={person.nconst}
              role="option"
              aria-selected={idx === activeIdx}
              onClick={() => pick(person)}
              onMouseEnter={() => setActiveIdx(idx)}
              className={`px-4 py-3 cursor-pointer transition-colors border-b border-fc-border/30 last:border-b-0 ${
                idx === activeIdx ? "bg-fc-card-hover" : ""
              }`}
            >
              <div className="flex items-start gap-3">
                {person.profileUrl ? (
                  <img
                    src={person.profileUrl}
                    alt={person.name}
                    className="w-9 h-9 rounded-full object-cover flex-shrink-0 mt-0.5"
                    loading="lazy"
                  />
                ) : (
                  <div
                    className="w-9 h-9 rounded-full bg-fc-bg-sec flex items-center justify-center
                                  text-sm text-fc-text-sec flex-shrink-0 mt-0.5"
                  >
                    {person.name?.[0] || "?"}
                  </div>
                )}
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-fc-text truncate">
                      {person.name}
                    </span>
                    <span className="text-[10px] text-fc-text-sec/50 font-mono flex-shrink-0">
                      {person.nconst}
                    </span>
                  </div>
                  <div className="text-xs text-fc-text-sec mt-0.5">
                    {person.birthYear && (
                      <span>
                        {person.birthYear}
                        {person.deathYear ? `–${person.deathYear}` : ""}
                      </span>
                    )}
                    {person.professions?.length > 0 && (
                      <span>
                        {person.birthYear ? " · " : ""}
                        {person.professions.slice(0, 3).join(", ")}
                      </span>
                    )}
                    {person.creditCount > 0 && (
                      <span className="text-fc-gold/70">
                        {" "}
                        · {person.creditCount} credit
                        {person.creditCount !== 1 ? "s" : ""}
                      </span>
                    )}
                  </div>
                  {person.knownFor?.length > 0 && (
                    <div className="text-[11px] text-fc-text-sec/70 mt-1 truncate">
                      <span className="text-fc-amber/60">Known for: </span>
                      {person.knownFor.map((t, i) => (
                        <span key={t.tconst}>
                          {i > 0 && ", "}
                          <span className="text-fc-text-sec">{t.title}</span>
                          {t.year && (
                            <span className="text-fc-text-sec/40">
                              {" "}
                              ({t.year})
                            </span>
                          )}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}

      {open && results.length === 0 && query.length >= 2 && !loading && (
        <div
          className="absolute z-50 left-0 right-0 mt-1 bg-fc-card border border-fc-border
                        rounded-lg shadow-xl px-4 py-3 text-sm text-fc-text-sec"
        >
          No results found.
        </div>
      )}
    </div>
  );
}

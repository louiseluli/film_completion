import React, { useState, useEffect, useCallback } from "react";
import { useSearchParams, Link } from "react-router-dom";
import { browseKeyword, browseTrigger } from "../api";
import FilmCard from "./FilmCard";

/**
 * Browse titles that share a keyword or content trigger.
 *
 * URL patterns:
 *   /browse?keyword=12345        → titles with TMDB keyword id 12345
 *   /browse?trigger=some-slug    → titles where trigger slug is YES
 */
export default function BrowsePage() {
  const [params] = useSearchParams();
  const keywordId = params.get("keyword");
  const triggerSlug = params.get("trigger");

  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    setData(null);

    const fetch = keywordId
      ? browseKeyword(keywordId)
      : triggerSlug
        ? browseTrigger(triggerSlug)
        : Promise.reject(new Error("No keyword or trigger specified"));

    fetch
      .then(d => !cancelled && setData(d))
      .catch(e => !cancelled && setError(e.message))
      .finally(() => !cancelled && setLoading(false));

    return () => {
      cancelled = true;
      document.title = "Film Completion";
    };
  }, [keywordId, triggerSlug]);

  useEffect(() => {
    if (data) {
      const label = data.keyword || data.trigger || "Browse";
      document.title = `${label} — Film Completion`;
    }
  }, [data]);

  const handleWatchedChange = useCallback((tconst, newVal) => {
    setData(prev =>
      prev
        ? {
            ...prev,
            films: prev.films.map(f =>
              f.tconst === tconst ? { ...f, isWatched: newVal } : f,
            ),
          }
        : prev,
    );
  }, []);

  // ── Type label ──
  const browseType = keywordId ? "keyword" : "trigger";
  const label = data ? (keywordId ? data.keyword : data.trigger) : null;

  return (
    <div className="max-w-6xl mx-auto animate-fade-in-up">
      {/* Breadcrumb */}
      <nav className="flex items-center gap-2 text-sm text-fc-text-sec mb-6">
        <Link to="/" className="hover:text-fc-gold transition-colors">
          Home
        </Link>
        <span className="text-fc-text-sec/40">›</span>
        <span className="text-fc-text">
          {loading
            ? "Loading…"
            : label
              ? `${browseType === "keyword" ? "Keyword" : "Trigger"}: ${label}`
              : "Browse"}
        </span>
      </nav>

      {/* Header */}
      {loading && (
        <div className="flex items-center justify-center py-20">
          <div className="w-6 h-6 border-2 border-fc-gold border-t-transparent rounded-full animate-spin" />
        </div>
      )}

      {error && (
        <div className="text-center py-20 text-red-400">
          <p>{error}</p>
        </div>
      )}

      {data && (
        <>
          <div className="flex items-center gap-3 mb-6">
            <span className="text-2xl">
              {browseType === "keyword" ? "🏷️" : "⚠️"}
            </span>
            <div>
              <h1 className="font-display text-2xl text-fc-text">{label}</h1>
              <p className="text-sm text-fc-text-sec">
                {data.total} title{data.total !== 1 ? "s" : ""}{" "}
                {browseType === "keyword"
                  ? "with this keyword"
                  : "flagged with this trigger"}
                {data.films.length < data.total &&
                  ` (showing top ${data.films.length})`}
              </p>
            </div>
            {browseType === "trigger" && data.category && (
              <span className="ml-auto text-xs bg-fc-bg-sec border border-fc-border rounded-full px-3 py-1 text-fc-text-sec">
                {data.category}
              </span>
            )}
          </div>

          {data.films.length === 0 ? (
            <p className="text-center py-12 text-fc-text-sec">
              No titles found.
            </p>
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4">
              {data.films.map(film => (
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
    </div>
  );
}

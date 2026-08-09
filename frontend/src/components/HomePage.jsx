import React, { useState, useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { getStats, getRecommendations } from "../api";
import SearchBar from "./SearchBar";
import RecommendationRow from "./RecommendationRow";

export default function HomePage() {
  const navigate = useNavigate();
  const [stats, setStats] = useState(null);
  const [sections, setSections] = useState(null); // null = loading, [] = none available
  const [recsError, setRecsError] = useState(false);

  useEffect(() => {
    document.title = "Film Completion";
    getStats()
      .then(setStats)
      .catch(() => setStats(null));
    getRecommendations(30)
      .then(data => setSections(data.sections || []))
      .catch(() => {
        setSections([]);
        setRecsError(true);
      });
  }, []);

  const hasRecommendations = sections && sections.length > 0;
  const recsLoading = sections === null;

  return (
    <div className="space-y-16 animate-fade-in-up">
      {/* Hero */}
      <section className="text-center py-12 space-y-6">
        <h1 className="font-display text-5xl md:text-6xl text-fc-text leading-tight">
          Film<span className="text-fc-gold"> Completion</span>
        </h1>
        <p className="text-lg text-fc-text-sec max-w-xl mx-auto leading-relaxed">
          Track every filmmaker's body of work. See what you've seen and what's
          left to discover.
        </p>

        <div className="flex justify-center">
          <SearchBar
            placeholder="Search a filmmaker…"
            onSelect={p => navigate(`/person/${p.nconst}`)}
          />
        </div>
      </section>

      {/* Stats cards */}
      {stats && (
        <section className="grid grid-cols-1 sm:grid-cols-3 gap-4 stagger">
          <StatCard label="Titles watched" value={stats.totalWatched} />
          <StatCard label="Movies in DB" value={stats.totalMovies} />
          <StatCard
            label="Movies watched"
            value={stats.watchedMovies}
            sub={
              stats.totalMovies > 0
                ? `${((stats.watchedMovies / stats.totalMovies) * 100).toFixed(1)}%`
                : undefined
            }
          />
        </section>
      )}

      {/* Recommendations feed — the main event once there's enough watched
          history to work from. Falls back to onboarding below if empty. */}
      {recsLoading && (
        <section className="space-y-8">
          {[0, 1].map(i => (
            <div key={i} className="space-y-3">
              <div className="h-6 w-56 bg-fc-card rounded animate-pulse" />
              <div className="flex gap-4">
                {[0, 1, 2, 3, 4, 5].map(j => (
                  <div
                    key={j}
                    className="flex-shrink-0 w-[140px] aspect-[2/3] rounded-lg bg-fc-card animate-pulse"
                  />
                ))}
              </div>
            </div>
          ))}
        </section>
      )}

      {hasRecommendations && (
        <section className="space-y-10">
          {sections.map(section => (
            <RecommendationRow key={section.type} section={section} />
          ))}
        </section>
      )}

      {/* How-to section — shown when there's not yet enough watched history
          (or recommendation data) to generate a real feed. */}
      {!recsLoading && !hasRecommendations && (
        <section className="max-w-2xl mx-auto space-y-4">
          <h2 className="font-display text-2xl text-fc-text text-center">
            How it works
          </h2>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 text-center stagger">
            <Step num="1" text="Export your IMDb ratings as CSV" />
            <Step num="2" text="Run the data pipeline to build the database" />
            <Step num="3" text="Search any filmmaker and track your completion" />
          </div>
          {recsError && (
            <p className="text-xs text-fc-text-sec text-center">
              Recommendations aren't available yet — the feature-building step of
              the data pipeline may not have run.
            </p>
          )}
        </section>
      )}
    </div>
  );
}

function StatCard({ label, value, sub }) {
  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-5 text-center animate-fade-in-up">
      <div className="font-display text-3xl text-fc-gold">
        {typeof value === "number" ? value.toLocaleString() : value}
      </div>
      <div className="text-sm text-fc-text-sec mt-1">{label}</div>
      {sub && <div className="text-xs text-fc-amber mt-0.5">{sub}</div>}
    </div>
  );
}

function Step({ num, text }) {
  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-4 animate-fade-in-up">
      <div className="w-8 h-8 mx-auto rounded-full bg-fc-gold/20 text-fc-gold flex items-center justify-center font-semibold text-sm mb-2">
        {num}
      </div>
      <p className="text-sm text-fc-text-sec">{text}</p>
    </div>
  );
}

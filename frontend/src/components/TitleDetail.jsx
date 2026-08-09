import React, { useState, useEffect, useMemo, useRef } from "react";
import { useParams, Link } from "react-router-dom";
import {
  getTitleDetail,
  markWatched,
  markUnwatched,
  enrichTitle,
  getSimilarTitles,
  enrichCinemorgueTitle,
  getPresets,
} from "../api";
import TagsNotes from "./TagsNotes";

// ── Trigger category icons ──
const CATEGORY_ICONS = {
  Animal: "🐾",
  Abuse: "⚠️",
  Assault: "🚫",
  "Bodily Harm": "🩸",
  Children: "👶",
  Death: "💀",
  Fear: "😱",
  Family: "👨‍👩‍👧",
  Gross: "🤢",
  "Mental Health": "🧠",
  Prejudice: "✊",
  Sex: "🔞",
  Violence: "⚔️",
  Addiction: "💊",
  Noxious: "🔊",
  Paranoia: "👁️",
  Pregnancy: "🤰",
  Medical: "🏥",
  Abandonment: "🚪",
  "LGBTQ+": "🏳️‍🌈",
  Disability: "♿",
  Spoiler: "🔍",
  Sickness: "🤒",
  Religious: "🙏",
  Relationships: "💑",
};

function TriggerBadge({ trigger }) {
  const isYes = trigger.result === "yes";
  const isNo = trigger.result === "no";
  const total = trigger.yesVotes + trigger.noVotes;

  const badge = (
    <div
      className={`flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs border transition-colors ${
        isYes
          ? "bg-red-500/10 border-red-500/30 text-red-400 hover:bg-red-500/20"
          : isNo
            ? "bg-green-500/10 border-green-500/30 text-green-400"
            : "bg-fc-bg-sec border-fc-border text-fc-text-sec"
      }${isYes ? " cursor-pointer" : ""}`}
      title={
        trigger.comment
          ? `${trigger.topicName}: ${trigger.comment}`
          : trigger.topicName
      }
    >
      <span className="font-semibold">{isYes ? "Yes" : isNo ? "No" : "?"}</span>
      <span className="text-fc-text-sec/80 truncate">{trigger.topicName}</span>
      {total > 0 && (
        <span className="text-[10px] text-fc-text-sec/50 ml-auto whitespace-nowrap">
          {trigger.yesVotes}/{total}
        </span>
      )}
    </div>
  );

  if (isYes && trigger.slug) {
    return (
      <Link to={`/browse?trigger=${encodeURIComponent(trigger.slug)}`}>
        {badge}
      </Link>
    );
  }
  return badge;
}

function TriggerSection({ triggers }) {
  const [expanded, setExpanded] = useState(false);

  // Group by category
  const grouped = useMemo(() => {
    const map = {};
    for (const t of triggers) {
      const cat = t.category || "Other";
      if (!map[cat]) map[cat] = [];
      map[cat].push(t);
    }
    return Object.entries(map).sort((a, b) => a[0].localeCompare(b[0]));
  }, [triggers]);

  // "Key triggers": the ones that are YES, sorted by votes
  const yesTriggers = useMemo(
    () =>
      triggers
        .filter(t => t.result === "yes")
        .sort((a, b) => b.yesVotes - a.yesVotes),
    [triggers],
  );

  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-6">
      <div className="flex items-center justify-between mb-4">
        <h2 className="font-display text-xl text-fc-text flex items-center gap-2">
          ⚠️ Content Warnings
          <span className="text-sm font-normal text-fc-text-sec">
            ({yesTriggers.length} flagged)
          </span>
        </h2>
        <a
          href="https://www.doesthedogdie.com"
          target="_blank"
          rel="noopener noreferrer"
          className="text-[10px] text-fc-text-sec/50 hover:text-fc-text-sec transition-colors"
        >
          via DoesTheDogDie
        </a>
      </div>

      {/* Quick summary: YES triggers */}
      {yesTriggers.length > 0 && (
        <div className="flex flex-wrap gap-1.5 mb-4">
          {yesTriggers.slice(0, expanded ? undefined : 12).map(t => (
            <TriggerBadge key={t.slug} trigger={t} />
          ))}
          {!expanded && yesTriggers.length > 12 && (
            <button
              onClick={() => setExpanded(true)}
              className="text-xs text-fc-gold hover:text-fc-amber transition-colors px-2 py-1 cursor-pointer"
            >
              +{yesTriggers.length - 12} more…
            </button>
          )}
        </div>
      )}

      {/* Full breakdown by category */}
      {expanded && (
        <div className="space-y-4 mt-4 border-t border-fc-border pt-4">
          {grouped.map(([category, items]) => {
            const icon = CATEGORY_ICONS[category] || "📌";
            return (
              <div key={category}>
                <h3 className="text-sm font-semibold text-fc-text mb-2 flex items-center gap-1.5">
                  <span>{icon}</span> {category}
                </h3>
                <div className="flex flex-wrap gap-1.5">
                  {items.map(t => (
                    <TriggerBadge key={t.slug} trigger={t} />
                  ))}
                </div>
              </div>
            );
          })}
          <button
            onClick={() => setExpanded(false)}
            className="text-xs text-fc-gold hover:text-fc-amber transition-colors cursor-pointer"
          >
            Show less
          </button>
        </div>
      )}
    </div>
  );
}

// ── Character Deaths (Cinemorgue) section ──
function DeathSection({ deaths, tconst, onEnrich }) {
  const [expanded, setExpanded] = useState(false);
  const [enriching, setEnriching] = useState(false);

  // Group deaths by sex
  const maleDeaths = deaths ? deaths.filter(d => d.sex === "male") : [];
  const femaleDeaths = deaths ? deaths.filter(d => d.sex === "female") : [];
  const otherDeaths = deaths ? deaths.filter(d => !d.sex) : [];

  const hasCinemorgue = deaths && deaths.length > 0;

  const handleEnrich = async () => {
    setEnriching(true);
    try {
      // force=true once data already exists, otherwise the scraper always
      // skips an already-scraped page and this button would do nothing.
      await enrichCinemorgueTitle(tconst, hasCinemorgue);
      if (onEnrich) onEnrich();
    } catch (e) {
      console.error("Cinemorgue enrichment failed:", e);
    } finally {
      setEnriching(false);
    }
  };

  // If no deaths and user hasn't enriched, show an enrich button
  if (!hasCinemorgue) {
    return (
      <div className="bg-fc-card border border-fc-border rounded-xl p-6">
        <div className="flex items-center justify-between">
          <h2 className="font-display text-xl text-fc-text flex items-center gap-2">
            💀 Character Deaths
          </h2>
          <button
            onClick={handleEnrich}
            disabled={enriching}
            className="text-xs bg-fc-bg-sec border border-fc-border rounded-lg px-3 py-1.5 text-fc-text-sec hover:text-fc-gold hover:border-fc-gold/30 transition-colors cursor-pointer disabled:opacity-50"
          >
            {enriching ? "Searching…" : "Search Cinemorgue"}
          </button>
        </div>
        <p className="text-fc-text-sec text-sm mt-2">
          No death data yet. Click to search Cinemorgue wiki.
        </p>
      </div>
    );
  }

  const displayCount = expanded ? deaths.length : 8;

  const DeathRow = ({ death }) => (
    <div className="flex items-start gap-3 py-2 border-b border-fc-border/20 last:border-0">
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          {death.nconst ? (
            <Link
              to={`/person/${death.nconst}`}
              className="text-sm text-fc-text hover:text-fc-gold transition-colors font-medium"
            >
              {death.actorName}
            </Link>
          ) : (
            <span className="text-sm text-fc-text font-medium">{death.actorName}</span>
          )}
          {death.characterName && (
            <span className="text-xs text-fc-text-sec/70">
              as <em>{death.characterName}</em>
            </span>
          )}
        </div>
        {death.deathDescription && (
          <p className="text-xs text-fc-text-sec/60 mt-0.5 line-clamp-2">
            {death.deathDescription}
          </p>
        )}
        {death.qualifiers && (
          <span className="inline-block mt-1 text-[10px] bg-amber-500/10 text-amber-400 border border-amber-500/20 rounded px-1.5 py-0.5">
            {death.qualifiers}
          </span>
        )}
      </div>
    </div>
  );

  const DeathGroup = ({ label, items }) =>
    items.length > 0 ? (
      <div>
        <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/60 font-semibold mb-2 border-b border-fc-border/30 pb-1">
          {label} ({items.length})
        </h3>
        <div className="space-y-0">
          {items.slice(0, expanded ? items.length : 4).map((d, i) => (
            <DeathRow key={`${d.actorName}-${i}`} death={d} />
          ))}
        </div>
      </div>
    ) : null;

  return (
    <div className="bg-fc-card border border-fc-border rounded-xl p-6">
      <div className="flex items-center justify-between mb-4">
        <h2 className="font-display text-xl text-fc-text flex items-center gap-2">
          💀 Character Deaths
          <span className="text-sm font-normal text-fc-text-sec">
            ({deaths.length})
          </span>
        </h2>
        <button
          onClick={handleEnrich}
          disabled={enriching}
          className="text-xs bg-fc-bg-sec border border-fc-border rounded-lg px-3 py-1.5 text-fc-text-sec hover:text-fc-gold hover:border-fc-gold/30 transition-colors cursor-pointer disabled:opacity-50"
        >
          {enriching ? "Updating…" : "🔄 Refresh"}
        </button>
      </div>

      <div className="space-y-4">
        {maleDeaths.length > 0 && <DeathGroup label="Male Deaths" items={maleDeaths} />}
        {femaleDeaths.length > 0 && <DeathGroup label="Female Deaths" items={femaleDeaths} />}
        {otherDeaths.length > 0 && <DeathGroup label="Deaths" items={otherDeaths} />}
      </div>

      {deaths.length > 8 && (
        <button
          onClick={() => setExpanded(!expanded)}
          className="mt-3 text-xs text-fc-gold hover:text-fc-amber transition-colors cursor-pointer"
        >
          {expanded ? "Show less" : `Show all ${deaths.length} deaths`}
        </button>
      )}
    </div>
  );
}

export default function TitleDetail() {
  const { tconst } = useParams();
  const [title, setTitle] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [toggling, setToggling] = useState(false);
  const [enriching, setEnriching] = useState(false);
  const [similarFilms, setSimilarFilms] = useState([]);
  const [similarLoading, setSimilarLoading] = useState(false);
  const [selectedPreset, setSelectedPreset] = useState('default');
  const [availablePresets, setAvailablePresets] = useState({});
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [customWeights, setCustomWeights] = useState(null);
  const customWeightsRef = useRef(null);
  const debounceRef = useRef(null);

  const SCORER_LABELS = {
    genre: 'Genre', keyword: 'Keyword', text: 'Text', metadata: 'Metadata',
    person: 'Person', mood: 'Mood', quality: 'Quality', nn: 'Neural', watch2vec: 'Watch2Vec',
  };

  const handleWeightChange = (scorer, value) => {
    const next = { ...(customWeights || {}), [scorer]: Number(value) };
    setCustomWeights(next);
    customWeightsRef.current = next;
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      // Trigger re-fetch by updating state from ref
      setCustomWeights({ ...customWeightsRef.current });
    }, 500);
  };

  const handleToggle = async () => {
    if (toggling || !title) return;
    setToggling(true);
    try {
      const fn = title.isWatched ? markUnwatched : markWatched;
      await fn(tconst);
      setTitle(prev => ({ ...prev, isWatched: !prev.isWatched }));
    } catch {
      /* swallow – user can retry */
    } finally {
      setToggling(false);
    }
  };

  const handleEnrich = async () => {
    if (enriching) return;
    setEnriching(true);
    try {
      await enrichTitle(tconst);
      const fresh = await getTitleDetail(tconst);
      setTitle(fresh);
    } catch {
      /* swallow */
    } finally {
      setEnriching(false);
    }
  };

  useEffect(() => {
    setLoading(true);
    setError(null);
    getTitleDetail(tconst)
      .then(d => {
        setTitle(d);
        setLoading(false);
      })
      .catch(err => {
        setError(err.message);
        setLoading(false);
      });
  }, [tconst]);

  // Load available presets
  useEffect(() => {
    getPresets()
      .then(data => setAvailablePresets(data || {}))
      .catch(() => {});
  }, []);

  // Load similar films (non-blocking, after title loads)
  useEffect(() => {
    if (!title) return;
    setSimilarLoading(true);
    getSimilarTitles(tconst, 12, selectedPreset, customWeights)
      .then(data => setSimilarFilms(data.similar || []))
      .catch(() => setSimilarFilms([]))
      .finally(() => setSimilarLoading(false));
  }, [tconst, selectedPreset, customWeights]);

  // Update browser tab title
  useEffect(() => {
    if (title) document.title = `${title.primaryTitle} — Film Completion`;
    return () => {
      document.title = "Film Completion";
    };
  }, [title]);

  if (loading) {
    return (
      <div className="flex items-center justify-center py-20 text-fc-text-sec animate-pulse">
        Loading...
      </div>
    );
  }

  if (!title || error) {
    return (
      <div className="text-center py-20 text-fc-red">
        <p className="text-lg">{error || "Title not found."}</p>
      </div>
    );
  }

  const e = title.enrichment;
  const hasPoster = e?.posterUrl;
  const hasBackdrop = e?.backdropUrl;

  return (
    <div className="space-y-6 max-w-4xl mx-auto">
      {/* Breadcrumb */}
      <nav className="text-xs text-fc-text-sec">
        <Link to="/" className="hover:text-fc-text transition-colors">
          Home
        </Link>
        <span className="mx-2">›</span>
        <span className="text-fc-text">{title.primaryTitle}</span>
      </nav>

      {/* Hero with backdrop */}
      {hasBackdrop && (
        <div className="relative rounded-xl overflow-hidden h-56 sm:h-72">
          <img
            src={e.backdropUrl}
            alt=""
            className="w-full h-full object-cover"
            loading="lazy"
          />
          <div className="absolute inset-0 bg-gradient-to-t from-fc-bg via-fc-bg/60 to-transparent" />
          {e.tagline && (
            <p className="absolute bottom-4 left-6 right-6 text-lg italic text-white/90 font-display">
              "{e.tagline}"
            </p>
          )}
        </div>
      )}

      {/* Header card */}
      <div className="bg-fc-card border border-fc-border rounded-xl p-6">
        <div className="flex gap-6">
          {/* Poster */}
          {hasPoster && (
            <div className="flex-shrink-0 hidden sm:block">
              <img
                src={e.posterUrl}
                alt={`${title.primaryTitle} poster`}
                className="w-32 rounded-lg shadow-lg"
                loading="lazy"
              />
            </div>
          )}

          <div className="flex-1 min-w-0">
            <div className="flex items-start justify-between gap-4">
              <div>
                <h1 className="font-display text-3xl text-fc-text">
                  {title.primaryTitle}
                </h1>
                {title.originalTitle &&
                  title.originalTitle !== title.primaryTitle && (
                    <p className="text-lg text-fc-text-sec italic mt-1">
                      {title.originalTitle}
                    </p>
                  )}
                {/* Tagline (if no backdrop showed it) */}
                {e?.tagline && !hasBackdrop && (
                  <p className="text-sm italic text-fc-text-sec/70 mt-1">
                    "{e.tagline}"
                  </p>
                )}
              </div>
              <button
                onClick={handleToggle}
                disabled={toggling}
                className={`flex-shrink-0 px-3 py-1 rounded-lg text-sm font-medium transition-all cursor-pointer ${
                  toggling ? "opacity-50 cursor-wait" : ""
                } ${
                  title.isWatched
                    ? "bg-fc-gold/20 text-fc-gold border border-fc-gold/30 hover:bg-red-500/20 hover:text-red-400 hover:border-red-400/30"
                    : "bg-fc-bg-sec text-fc-text-sec border border-fc-border hover:bg-fc-gold/20 hover:text-fc-gold hover:border-fc-gold/30"
                }`}
                title={
                  title.isWatched ? "Mark as unwatched" : "Mark as watched"
                }
              >
                {toggling ? "…" : title.isWatched ? "✓ Watched" : "Not seen"}
              </button>
            </div>

            <div className="flex flex-wrap items-center gap-3 mt-4 text-sm text-fc-text-sec">
              {title.startYear && <span>{title.startYear}</span>}
              {title.runtimeMinutes && (
                <span>· {title.runtimeMinutes} min</span>
              )}
              {title.titleType && (
                <span className="bg-fc-bg-sec px-2 py-0.5 rounded text-xs uppercase tracking-wider">
                  {title.titleType}
                </span>
              )}
              {e?.collectionName && (
                <span className="bg-fc-gold/10 text-fc-gold px-2 py-0.5 rounded text-xs">
                  📀 {e.collectionName}
                </span>
              )}
            </div>

            {title.averageRating && (
              <div className="flex items-center gap-2 mt-3">
                <span className="text-fc-amber text-lg">★</span>
                <span className="text-lg font-semibold text-fc-text">
                  {title.averageRating}
                </span>
                {title.numVotes && (
                  <span className="text-sm text-fc-text-sec">
                    ({title.numVotes.toLocaleString()} votes)
                  </span>
                )}
                {e?.composite_rating && (
                  <span className="ml-2 bg-fc-amber/15 text-fc-amber px-2 py-0.5 rounded text-xs font-medium">
                    Composite: {Number(e.composite_rating).toFixed(1)}
                  </span>
                )}
              </div>
            )}

            {title.genres && title.genres.length > 0 && (
              <div className="flex flex-wrap gap-1.5 mt-3">
                {title.genres.map(g => (
                  <span
                    key={g}
                    className="text-xs bg-fc-bg-sec border border-fc-border rounded px-2 py-0.5 text-fc-text-sec"
                  >
                    {g}
                  </span>
                ))}
              </div>
            )}

            {/* Budget & Revenue */}
            {(e?.budget > 0 || e?.revenue > 0) && (
              <div className="flex flex-wrap gap-4 mt-3 text-sm text-fc-text-sec">
                {e.budget > 0 && (
                  <span>
                    💰 Budget:{" "}
                    <span className="text-fc-text">
                      ${e.budget.toLocaleString()}
                    </span>
                  </span>
                )}
                {e.revenue > 0 && (
                  <span>
                    📈 Revenue:{" "}
                    <span className="text-fc-text">
                      ${e.revenue.toLocaleString()}
                    </span>
                  </span>
                )}
              </div>
            )}

            {/* Spoken Languages */}
            {e?.spokenLanguages?.length > 0 && (
              <div className="flex flex-wrap items-center gap-1.5 mt-3">
                <span className="text-xs text-fc-text-sec mr-0.5">🌐</span>
                {e.spokenLanguages
                  .filter(l => l.name && l.name.length > 2)
                  .map(l => (
                    <span
                      key={l.iso}
                      className="text-xs bg-fc-bg-sec border border-fc-border rounded px-2 py-0.5 text-fc-text-sec"
                    >
                      {l.name}
                    </span>
                  ))}
              </div>
            )}

            <div className="flex items-center gap-3 mt-4">
              <a
                href={`https://www.imdb.com/title/${title.tconst}/`}
                target="_blank"
                rel="noopener noreferrer"
                className="text-sm text-fc-gold hover:text-fc-amber transition-colors"
              >
                View on IMDb ↗
              </a>
              {e?.tmdbId && (
                <a
                  href={`https://www.themoviedb.org/movie/${e.tmdbId}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-sm text-fc-gold hover:text-fc-amber transition-colors"
                >
                  View on TMDB ↗
                </a>
              )}
              {!e && (
                <button
                  onClick={handleEnrich}
                  disabled={enriching}
                  className="text-sm text-fc-gold hover:text-fc-amber transition-colors cursor-pointer disabled:opacity-50"
                >
                  {enriching ? "Enriching…" : "🔄 Fetch metadata"}
                </button>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Overview */}
      {e?.overview && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-3">Synopsis</h2>
          <p className="text-fc-text-sec leading-relaxed">{e.overview}</p>
        </div>
      )}

      {/* Review Scores (Rotten Tomatoes, Metacritic, etc.) */}
      {title.reviewScores && title.reviewScores.length > 0 && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-4">Critics & Reviews</h2>
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3">
            {title.reviewScores.map((rs, i) => (
              <div key={i} className="bg-fc-bg-sec border border-fc-border rounded-lg p-3 text-center">
                <div className={`text-2xl font-semibold ${
                  rs.scoreNormalized >= 70 ? "text-fc-green" :
                  rs.scoreNormalized >= 50 ? "text-fc-amber" : "text-fc-red"
                }`}>
                  {rs.score}
                </div>
                <div className="text-xs text-fc-text-sec mt-1 truncate" title={rs.source}>
                  {rs.source || "Unknown"}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Awards */}
      {title.awards && title.awards.length > 0 && (() => {
        const won = title.awards.filter(a => a.result === "won");
        const nominated = title.awards.filter(a => a.result === "nominated");
        return (
          <div className="bg-fc-card border border-fc-border rounded-xl p-6">
            <h2 className="font-display text-xl text-fc-text mb-4 flex items-center gap-2">
              Awards
              {won.length > 0 && (
                <span className="text-sm font-normal text-fc-gold">
                  {won.length} won
                </span>
              )}
              {nominated.length > 0 && (
                <span className="text-sm font-normal text-fc-text-sec">
                  · {nominated.length} nominated
                </span>
              )}
            </h2>
            <div className="space-y-2">
              {won.map((a, i) => (
                <div key={`won-${i}`} className="flex items-center gap-2 text-sm">
                  <span className="text-fc-gold flex-shrink-0">&#9733;</span>
                  <span className="text-fc-text">{a.award}</span>
                  {a.year && <span className="text-fc-text-sec text-xs ml-auto">{a.year}</span>}
                </div>
              ))}
              {nominated.slice(0, 10).map((a, i) => (
                <div key={`nom-${i}`} className="flex items-center gap-2 text-sm">
                  <span className="text-fc-text-sec/40 flex-shrink-0">&#9734;</span>
                  <span className="text-fc-text-sec">{a.award}</span>
                  {a.year && <span className="text-fc-text-sec/50 text-xs ml-auto">{a.year}</span>}
                </div>
              ))}
              {nominated.length > 10 && (
                <p className="text-xs text-fc-text-sec/50 mt-1">
                  +{nominated.length - 10} more nominations
                </p>
              )}
            </div>
          </div>
        );
      })()}

      {/* Wikidata Sub-genres */}
      {title.wikidataGenres && title.wikidataGenres.length > 0 && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-3">Sub-genres</h2>
          <div className="flex flex-wrap gap-1.5">
            {title.wikidataGenres.map(g => (
              <span
                key={g.qid}
                className="text-xs bg-fc-gold/10 border border-fc-gold/20 rounded-full px-3 py-1 text-fc-gold/80"
                title={g.qid}
              >
                {g.label}
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Image Gallery */}
      {title.images && (title.images.backdrops?.length > 1 || title.images.posters?.length > 1) && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-4">Gallery</h2>
          <div className="flex gap-3 overflow-x-auto pb-3">
            {(title.images.backdrops || []).slice(0, 8).map((img, i) => (
              <a
                key={`bd-${i}`}
                href={img.url.replace("w780", "original")}
                target="_blank"
                rel="noopener noreferrer"
                className="flex-shrink-0 rounded-lg overflow-hidden border border-fc-border hover:border-fc-gold/30 transition-colors"
              >
                <img
                  src={img.url}
                  alt=""
                  className="h-32 w-auto object-cover"
                  loading="lazy"
                />
              </a>
            ))}
            {(title.images.posters || []).slice(0, 4).map((img, i) => (
              <a
                key={`ps-${i}`}
                href={img.url.replace("w780", "original")}
                target="_blank"
                rel="noopener noreferrer"
                className="flex-shrink-0 rounded-lg overflow-hidden border border-fc-border hover:border-fc-gold/30 transition-colors"
              >
                <img
                  src={img.url}
                  alt=""
                  className="h-32 w-auto object-cover"
                  loading="lazy"
                />
              </a>
            ))}
          </div>
        </div>
      )}

      {/* Content Warnings / Triggers */}
      {title.triggers && title.triggers.length > 0 && (
        <TriggerSection triggers={title.triggers} />
      )}

      {/* Character Deaths (Cinemorgue) */}
      <DeathSection
        deaths={title.deaths}
        tconst={tconst}
        onEnrich={() => {
          getTitleDetail(tconst).then(setTitle);
        }}
      />

      {/* Keywords */}
      {title.keywords && title.keywords.length > 0 && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-3">Keywords</h2>
          <div className="flex flex-wrap gap-1.5">
            {title.keywords.map(kw => (
              <Link
                key={kw.id}
                to={`/browse?keyword=${kw.id}`}
                className="text-xs bg-fc-bg-sec border border-fc-border rounded-full px-3 py-1 text-fc-text-sec hover:text-fc-text hover:border-fc-gold/30 hover:bg-fc-gold/5 transition-colors cursor-pointer"
              >
                {kw.name}
              </Link>
            ))}
          </div>
        </div>
      )}

      {/* Tags & Notes */}
      <div className="bg-fc-card border border-fc-border rounded-xl p-6">
        <h2 className="font-display text-xl text-fc-text mb-4">Tags & Notes</h2>
        <TagsNotes tconst={tconst} />
      </div>

      {/* Similar Films */}
      {(similarFilms.length > 0 || similarLoading) && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <div className="flex items-center justify-between mb-4">
            <h2 className="font-display text-xl text-fc-text">Similar Films</h2>
            {Object.keys(availablePresets).length > 0 && (
              <select
                value={selectedPreset}
                onChange={e => setSelectedPreset(e.target.value)}
                className="bg-fc-bg-sec text-fc-text text-sm border border-fc-border rounded-lg px-3 py-1.5 focus:outline-none focus:border-fc-gold/50"
              >
                {Object.entries(availablePresets).map(([key, preset]) => (
                  <option key={key} value={key}>
                    {key.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase())}
                  </option>
                ))}
              </select>
            )}
          </div>

          {/* Advanced weight sliders */}
          <div className="mb-4">
            <button
              onClick={() => setShowAdvanced(v => !v)}
              className="text-xs text-fc-text-sec hover:text-fc-gold transition-colors flex items-center gap-1"
            >
              <span className={`transform transition-transform ${showAdvanced ? 'rotate-90' : ''}`}>▶</span>
              Advanced Weights
            </button>
            {showAdvanced && (
              <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-x-6 gap-y-2 p-4 border border-fc-border rounded-lg bg-fc-bg-sec">
                {Object.entries(SCORER_LABELS).map(([key, label]) => {
                  const val = customWeights?.[key] ?? Math.round((availablePresets[selectedPreset]?.[key] ?? 0.1) * 100);
                  return (
                    <div key={key} className="flex items-center gap-2">
                      <label className="text-xs text-fc-text-sec w-20 shrink-0">{label}</label>
                      <input
                        type="range"
                        min={0}
                        max={100}
                        value={val}
                        onChange={e => handleWeightChange(key, e.target.value)}
                        className="flex-1 h-1.5 accent-fc-gold"
                      />
                      <span className="text-xs text-fc-text-sec w-8 text-right">{val}%</span>
                    </div>
                  );
                })}
                <button
                  onClick={() => setCustomWeights(null)}
                  className="text-xs text-fc-text-sec hover:text-fc-gold underline mt-1"
                >
                  Reset to preset
                </button>
              </div>
            )}
          </div>

          {similarLoading ? (
            <p className="text-fc-text-sec text-sm animate-pulse">Finding similar titles…</p>
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
              {similarFilms.map(film => (
                <Link
                  key={film.tconst}
                  to={`/title/${film.tconst}`}
                  className="flex gap-3 p-3 rounded-lg border border-fc-border hover:border-fc-gold/30 hover:bg-fc-card-hover transition-all group"
                >
                  {film.posterUrl && (
                    <img
                      src={film.posterUrl}
                      alt=""
                      className="w-12 h-[72px] object-cover rounded flex-shrink-0"
                      loading="lazy"
                    />
                  )}
                  <div className="min-w-0 flex-1">
                    <h3 className="text-sm font-display text-fc-text group-hover:text-fc-gold transition-colors line-clamp-1">
                      {film.primaryTitle}
                    </h3>
                    <p className="text-xs text-fc-text-sec mt-0.5">
                      {film.startYear}{film.averageRating != null && ` · ★ ${film.averageRating}`}
                    </p>
                    {film.matchReasons && film.matchReasons.length > 0 && (
                      <p className="text-[10px] text-fc-gold/70 mt-1 line-clamp-1">
                        {film.matchReasons[0]}
                      </p>
                    )}
                  </div>
                </Link>
              ))}
            </div>
          )}
        </div>
      )}

      {/* TMDB Recommendations — a separate, independent source from our
          own "Similar Films" algorithmic engine above. */}
      {title.recommendations && title.recommendations.length > 0 && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-4">
            You Might Also Like
          </h2>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
            {title.recommendations.map((rec, i) => {
              const card = (
                <div className="flex gap-3 p-3 rounded-lg border border-fc-border hover:border-fc-gold/30 hover:bg-fc-card-hover transition-all group">
                  {rec.posterUrl && (
                    <img
                      src={rec.posterUrl}
                      alt=""
                      className="w-12 h-[72px] object-cover rounded flex-shrink-0"
                      loading="lazy"
                    />
                  )}
                  <div className="min-w-0 flex-1">
                    <h3 className="text-sm font-display text-fc-text group-hover:text-fc-gold transition-colors line-clamp-1">
                      {rec.title}
                    </h3>
                    {rec.voteAverage != null && (
                      <p className="text-xs text-fc-text-sec mt-0.5">
                        ★ {rec.voteAverage.toFixed(1)}
                      </p>
                    )}
                    {rec.isWatched && (
                      <span className="inline-block mt-1 text-[10px] bg-fc-gold/10 text-fc-gold px-1.5 py-0.5 rounded">
                        Watched
                      </span>
                    )}
                  </div>
                </div>
              );
              return rec.tconst ? (
                <Link key={`${rec.title}-${i}`} to={`/title/${rec.tconst}`}>
                  {card}
                </Link>
              ) : (
                <div key={`${rec.title}-${i}`}>{card}</div>
              );
            })}
          </div>
        </div>
      )}

      {/* Cast & Crew */}
      {title.cast &&
        title.cast.length > 0 &&
        (() => {
          const CAST_CATS = new Set(["actor", "actress", "self"]);
          const castMembers = title.cast.filter(m => CAST_CATS.has(m.category));
          const crewMembers = title.cast.filter(
            m => !CAST_CATS.has(m.category),
          );

          // Group crew by dept for cleaner display
          const CREW_ORDER = [
            "director",
            "writer",
            "producer",
            "composer",
            "cinematographer",
            "editor",
          ];
          const CREW_LABELS = {
            director: "Direction",
            writer: "Writing",
            producer: "Production",
            composer: "Music",
            cinematographer: "Cinematography",
            editor: "Editing",
          };
          const crewGrouped = {};
          for (const m of crewMembers) {
            const dept = CREW_LABELS[m.category] || m.category;
            if (!crewGrouped[dept]) crewGrouped[dept] = [];
            crewGrouped[dept].push(m);
          }
          const crewDepts = Object.entries(crewGrouped).sort((a, b) => {
            const ai = CREW_ORDER.indexOf(a[1][0]?.category);
            const bi = CREW_ORDER.indexOf(b[1][0]?.category);
            return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi);
          });

          const PersonLink = ({ member }) => (
            <Link
              to={`/person/${member.nconst}`}
              className="flex items-center gap-3 p-2 rounded-lg hover:bg-fc-card-hover transition-colors group/member"
            >
              {member.profileUrl ? (
                <img
                  src={member.profileUrl}
                  alt={member.name}
                  className="w-10 h-10 rounded-full object-cover border border-fc-border"
                  loading="lazy"
                />
              ) : (
                <div className="w-10 h-10 rounded-full bg-fc-bg-sec border border-fc-border flex items-center justify-center text-sm text-fc-text-sec">
                  {member.name?.[0] || "?"}
                </div>
              )}
              <div className="min-w-0">
                <div className="text-sm text-fc-text group-hover/member:text-fc-gold transition-colors truncate">
                  {member.name}
                </div>
                {member.characters && member.characters !== "\\N" && (
                  <div className="text-xs text-fc-text-sec/70 truncate">
                    {member.characters.replace(/[\[\]"]/g, "")}
                  </div>
                )}
              </div>
            </Link>
          );

          return (
            <div className="space-y-6">
              {/* Cast */}
              {castMembers.length > 0 && (
                <div className="bg-fc-card border border-fc-border rounded-xl p-6">
                  <h2 className="font-display text-xl text-fc-text mb-4 flex items-center gap-2">
                    🎭 Cast
                    <span className="text-sm font-normal text-fc-text-sec">
                      ({castMembers.length})
                    </span>
                  </h2>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-1">
                    {castMembers.map((member, i) => (
                      <PersonLink
                        key={`${member.nconst}-cast-${i}`}
                        member={member}
                      />
                    ))}
                  </div>
                </div>
              )}

              {/* Crew */}
              {crewDepts.length > 0 && (
                <div className="bg-fc-card border border-fc-border rounded-xl p-6">
                  <h2 className="font-display text-xl text-fc-text mb-4 flex items-center gap-2">
                    🎬 Crew
                    <span className="text-sm font-normal text-fc-text-sec">
                      ({crewMembers.length})
                    </span>
                  </h2>
                  <div className="space-y-4">
                    {crewDepts.map(([dept, members]) => (
                      <div key={dept}>
                        <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/60 font-semibold mb-2 border-b border-fc-border/30 pb-1">
                          {dept}
                        </h3>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-1">
                          {members.map((member, i) => (
                            <PersonLink
                              key={`${member.nconst}-crew-${i}`}
                              member={member}
                            />
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          );
        })()}

      {/* Alternative Titles */}
      {title.alternativeTitles && title.alternativeTitles.length > 0 && (
        <div className="bg-fc-card border border-fc-border rounded-xl p-6">
          <h2 className="font-display text-xl text-fc-text mb-4">
            Alternative Titles
          </h2>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-fc-text-sec text-left border-b border-fc-border">
                  <th className="pb-2 pr-4 font-medium">Title</th>
                  <th className="pb-2 pr-4 font-medium">Region</th>
                  <th className="pb-2 pr-4 font-medium">Language</th>
                  <th className="pb-2 font-medium">Type</th>
                </tr>
              </thead>
              <tbody>
                {title.alternativeTitles.map((aka, i) => (
                  <tr
                    key={i}
                    className={`border-b border-fc-border/30 ${
                      aka.isOriginalTitle ? "bg-fc-gold/5" : ""
                    }`}
                  >
                    <td className="py-2 pr-4 text-fc-text">
                      {aka.title}
                      {aka.isOriginalTitle && (
                        <span className="ml-2 text-[10px] bg-fc-gold/20 text-fc-gold px-1.5 py-0.5 rounded">
                          Original
                        </span>
                      )}
                    </td>
                    <td className="py-2 pr-4 text-fc-text-sec">
                      {aka.region || "—"}
                    </td>
                    <td className="py-2 pr-4 text-fc-text-sec">
                      {aka.language || "—"}
                    </td>
                    <td className="py-2 text-fc-text-sec">
                      {aka.types || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

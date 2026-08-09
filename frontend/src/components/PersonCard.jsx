import React, { useState } from "react";
import CompletionRing from "./CompletionRing";

const GENDER_LABEL = {
  female: "♀ Female",
  male: "♂ Male",
  "non-binary": "⚧ Non-binary",
};

export default function PersonCard({
  person,
  watched,
  total,
  onEnrich,
  enriching,
  citizenship,
}) {
  const [bioExpanded, setBioExpanded] = useState(false);
  const [showGallery, setShowGallery] = useState(false);
  const e = person.enrichment;
  const hasPhoto = e?.profileUrl;
  const hasBio = e?.biography && e.biography.length > 0;
  const bioShort = hasBio && e.biography.length > 300;
  const hasImages = e?.images?.length > 1;

  // Prefer enrichment birthday/deathday over IMDb years
  const birthday = e?.birthday || null;
  const deathday = e?.deathday || null;

  const formatDate = d => {
    if (!d) return null;
    try {
      return new Date(d + "T00:00:00").toLocaleDateString("en-US", {
        year: "numeric",
        month: "long",
        day: "numeric",
      });
    } catch {
      return d;
    }
  };

  const age = (() => {
    if (!birthday) return null;
    const ref = deathday || new Date().toISOString().slice(0, 10);
    const b = new Date(birthday + "T00:00:00");
    const r = new Date(ref + "T00:00:00");
    let a = r.getFullYear() - b.getFullYear();
    if (
      r.getMonth() < b.getMonth() ||
      (r.getMonth() === b.getMonth() && r.getDate() < b.getDate())
    )
      a--;
    return a > 0 ? a : null;
  })();

  return (
    <div className="bg-fc-card border border-fc-border rounded-xl overflow-hidden">
      {/* Main content */}
      <div className="p-6">
        <div className="flex items-start gap-5">
          {/* Left column: photo + completion */}
          <div className="flex-shrink-0 flex flex-col items-center gap-3">
            {hasPhoto ? (
              <img
                src={e.profileHdUrl || e.profileUrl}
                alt={person.name}
                className="w-28 h-28 rounded-xl object-cover border-2 border-fc-border shadow-lg cursor-pointer hover:ring-2 hover:ring-fc-gold/40 transition-all"
                loading="lazy"
                onClick={() => hasImages && setShowGallery(!showGallery)}
                title={hasImages ? "Click to see more photos" : ""}
              />
            ) : (
              <div className="w-28 h-28 rounded-xl bg-fc-bg-sec border-2 border-fc-border flex items-center justify-center">
                <span className="text-3xl text-fc-text-sec/40">
                  {person.name?.[0] || "?"}
                </span>
              </div>
            )}
            <CompletionRing watched={watched} total={total} size={60} />
          </div>

          {/* Right column: info */}
          <div className="flex-1 min-w-0">
            {/* Name + gender */}
            <h2 className="font-display text-2xl text-fc-text truncate">
              {person.name}
            </h2>
            {e?.nativeName && e.nativeName !== person.name && (
              <p className="text-sm text-fc-text-sec/70 mt-0.5" lang={e.nativeNameLang || undefined}>
                {e.nativeName}
              </p>
            )}

            {/* Metadata row */}
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mt-1.5 text-sm text-fc-text-sec">
              {citizenship?.length > 0 && (
                <span className="text-fc-text-sec/70">
                  {citizenship.join(" / ")}
                </span>
              )}
              {birthday && (
                <span>
                  Born {formatDate(birthday)}
                  {age && !deathday && (
                    <span className="text-fc-text-sec/50"> (age {age})</span>
                  )}
                </span>
              )}
              {deathday && (
                <span>
                  Died {formatDate(deathday)}
                  {age && (
                    <span className="text-fc-text-sec/50"> (age {age})</span>
                  )}
                </span>
              )}
              {!birthday && person.birthYear && (
                <span>
                  {person.birthYear}
                  {person.deathYear ? `–${person.deathYear}` : ""}
                </span>
              )}
              {e?.placeOfBirth && (
                <span className="text-fc-text-sec/70">📍 {e.placeOfBirth}</span>
              )}
              {e?.gender && GENDER_LABEL[e.gender] && (
                <span className="text-xs bg-fc-bg-sec border border-fc-border rounded px-2 py-0.5">
                  {GENDER_LABEL[e.gender]}
                </span>
              )}
            </div>

            {/* Professions */}
            {person.professions && person.professions.length > 0 && (
              <div className="flex flex-wrap gap-1.5 mt-3">
                {person.professions.map(p => (
                  <span
                    key={p}
                    className="text-xs bg-fc-gold/10 text-fc-gold border border-fc-gold/20 rounded px-2 py-0.5 capitalize"
                  >
                    {p}
                  </span>
                ))}
              </div>
            )}

            {/* Also known as */}
            {e?.alsoKnownAs?.length > 0 && (
              <p
                className="text-xs text-fc-text-sec/50 mt-2 truncate"
                title={e.alsoKnownAs.join(", ")}
              >
                Also known as: {e.alsoKnownAs.slice(0, 4).join(", ")}
                {e.alsoKnownAs.length > 4 && ` +${e.alsoKnownAs.length - 4}`}
              </p>
            )}

            {/* Links */}
            <div className="flex items-center gap-3 mt-3">
              <a
                href={`https://www.imdb.com/name/${person.nconst}/`}
                target="_blank"
                rel="noopener noreferrer"
                className="text-xs text-fc-gold hover:text-fc-amber transition-colors"
              >
                IMDb ↗
              </a>
              {e?.tmdbId && (
                <a
                  href={`https://www.themoviedb.org/person/${e.tmdbId}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-xs text-fc-gold hover:text-fc-amber transition-colors"
                >
                  TMDB ↗
                </a>
              )}
              {e?.homepage && (
                <a
                  href={e.homepage}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-xs text-fc-gold hover:text-fc-amber transition-colors"
                >
                  Website ↗
                </a>
              )}
              {hasImages && (
                <button
                  onClick={() => setShowGallery(!showGallery)}
                  className="text-xs text-fc-gold hover:text-fc-amber transition-colors cursor-pointer"
                >
                  {showGallery ? "Hide photos" : `📸 ${e.images.length} photos`}
                </button>
              )}
              {!e && onEnrich && (
                <button
                  onClick={onEnrich}
                  disabled={enriching}
                  className="text-xs text-fc-gold hover:text-fc-amber transition-colors cursor-pointer disabled:opacity-50"
                >
                  {enriching ? "Enriching…" : "🔄 Fetch metadata"}
                </button>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Biography - separate section with divider */}
      {hasBio && (
        <div className="px-6 pb-5 pt-0">
          <div className="border-t border-fc-border/50 pt-4">
            <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/50 font-semibold mb-2">
              Biography
            </h3>
            <p className="text-sm text-fc-text-sec/80 leading-relaxed">
              {bioShort && !bioExpanded
                ? e.biography.slice(0, 300) + "… "
                : e.biography + " "}
              {bioShort && (
                <button
                  onClick={() => setBioExpanded(!bioExpanded)}
                  className="text-fc-gold hover:text-fc-amber transition-colors text-xs cursor-pointer"
                >
                  {bioExpanded ? "Show less" : "Read more"}
                </button>
              )}
            </p>
          </div>
        </div>
      )}

      {/* Photo gallery */}
      {showGallery && hasImages && (
        <div className="px-6 pb-5">
          <div className="border-t border-fc-border/50 pt-4">
            <h3 className="text-xs uppercase tracking-wider text-fc-text-sec/50 font-semibold mb-3">
              Photos
            </h3>
            <div className="flex gap-2 overflow-x-auto pb-2">
              {e.images.map((img, i) => (
                <a
                  key={i}
                  href={img.originalUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="flex-shrink-0"
                >
                  <img
                    src={img.url}
                    alt={`${person.name} photo ${i + 1}`}
                    className="h-32 rounded-lg object-cover hover:ring-2 hover:ring-fc-gold/40 transition-all"
                    loading="lazy"
                  />
                </a>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

import React from "react";
import { Link } from "react-router-dom";

export default function PersonChip({
  name,
  nconst,
  profileUrl,
  professions,
  creditCount,
  onRemove,
}) {
  return (
    <span
      className="inline-flex items-center gap-2 bg-fc-card border border-fc-border
                     rounded-full pl-1 pr-3 py-1 text-sm text-fc-text group"
    >
      {/* Avatar */}
      <Link
        to={`/person/${nconst}`}
        onClick={e => e.stopPropagation()}
        className="flex-shrink-0"
        title={`Go to ${name}'s page`}
      >
        {profileUrl ? (
          <img
            src={profileUrl}
            alt={name}
            className="w-7 h-7 rounded-full object-cover"
            loading="lazy"
          />
        ) : (
          <span
            className="w-7 h-7 rounded-full bg-fc-bg-sec flex items-center justify-center
                          text-xs text-fc-text-sec"
          >
            {name?.[0] || "?"}
          </span>
        )}
      </Link>

      {/* Name + meta */}
      <span className="min-w-0">
        <Link
          to={`/person/${nconst}`}
          onClick={e => e.stopPropagation()}
          className="hover:text-fc-gold transition-colors"
        >
          {name}
        </Link>
        {(professions?.length > 0 || creditCount > 0) && (
          <span className="text-[10px] text-fc-text-sec/60 ml-1.5">
            {professions?.slice(0, 2).join(", ")}
            {creditCount > 0 && <span className="ml-1">· {creditCount}</span>}
          </span>
        )}
      </span>

      {onRemove && (
        <button
          onClick={e => {
            e.stopPropagation();
            onRemove(nconst);
          }}
          className="text-fc-text-sec hover:text-fc-red transition-colors ml-0.5 cursor-pointer"
          title="Remove"
          aria-label={`Remove ${name}`}
        >
          ✕
        </button>
      )}
    </span>
  );
}

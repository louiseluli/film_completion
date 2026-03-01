import React from "react";

/**
 * SVG donut-chart completion ring.
 * Size is controlled via the `size` prop (px).
 */
export default function CompletionRing({ watched, total, size = 120 }) {
  const pct = total > 0 ? (watched / total) * 100 : 0;
  const r = (size - 12) / 2;
  const circumference = 2 * Math.PI * r;
  const offset = circumference - (pct / 100) * circumference;

  const color = pct === 100 ? "#4ba870" : pct >= 50 ? "#c9a84c" : "#c44b4b";

  return (
    <div className="relative inline-flex items-center justify-center">
      <svg
        width={size}
        height={size}
        className="completion-ring"
        viewBox={`0 0 ${size} ${size}`}
      >
        {/* background track */}
        <circle
          cx={size / 2}
          cy={size / 2}
          r={r}
          fill="none"
          stroke="#1a1a28"
          strokeWidth="8"
        />
        {/* progress arc */}
        <circle
          cx={size / 2}
          cy={size / 2}
          r={r}
          fill="none"
          stroke={color}
          strokeWidth="8"
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={offset}
        />
      </svg>
      <div className="absolute flex flex-col items-center">
        <span className="text-2xl font-bold text-fc-text font-display">
          {Math.round(pct)}%
        </span>
        <span className="text-[10px] text-fc-text-sec mt-0.5">
          {watched}/{total}
        </span>
      </div>
    </div>
  );
}

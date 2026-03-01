import React from "react";

export default function CompletionBar({ watched, total, className }) {
  const pct = total > 0 ? (watched / total) * 100 : 0;
  const rounded = Math.round(pct * 10) / 10;

  return (
    <div className={className}>
      <div className="flex justify-between items-baseline mb-1.5">
        <span className="text-sm text-fc-text-sec">
          <span className="text-fc-gold font-semibold">{watched}</span> of{" "}
          <span className="font-semibold">{total}</span> films watched
        </span>
        <span
          className={`text-sm font-semibold ${
            pct === 100
              ? "text-fc-green"
              : pct >= 50
                ? "text-fc-gold"
                : "text-fc-red"
          }`}
        >
          {rounded}%
        </span>
      </div>
      <div className="w-full h-2.5 bg-fc-bg-sec rounded-full overflow-hidden">
        <div
          className="h-full rounded-full transition-all duration-700 ease-out"
          style={{
            width: `${pct}%`,
            background:
              pct === 100
                ? "#4ba870"
                : "linear-gradient(90deg, #c9a84c, #e8a838)",
          }}
        />
      </div>
    </div>
  );
}

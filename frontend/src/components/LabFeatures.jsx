import React, { useState, useEffect, useRef, useCallback } from "react";
import {
  getLabFeaturePreviewStatus,
  getLabTitleInspector,
  getLabRankingPreview,
  searchTitle,
} from "../api";

/**
 * Advanced / Lab -> Feature Preview (R4-2C.2A).
 *
 * Read-only diagnostic surface: compares the current legacy feature
 * store against a validated COMPLETE shadow build, side by side.
 * Never active before any shadow generation exists — every section
 * degrades to a clear "not available yet" state rather than an error.
 */

const CORE_ORDER = ["genre", "keyword", "text", "metadata", "mood", "quality", "person"];
const EXCLUDED_ORDER = ["watch2vec", "nn_embedding"];
// Two distinct key vocabularies map to these same human labels:
// the manifest/component-diagnostics API uses "nn_embedding", while the
// ranking breakdown (scorers.ScorerRegistry) uses the scorer registry's
// own name "nn" for the exact same component — see scorers.NNScorer
// (name="nn", column="nn_embedding"). Both must resolve to the SAME
// label, and "nn" must never collide with "watch2vec"'s label (R4-2C.2A
// browser-QA finding: it previously did, showing "Watch2Vec" twice in
// the component breakdown — the second one was actually NN/Autoencoder).
const COMPONENT_LABELS = {
  genre: "Genre", keyword: "Keywords", text: "Text", metadata: "Metadata",
  mood: "Mood", quality: "Quality", person: "People",
  watch2vec: "Watch2Vec",
  nn: "NN / Autoencoder", nn_embedding: "NN / Autoencoder",
};

export default function LabFeatures() {
  const [status, setStatus] = useState(null);
  const [statusError, setStatusError] = useState(null);
  const [selectedBuildId, setSelectedBuildId] = useState("");

  const [query, setQuery] = useState("");
  const [searchResults, setSearchResults] = useState([]);
  const debounceRef = useRef(null);

  const [selectedTconst, setSelectedTconst] = useState(null);
  const [titleData, setTitleData] = useState(null);
  const [titleLoading, setTitleLoading] = useState(false);

  const [rankingData, setRankingData] = useState(null);
  const [rankingLoading, setRankingLoading] = useState(false);
  // R4-2C.2B.2B: independent per-row expansion (was a single `expandedKey`,
  // which meant opening one ranking row closed whichever other row was
  // open — Louise explicitly wants to compare several explanations at
  // once). A Set of "current:tconst" / "shadow:tconst" keys, each toggled
  // independently.
  const [expandedKeys, setExpandedKeys] = useState(() => new Set());
  // R4-2C.2B.2C.1: a SEPARATE Set for the nested "Full component
  // breakdown" disclosure inside each row — independent of whether the
  // outer row itself is expanded, so bulk controls can target either
  // level without conflating "show the row" and "show every component
  // line inside every row".
  const [expandedBreakdowns, setExpandedBreakdowns] = useState(() => new Set());

  // R4-2C.2B.2B: this is the Advanced/Lab diagnostic page — vector
  // diagnostics (dimension/norm/zero-evidence) should be visible by
  // default rather than requiring Louise to press "Show" every time.
  const [showAdvanced, setShowAdvanced] = useState(true);

  useEffect(() => {
    getLabFeaturePreviewStatus()
      .then(setStatus)
      .catch(e => setStatusError(e.message));
  }, []);

  // R4-2C.2B.2B: auto-select the only/newest validated COMPLETE shadow
  // build once status loads, instead of silently defaulting to a
  // legacy-only comparison the user has to notice and fix manually.
  // `status.builds` is already ordered created_at DESC (see
  // pipeline/feature_lab.py's list_shadow_builds), so the first
  // selectable (COMPLETE) entry is the newest one. Runs once, when
  // `status` first loads — a later deliberate manual selection of
  // "— none (legacy only) —" is never overridden, since this effect
  // never fires again afterward (its only dependency, `status`, does
  // not change again after the initial fetch).
  useEffect(() => {
    if (!status || selectedBuildId) return;
    const selectable = (status.builds || []).filter(b => b.selectable);
    if (selectable.length > 0) {
      setSelectedBuildId(selectable[0].buildId);
    }
  }, [status]);

  const doSearch = useCallback(async q => {
    if (q.length < 2) {
      setSearchResults([]);
      return;
    }
    try {
      const data = await searchTitle(q);
      setSearchResults(data.results || []);
    } catch {
      setSearchResults([]);
    }
  }, []);

  function handleQueryChange(e) {
    const val = e.target.value;
    setQuery(val);
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => doSearch(val), 220);
  }

  function selectTitle(t) {
    setSelectedTconst(t.tconst);
    setQuery(t.primaryTitle);
    setSearchResults([]);
  }

  useEffect(() => {
    if (!selectedTconst) return;
    setExpandedKeys(new Set());
    setExpandedBreakdowns(new Set());
    setTitleLoading(true);
    getLabTitleInspector(selectedTconst, selectedBuildId || null)
      .then(setTitleData)
      .catch(e => setTitleData({ error: e.message }))
      .finally(() => setTitleLoading(false));
    setRankingLoading(true);
    getLabRankingPreview(selectedTconst, { buildId: selectedBuildId || null, n: 8 })
      .then(setRankingData)
      .catch(e => setRankingData({ error: e.message }))
      .finally(() => setRankingLoading(false));
  }, [selectedTconst, selectedBuildId]);

  const selectableBuilds = (status?.builds || []).filter(b => b.selectable);
  const hasShadow = !!selectedBuildId;
  const selectedBuildSummary = selectableBuilds.find(b => b.buildId === selectedBuildId)?.summary;

  return (
    <div className="animate-fade-in-up space-y-8 pb-16">
      {/* ─── Header ─── */}
      <div>
        <h1 className="font-display text-3xl text-fc-text">Feature Preview</h1>
        <p className="text-fc-text-sec mt-1 max-w-2xl">
          Compare the current feature store with a shadow generation before anything becomes active.
        </p>
        <div className="mt-4 bg-fc-amber/10 border border-fc-amber/40 rounded-lg px-4 py-2.5 inline-flex flex-wrap items-center gap-2">
          <span className="text-fc-amber font-semibold text-sm tracking-wide">PREVIEW ONLY</span>
          <span className="text-fc-text-sec text-sm">— does not change the active recommendation system</span>
        </div>
      </div>

      {/* ─── Section 1: Build status ─── */}
      <section className="bg-fc-card border border-fc-border rounded-xl p-5">
        <h2 className="font-display text-lg text-fc-text mb-3">Build status</h2>
        {statusError && (
          <p className="text-fc-red text-sm">Could not load feature-store status: {statusError}</p>
        )}
        {status && (
          <div className="grid sm:grid-cols-2 gap-4">
            <div className="bg-fc-bg-sec border border-fc-border rounded-lg p-4">
              <div className="text-xs uppercase tracking-wide text-fc-text-sec/70 mb-1">Current</div>
              <div className="text-fc-text font-medium">{status.legacy.label}</div>
              <div className="text-sm text-fc-text-sec mt-1">
                {status.legacy.rowCount.toLocaleString()} titles · legacy / unmanifested
              </div>
            </div>
            <div className="bg-fc-bg-sec border border-fc-border rounded-lg p-4">
              <div className="text-xs uppercase tracking-wide text-fc-text-sec/70 mb-1">Shadow</div>
              {selectableBuilds.length === 0 ? (
                <>
                  <div className="text-fc-text mt-0.5">No shadow generation exists yet.</div>
                  <p className="text-xs text-fc-text-sec/70 mt-1.5">
                    The current application is still using the legacy feature store. This is
                    expected before the controlled shadow-build phase.
                  </p>
                </>
              ) : (
                <select
                  value={selectedBuildId}
                  onChange={e => setSelectedBuildId(e.target.value)}
                  className="w-full bg-fc-bg border border-fc-border rounded px-2 py-1.5 text-sm text-fc-text mt-1 focus:outline-none focus:border-fc-gold/50"
                >
                  <option value="">— none (legacy only) —</option>
                  {selectableBuilds.map(b => (
                    <option key={b.buildId} value={b.buildId}>
                      {b.buildId} · {b.rowCount?.toLocaleString()} titles · {b.createdAt}
                    </option>
                  ))}
                </select>
              )}
            </div>
          </div>
        )}
        {status && status.builds.length > 0 && (
          <details className="mt-3 text-xs text-fc-text-sec">
            <summary className="cursor-pointer hover:text-fc-text transition-colors">
              Build history ({status.builds.length})
            </summary>
            <ul className="mt-2 space-y-1">
              {status.builds.map(b => (
                <li key={b.buildId}>
                  <span className="font-mono">{b.buildId}</span> — {b.status}
                  {b.failureReason ? `: ${b.failureReason}` : ""}
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>

      {/* ─── Section 2: Feature health ─── */}
      {status && (
        <section className="bg-fc-card border border-fc-border rounded-xl p-5">
          <h2 className="font-display text-lg text-fc-text mb-3">Feature health</h2>
          <FeatureHealthTable
            legacy={status.legacy}
            shadowSummary={selectedBuildSummary}
            hasShadow={hasShadow}
          />
          <p className="text-xs text-fc-text-sec/70 mt-3">
            Taste-cluster redesign is a later phase and is not part of this preview.
          </p>
        </section>
      )}

      {/* ─── Section 3: Movie inspector ─── */}
      <section className="bg-fc-card border border-fc-border rounded-xl p-5">
        <h2 className="font-display text-lg text-fc-text mb-3">Movie inspector</h2>
        <div className="relative max-w-md">
          <input
            type="text"
            value={query}
            onChange={handleQueryChange}
            placeholder="Search a movie…"
            aria-label="Search a movie to inspect"
            className="w-full bg-fc-bg-sec border border-fc-border rounded-lg px-4 py-2.5
                       text-fc-text placeholder:text-fc-text-sec/50
                       focus:outline-none focus:border-fc-gold/50 transition-colors"
          />
          {searchResults.length > 0 && (
            <ul className="absolute z-40 left-0 right-0 mt-1 bg-fc-card border border-fc-border rounded-lg shadow-xl max-h-72 overflow-auto">
              {searchResults.map(t => {
                const hasDistinctOriginal = t.originalTitle && t.originalTitle !== t.primaryTitle;
                return (
                  <li
                    key={t.tconst}
                    onClick={() => selectTitle(t)}
                    className="px-4 py-2 text-sm cursor-pointer hover:bg-fc-card-hover border-b border-fc-border/30 last:border-b-0"
                  >
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="text-fc-text truncate">{t.primaryTitle}</span>
                      <span className="text-fc-text-sec/60 text-xs flex-shrink-0">
                        {t.startYear || ""}{t.titleType ? ` · ${t.titleType}` : ""}
                      </span>
                    </div>
                    {hasDistinctOriginal && (
                      <div className="text-fc-text-sec/60 text-xs italic truncate">
                        Original: {t.originalTitle}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {!selectedTconst && (
          <p className="text-sm text-fc-text-sec/60 mt-4">
            Search for a movie you know well to see how its features compare.
          </p>
        )}

        {selectedTconst && (
          <div className="mt-5">
            {titleLoading && <p className="text-fc-text-sec text-sm">Loading…</p>}
            {titleData && !titleData.error && (
              <TitleInspectorCard data={titleData} hasShadow={hasShadow} showAdvanced={showAdvanced} />
            )}
            {titleData?.error && <p className="text-fc-red text-sm">{titleData.error}</p>}
          </div>
        )}
      </section>

      {/* ─── Section 4: Feature Ranking Preview ─── */}
      {selectedTconst && (
        <section className="bg-fc-card border border-fc-border rounded-xl p-5">
          <div className="flex items-start justify-between gap-4 mb-1">
            <h2 className="font-display text-lg text-fc-text">Feature Ranking Preview</h2>
            {rankingData && !rankingData.error && (
              <div className="flex items-center gap-3 flex-shrink-0 flex-wrap justify-end">
                <button
                  onClick={() => setExpandedKeys(allRankingRowKeys(rankingData))}
                  className="text-xs text-fc-text-sec/70 hover:text-fc-text-sec underline"
                >
                  Expand all results
                </button>
                <button
                  onClick={() => setExpandedKeys(new Set())}
                  className="text-xs text-fc-text-sec/70 hover:text-fc-text-sec underline"
                >
                  Collapse all results
                </button>
                <span className="text-fc-text-sec/30">|</span>
                <button
                  onClick={() => {
                    const allKeys = allRankingRowKeys(rankingData);
                    setExpandedKeys(allKeys);
                    setExpandedBreakdowns(allKeys);
                  }}
                  className="text-xs text-fc-text-sec/70 hover:text-fc-text-sec underline"
                >
                  Expand all breakdowns
                </button>
                <button
                  onClick={() => setExpandedBreakdowns(new Set())}
                  className="text-xs text-fc-text-sec/70 hover:text-fc-text-sec underline"
                >
                  Collapse all breakdowns
                </button>
              </div>
            )}
          </div>
          <p className="text-xs text-fc-text-sec/70 mb-4 max-w-2xl">
            Title Similarity — an A/B diagnostic for feature representations, using the same
            scoring machinery as the title-detail "similar titles" list. This is <strong>not</strong>{" "}
            the full Home recommendation feed (no diversity re-rank, no popularity de-bias, no
            themed sections).
            {hasShadow && (
              <>
                {" "}Current and Shadow are scored over the same fixed candidate set for this
                diagnostic, so rank changes reflect the feature representations, not which
                candidates were considered.
              </>
            )}
          </p>
          {rankingLoading && <p className="text-fc-text-sec text-sm">Computing…</p>}
          {rankingData && !rankingData.error && (
            <RankingComparison
              data={rankingData}
              hasShadow={hasShadow}
              expandedKeys={expandedKeys}
              setExpandedKeys={setExpandedKeys}
              expandedBreakdowns={expandedBreakdowns}
              setExpandedBreakdowns={setExpandedBreakdowns}
            />
          )}
          {rankingData?.error && <p className="text-fc-red text-sm">{rankingData.error}</p>}
        </section>
      )}

      {/* ─── Section 5: Advanced details toggle ─── */}
      {(titleData || rankingData) && (
        <div className="flex items-center justify-between">
          <button
            onClick={() => setShowAdvanced(s => !s)}
            className="text-xs text-fc-text-sec/70 hover:text-fc-text-sec underline"
          >
            {showAdvanced ? "Hide" : "Show"} vector diagnostics
          </button>
          {showAdvanced && selectedBuildSummary && (
            <span className="text-xs text-fc-text-sec/60 font-mono">
              build={selectedBuildId} · contract={selectedBuildSummary.builderContractId} · fp={selectedBuildSummary.fingerprintShort}
            </span>
          )}
        </div>
      )}
    </div>
  );
}

// ─── Feature health matrix ───

function FeatureHealthTable({ legacy, shadowSummary, hasShadow }) {
  const rows = [...CORE_ORDER, ...EXCLUDED_ORDER];
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-fc-text-sec/70 text-xs uppercase tracking-wide">
            <th className="pb-2 pr-4 font-medium">Component</th>
            <th className="pb-2 pr-4 font-medium">Current</th>
            <th className="pb-2 font-medium">Shadow</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(name => {
            const legacyComp = legacy.components[name];
            const shadowComp = shadowSummary?.components?.[name];
            const isExcludedComponent = name === "watch2vec" || name === "nn_embedding";
            return (
              <tr key={name} className="border-t border-fc-border/40">
                <td className="py-2 pr-4 text-fc-text">{COMPONENT_LABELS[name]}</td>
                <td className="py-2 pr-4">
                  {legacyComp?.available ? (
                    <span className="text-fc-green">
                      ✓{legacyComp.dimension ? ` ${legacyComp.dimension}d` : ""}
                    </span>
                  ) : (
                    <span className="text-fc-text-sec/50">—</span>
                  )}
                </td>
                <td className="py-2">
                  {!hasShadow ? (
                    <span className="text-fc-text-sec/50">—</span>
                  ) : isExcludedComponent ? (
                    <span className="text-fc-text-sec/70 italic text-xs">
                      Excluded from this core shadow generation
                    </span>
                  ) : shadowComp?.available ? (
                    <span className="text-fc-green">
                      ✓{shadowComp.dimension ? ` ${shadowComp.dimension}d` : ""}
                    </span>
                  ) : (
                    <span className="text-fc-text-sec/50">—</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// ─── Movie inspector ───

function TitleInspectorCard({ data, hasShadow, showAdvanced }) {
  const { movie, current, shadow, shadowError } = data;
  return (
    <div>
      <div className="flex items-center gap-4 mb-4">
        {movie?.posterUrl ? (
          <img src={movie.posterUrl} alt="" className="w-16 h-24 object-cover rounded flex-shrink-0" />
        ) : (
          <div className="w-16 h-24 bg-fc-bg-sec rounded flex items-center justify-center text-2xl flex-shrink-0">
            🎬
          </div>
        )}
        <div className="min-w-0">
          <div className="font-display text-lg text-fc-text truncate">{movie?.primaryTitle}</div>
          {movie?.originalTitle && movie.originalTitle !== movie.primaryTitle && (
            <div className="text-sm text-fc-text-sec/70 italic truncate">
              Original title: {movie.originalTitle}
            </div>
          )}
          <div className="text-sm text-fc-text-sec">
            {movie?.startYear} · {movie?.titleType}
            {movie?.isWatched && <span className="ml-2 text-fc-green">Watched</span>}
          </div>
          {movie?.genres?.length > 0 && (
            <div className="flex flex-wrap gap-1 mt-1">
              {movie.genres.map(g => (
                <span
                  key={g}
                  className="text-[10px] bg-fc-bg-sec border border-fc-border rounded px-1.5 py-0.5 text-fc-text-sec"
                >
                  {g}
                </span>
              ))}
            </div>
          )}
        </div>
      </div>

      <div className="grid sm:grid-cols-2 gap-4">
        <ComponentDiagnosticsColumn title="Current (legacy)" components={current?.components} showAdvanced={showAdvanced} />
        {hasShadow ? (
          shadowError ? (
            <div className="bg-fc-bg-sec border border-fc-border rounded-lg p-3 text-sm text-fc-text-sec self-start">
              {shadowError}
            </div>
          ) : shadow ? (
            <ComponentDiagnosticsColumn title="Shadow" components={shadow.components} showAdvanced={showAdvanced} />
          ) : (
            <div className="bg-fc-bg-sec border border-fc-border rounded-lg p-3 text-sm text-fc-text-sec self-start">
              Available after shadow build.
            </div>
          )
        ) : (
          <div className="bg-fc-bg-sec border border-fc-border rounded-lg p-3 text-sm text-fc-text-sec/70 italic self-start">
            Build a validated shadow generation to compare.
          </div>
        )}
      </div>
    </div>
  );
}

function ComponentDiagnosticsColumn({ title, components, showAdvanced }) {
  if (!components) return null;
  return (
    <div className="bg-fc-bg-sec border border-fc-border rounded-lg p-3">
      <div className="text-xs uppercase tracking-wide text-fc-text-sec/70 mb-2">{title}</div>
      <ul className="space-y-1 text-sm">
        {[...CORE_ORDER, ...EXCLUDED_ORDER].map(name => {
          const c = components[name];
          if (!c) return null;
          return (
            <li key={name} className="flex justify-between items-baseline gap-2">
              <span className="text-fc-text-sec">{COMPONENT_LABELS[name]}</span>
              <span className="text-right">
                {c.available === false && c.reason === "excluded_from_this_shadow_generation" ? (
                  <span className="text-fc-text-sec/60 italic text-xs">excluded from this build</span>
                ) : c.available ? (
                  name === "person" ? (
                    <span className="text-fc-text">{c.count} people</span>
                  ) : (
                    <span className="text-fc-text">
                      {c.dimension != null ? `${c.dimension}d` : ""}
                      {c.isZero && <span className="text-fc-amber/80 text-xs ml-1">zero evidence</span>}
                      {showAdvanced && c.l2Norm != null && (
                        <span className="text-fc-text-sec/50 text-xs ml-1">‖v‖={c.l2Norm}</span>
                      )}
                    </span>
                  )
                ) : (
                  <span className="text-fc-text-sec/50">no evidence</span>
                )}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

// ─── Feature Ranking Preview ───

// R4-2C.2B.2B: every "current:tconst" / "shadow:tconst" key that could
// currently be rendered — used by the "Expand all" control.
function allRankingRowKeys(rankingData) {
  const keys = new Set();
  for (const r of rankingData?.current?.results || []) keys.add(`current:${r.tconst}`);
  for (const r of rankingData?.shadow?.results || []) keys.add(`shadow:${r.tconst}`);
  return keys;
}

function RankingComparison({
  data, hasShadow, expandedKeys, setExpandedKeys, expandedBreakdowns, setExpandedBreakdowns,
}) {
  const { current, shadow, comparison } = data;
  const comparisonByTconst = new Map((comparison?.comparisons || []).map(c => [c.tconst, c]));

  return (
    <div className="grid sm:grid-cols-2 gap-4">
      <div>
        <div className="text-xs uppercase tracking-wide text-fc-text-sec/70 mb-2">Current</div>
        {/* R4-2C.2B.2C.2B §16: Current's evidence below is reconstructed
            from present-day source rows, not a frozen legacy manifest —
            the legacy build has no snapshot proving these are the exact
            values that produced its stored vectors. One caveat here
            covers every row below rather than repeating it per-row. */}
        <p className="text-[11px] text-fc-text-sec/50 italic mb-2">
          Current source evidence (legacy build is unmanifested — shown values are today's source rows, not a proven historical snapshot)
        </p>
        {current?.available === false ? (
          <p className="text-sm text-fc-text-sec/70">{current.reason}</p>
        ) : (
          <ol className="space-y-1">
            {(current?.results || []).map(r => (
              <RankingRow
                key={r.tconst}
                keyPrefix="current"
                result={r}
                delta={comparisonByTconst.get(r.tconst)}
                hasShadow={hasShadow}
                expandedKeys={expandedKeys}
                setExpandedKeys={setExpandedKeys}
                expandedBreakdowns={expandedBreakdowns}
                setExpandedBreakdowns={setExpandedBreakdowns}
              />
            ))}
            {current?.results?.length === 0 && (
              <li className="text-sm text-fc-text-sec/60">No unwatched candidates found.</li>
            )}
          </ol>
        )}
      </div>
      <div>
        <div className="text-xs uppercase tracking-wide text-fc-text-sec/70 mb-2">Shadow</div>
        {!hasShadow ? (
          <p className="text-sm text-fc-text-sec/70 italic">
            Build a validated shadow generation to compare.
          </p>
        ) : shadow?.available === false ? (
          <p className="text-sm text-fc-text-sec/70">{shadow.reason}</p>
        ) : (
          <ol className="space-y-1">
            {(shadow?.results || []).map(r => (
              <RankingRow
                key={r.tconst}
                keyPrefix="shadow"
                result={r}
                delta={comparisonByTconst.get(r.tconst)}
                hasShadow={hasShadow}
                expandedKeys={expandedKeys}
                setExpandedKeys={setExpandedKeys}
                expandedBreakdowns={expandedBreakdowns}
                setExpandedBreakdowns={setExpandedBreakdowns}
              />
            ))}
            {shadow?.results?.length === 0 && (
              <li className="text-sm text-fc-text-sec/60">No unwatched candidates found.</li>
            )}
          </ol>
        )}
      </div>
    </div>
  );
}

// R4-2C.2B.2C.2: real per-component evidence — replaces a bare
// "sim 0.xx" number with the actual stored data a component matched
// (or truthfully didn't match) on. Never fabricates term-level
// attribution for components that aren't honestly decomposable
// (text/mood/quality/legacy) — those show a disclosure note instead.
function ComponentEvidence({ entry, textEvidence }) {
  const ev = entry.evidence;
  if (entry.name === "genre" && ev) {
    // R4-2C.2B.2C.2B: shared canonical genres are computed from actual
    // COORDINATE overlap, not source provenance — TMDB/Wikidata
    // crosswalk entries turn on the SAME canonical coordinate an IMDb
    // genre would, so two titles can share a coordinate through
    // different sources (e.g. seed's "Musical" from Wikidata
    // enrichment, candidate's "Musical" from IMDb itself — still a
    // real shared coordinate). Legacy (Current) is IMDb-only by
    // construction, so it never shows per-source breakdown or the
    // QID/TF-IDF layers below — those don't exist in its 28d vector.
    if (ev.representation === "legacy") {
      return (
        <div className="text-fc-text-sec/70 mt-0.5">
          {ev.sharedCanonicalGenres.length > 0 ? (
            <>Shared canonical: {ev.sharedCanonicalGenres.join(", ")}</>
          ) : (
            <>No shared canonical genre — candidate: {ev.candidateCanonicalGenres.join(", ") || "none stored"}</>
          )}
        </div>
      );
    }
    const fmtCoords = coords => coords.map(c => `${c.genre} [${c.sources.join("+")}]`).join(", ") || "none";
    return (
      <div className="text-fc-text-sec/70 mt-0.5">
        <div>
          {ev.sharedCanonicalGenres.length > 0 ? (
            <>Shared canonical coordinates: {ev.sharedCanonicalGenres.join(", ")}</>
          ) : (
            <>No shared canonical coordinate</>
          )}
        </div>
        <div className="text-fc-text-sec/50">
          Seed: {fmtCoords(ev.seedCanonicalCoordinates)} — Candidate: {fmtCoords(ev.candidateCanonicalCoordinates)}
        </div>
        <div className="mt-0.5">
          {ev.sharedWikidataGenres.length > 0 ? (
            <>Shared Wikidata subgenres: {ev.sharedWikidataGenres.map(w => w.label).join(", ")}</>
          ) : (
            <>No shared Wikidata subgenre — seed: {ev.seedWikidataGenres.map(w => w.label).join(", ") || "none"}; candidate: {ev.candidateWikidataGenres.map(w => w.label).join(", ") || "none"}</>
          )}
        </div>
        {(ev.seedWikidataLabelText || ev.candidateWikidataLabelText) && (
          <div className="mt-0.5 italic">
            Wikidata genre-label text input (TF-IDF layer, inputs shown — not reconstructed per-term contribution): seed "{ev.seedWikidataLabelText || "—"}", candidate "{ev.candidateWikidataLabelText || "—"}"
          </div>
        )}
      </div>
    );
  }
  if (entry.name === "keyword" && ev) {
    return (
      <div className="text-fc-text-sec/70 mt-0.5">
        {!ev.hasEvidence ? (
          "No shared keyword evidence in this representation (no TMDB keyword data for one or both titles)"
        ) : ev.sharedKeywords.length > 0 ? (
          <>Shared: {ev.sharedKeywords.join(", ")}</>
        ) : (
          <>No shared keyword evidence — candidate keywords: {ev.candidateKeywords.slice(0, 8).join(", ") || "none"}</>
        )}
      </div>
    );
  }
  if (entry.name === "metadata" && ev) {
    const fmt = f => `${f.country?.join("/") || "?"} · ${f.language || "?"} · ${f.year || "?"}${f.runtimeMinutes ? ` · ${f.runtimeMinutes}min` : ""}`;
    return (
      <div className="text-fc-text-sec/70 mt-0.5">
        Seed: {fmt(ev.seed)} — Candidate: {fmt(ev.candidate)}
      </div>
    );
  }
  if (entry.name === "quality" && ev) {
    // R4-2C.2B.2C.2B: the 18d quality_vector's exact coordinates are
    // IMDb rating/votes, composite, RT, Metacritic, log(TMDB VOTE
    // COUNT) — not TMDB's average rating — 5 named-ceremony win/nom
    // flags, has_awards, and critical_consensus (RT-or-MC presence,
    // not a real score). TMDB average rating and total award-row
    // counts beyond the 5 named ceremonies are useful but were never
    // encoded — shown separately so neither implies causality it
    // doesn't have. `null`/`n/a` means the source has no data (never
    // a fabricated 0).
    const fmtEncoded = f => {
      const flags = f.encoded.ceremonyFlags;
      const flagText = flags
        ? Object.entries(flags).map(([name, flag]) => `${name}: ${flag.win ? "win" : flag.nomination ? "nom" : "—"}`).join(", ")
        : "n/a";
      return (
        `IMDb ${f.encoded.imdbRating ?? "n/a"}${f.encoded.imdbVotes != null ? ` (${f.encoded.imdbVotes} votes)` : ""}` +
        ` · Composite ${f.encoded.compositeRating ?? "n/a"}` +
        ` · RT ${f.encoded.rottenTomatoes != null ? `${f.encoded.rottenTomatoes}%` : "n/a"}` +
        ` · Metacritic ${f.encoded.metacritic ?? "n/a"}` +
        ` · TMDB vote volume ${f.encoded.tmdbVoteCount ?? "n/a"}` +
        ` · Award flags [${flagText}]` +
        ` · RT/Metacritic evidence present: ${f.encoded.criticalConsensus ? "yes" : "no"}`
      );
    };
    const fmtContext = f => (
      `TMDB average ${f.context.tmdbRating ?? "n/a"}` +
      ` · total award rows ${f.context.totalAwardWinRows ?? "n/a"} win / ${f.context.totalAwardNominationRows ?? "n/a"} nomination`
    );
    return (
      <div className="text-fc-text-sec/70 mt-0.5">
        <div className="font-medium">Encoded quality evidence</div>
        <div>Seed: {fmtEncoded(ev.seed)}</div>
        <div>Candidate: {fmtEncoded(ev.candidate)}</div>
        <div className="font-medium mt-1">Additional context — not directly encoded in this quality vector</div>
        <div>Seed: {fmtContext(ev.seed)}</div>
        <div>Candidate: {fmtContext(ev.candidate)}</div>
      </div>
    );
  }
  if (entry.name === "person" && ev) {
    return (
      <div className="text-fc-text-sec/70 mt-0.5">
        {ev.sharedPeople.length > 0
          ? <>Shared: {ev.sharedPeople.map(p => `${p.name} (${p.category})`).join(", ")}</>
          : "No shared people evidence."}
      </div>
    );
  }
  if (entry.name === "text" && textEvidence) {
    return (
      <div className="text-fc-text-sec/70 mt-0.5">
        {textEvidence.hasSourceText ? (
          <>embedding similarity over: title + "{textEvidence.tagline || textEvidence.overview?.slice(0, 140)}" + genres</>
        ) : (
          "embedding similarity — no tagline/overview source text for this title; input was title + genres only"
        )}
      </div>
    );
  }
  if (entry.evidenceNote) {
    return <div className="text-fc-text-sec/50 italic mt-0.5">{entry.evidenceNote}</div>;
  }
  return null;
}

function RankingRow({
  keyPrefix, result, delta, hasShadow, expandedKeys, setExpandedKeys,
  expandedBreakdowns, setExpandedBreakdowns,
}) {
  const key = `${keyPrefix}:${result.tconst}`;
  const expanded = expandedKeys.has(key);
  const breakdownExpanded = expandedBreakdowns.has(key);
  function toggle() {
    setExpandedKeys(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }
  function handleBreakdownToggle(e) {
    const isOpen = e.target.open;
    setExpandedBreakdowns(prev => {
      const next = new Set(prev);
      if (isOpen) next.add(key);
      else next.delete(key);
      return next;
    });
  }
  const title = result.title || {};
  const identityBits = [title.startYear, title.titleType].filter(Boolean).join(" · ");
  const countryBits = (title.originCountry || []).join(", ");
  return (
    <li className="border border-fc-border/40 rounded-lg overflow-hidden">
      <button
        onClick={toggle}
        className="w-full text-left px-3 py-2 hover:bg-fc-card-hover transition-colors"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="flex items-center gap-2 min-w-0">
            <span className="text-fc-text-sec/50 text-xs w-5 flex-shrink-0">#{result.rank}</span>
            {/* R4-2C.2B.2C.2: title links to the existing /title/:tconst
                route (opens in a new tab so the Lab comparison state is
                never lost) — a user must be able to inspect an unfamiliar
                recommendation, not guess which same-named film it is. */}
            <a
              href={`/title/${result.tconst}`}
              target="_blank"
              rel="noopener noreferrer"
              onClick={e => e.stopPropagation()}
              className="text-fc-text text-sm truncate hover:text-fc-gold hover:underline"
            >
              {title.primaryTitle || result.tconst}
            </a>
          </span>
          <span className="flex items-center gap-2 flex-shrink-0">
            {delta?.status === "new_in_shadow_top_n" && keyPrefix === "shadow" && (
              <span className="text-fc-green text-xs">new</span>
            )}
            {delta?.status === "dropped_from_shadow_top_n" && keyPrefix === "current" && hasShadow && (
              <span className="text-fc-text-sec/60 text-xs">dropped</span>
            )}
            {delta?.status === "moved" && delta.delta != null && (
              <span className={`text-xs ${delta.delta > 0 ? "text-fc-green" : "text-fc-red"}`}>
                {delta.delta > 0 ? "↑" : "↓"}
                {Math.abs(delta.delta)}
              </span>
            )}
            <span className="text-fc-text-sec/60 text-xs">{expanded ? "▲" : "▼"}</span>
          </span>
        </div>
        <div className="pl-7 text-[11px] text-fc-text-sec/70 truncate">
          {identityBits}
          {countryBits ? ` · ${countryBits}` : ""}
          {title.genres?.length ? ` · ${title.genres.join(", ")}` : ""}
        </div>
      </button>
      {expanded && (
        <div className="px-3 py-2 bg-fc-bg-sec border-t border-fc-border/40 text-xs space-y-2">
          <div className="text-fc-text-sec">
            ranking score: <span className="text-fc-text">{result.score}</span>{" "}
            <span className="text-fc-text-sec/50">
              (scores from different feature generations are not calibrated and should not be
              compared as percentages)
            </span>
          </div>
          {result.topReasons?.length > 0 && (
            <div>
              <div className="text-fc-text-sec/70 uppercase tracking-wide mb-1">Top reasons</div>
              <ul className="list-disc list-inside text-fc-text">
                {result.topReasons.map(r => (
                  <li key={r}>{r}</li>
                ))}
              </ul>
            </div>
          )}
          <details open={breakdownExpanded} onToggle={handleBreakdownToggle}>
            <summary className="cursor-pointer text-fc-text-sec/70 hover:text-fc-text-sec">
              Full component breakdown
            </summary>
            <ul className="mt-1 space-y-1.5">
              {result.breakdown.map(e => (
                <li key={e.name} className="border-t border-fc-border/20 pt-1 first:border-t-0 first:pt-0">
                  <div className="flex justify-between">
                    <span className="text-fc-text-sec">{COMPONENT_LABELS[e.name] || e.name}</span>
                    <span className="text-fc-text-sec/80">
                      {e.available === false
                        ? "excluded from build"
                        : `sim ${e.similarity} · contributed ${e.contribution}`}
                    </span>
                  </div>
                  <ComponentEvidence entry={e} textEvidence={result.textEvidence} />
                </li>
              ))}
            </ul>
          </details>
        </div>
      )}
    </li>
  );
}

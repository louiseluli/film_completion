/**
 * API client for Film Completion backend.
 *
 * All functions return parsed JSON.  Network / server errors are caught
 * and re-thrown with a human-readable message so the UI can display them.
 */

const BASE = process.env.REACT_APP_API_URL || "http://localhost:8000/api";

async function request(url, options = {}) {
  const res = await fetch(url, options);
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(body?.detail || `Request failed (${res.status})`);
  }
  return res.json();
}

// ─── Shared filter → URLSearchParams builder ───

function buildFilterParams(filters) {
  const params = new URLSearchParams();
  if (filters.genres) params.set("genres", filters.genres);
  if (filters.yearFrom) params.set("yearFrom", filters.yearFrom);
  if (filters.yearTo) params.set("yearTo", filters.yearTo);
  if (filters.titleType) params.set("titleType", filters.titleType);
  if (filters.excludeTypes) params.set("excludeTypes", filters.excludeTypes);
  else if (filters.excludeTypes === null) params.set("excludeTypes", "");
  if (filters.excludeGenres) params.set("excludeGenres", filters.excludeGenres);
  else if (filters.excludeGenres === null) params.set("excludeGenres", "");
  if (filters.watchedOnly !== undefined && filters.watchedOnly !== null)
    params.set("watchedOnly", filters.watchedOnly);
  if (filters.sortBy) params.set("sortBy", filters.sortBy);
  if (filters.sortOrder) params.set("sortOrder", filters.sortOrder);
  return params;
}

// ─── Person Search ───

export function searchPerson(query, signal) {
  return request(`${BASE}/search/person?q=${encodeURIComponent(query)}`, {
    signal,
  });
}

export function getPerson(nconst) {
  return request(`${BASE}/person/${nconst}`);
}

export function getFilmography(nconst, filters = {}) {
  const params = buildFilterParams(filters);
  return request(`${BASE}/person/${nconst}/filmography?${params}`);
}

export function getIntersection(nconsts, filters = {}) {
  const params = buildFilterParams(filters);
  params.set("nconsts", nconsts.join(","));
  return request(`${BASE}/intersection?${params}`);
}

export function getTitleDetail(tconst) {
  return request(`${BASE}/title/${tconst}`);
}

export function getGenres() {
  return request(`${BASE}/genres`);
}

export function getStats() {
  return request(`${BASE}/stats`);
}

// ─── Title Search ───

export function searchTitle(query, signal) {
  return request(`${BASE}/search/title?q=${encodeURIComponent(query)}`, {
    signal,
  });
}

// ─── Semantic Search (natural language) ───

export function searchSemantic(query, { n = 20, watchedOnly = null, signal } = {}) {
  const params = new URLSearchParams({ q: query, n });
  if (watchedOnly !== null && watchedOnly !== undefined)
    params.set("watchedOnly", watchedOnly);
  return request(`${BASE}/search/semantic?${params}`, { signal });
}

export function buildSearchIndex() {
  return request(`${BASE}/search/build-index`, { method: "POST" });
}

// ─── Watched Toggle ───

export function markWatched(tconst) {
  return request(`${BASE}/title/${tconst}/watched`, { method: "PUT" });
}

export function markUnwatched(tconst) {
  return request(`${BASE}/title/${tconst}/watched`, { method: "DELETE" });
}

export function batchToggleWatched(tconsts, watched) {
  return request(`${BASE}/watched/batch`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tconsts, watched }),
  });
}

// ─── Enrichment ───

export function enrichTitle(tconst) {
  return request(`${BASE}/enrich/title/${tconst}`, { method: "POST" });
}

export function enrichPerson(nconst) {
  return request(`${BASE}/enrich/person/${nconst}`, { method: "POST" });
}

export function enrichCinemorgueTitle(tconst, force = false) {
  return request(`${BASE}/enrich/cinemorgue/title/${tconst}?force=${force}`, { method: "POST" });
}

export function enrichCinemorguePerson(nconst, force = false) {
  return request(`${BASE}/enrich/cinemorgue/person/${nconst}?force=${force}`, { method: "POST" });
}

// ─── Browse by Keyword / Trigger ───

export function browseKeyword(keywordId) {
  return request(`${BASE}/browse/keyword/${keywordId}`);
}

export function browseTrigger(slug) {
  return request(`${BASE}/browse/trigger/${encodeURIComponent(slug)}`);
}

// ─── Recommendations ───

export function getSimilarTitles(tconst, n = 12, preset = 'default', customWeights = null) {
  let url = `${BASE}/title/${tconst}/similar?n=${n}&preset=${encodeURIComponent(preset)}`;
  if (customWeights) {
    Object.entries(customWeights).forEach(([k, v]) => {
      url += `&w_${k}=${v}`;
    });
  }
  return request(url);
}

export function getRecommendations(n = 30, preset = 'default') {
  return request(`${BASE}/recommendations?n=${n}&preset=${encodeURIComponent(preset)}`);
}

export function getPresets() {
  return request(`${BASE}/presets`);
}

// ─── Tags & Notes ───

export function getTitleTags(tconst) {
  return request(`${BASE}/title/${tconst}/tags`);
}

export function addTitleTag(tconst, tag) {
  return request(`${BASE}/title/${tconst}/tags`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tag }),
  });
}

export function removeTitleTag(tconst, tag) {
  return request(`${BASE}/title/${tconst}/tags/${encodeURIComponent(tag)}`, {
    method: 'DELETE',
  });
}

export function getTitleNote(tconst) {
  return request(`${BASE}/title/${tconst}/note`);
}

export function saveTitleNote(tconst, note) {
  return request(`${BASE}/title/${tconst}/note`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ note }),
  });
}

// ─── Discover / Search Engine ───

export function discover(filters = {}) {
  const params = new URLSearchParams();
  if (filters.genres) params.set("genres", filters.genres);
  if (filters.keywords) params.set("keywords", filters.keywords);
  if (filters.persons) params.set("persons", filters.persons);
  if (filters.yearFrom) params.set("yearFrom", filters.yearFrom);
  if (filters.yearTo) params.set("yearTo", filters.yearTo);
  if (filters.ratingMin) params.set("ratingMin", filters.ratingMin);
  if (filters.votesMin) params.set("votesMin", filters.votesMin);
  if (filters.titleType) params.set("titleType", filters.titleType);
  if (filters.watchedOnly !== undefined && filters.watchedOnly !== null)
    params.set("watchedOnly", filters.watchedOnly);
  if (filters.excludeGenres) params.set("excludeGenres", filters.excludeGenres);
  else if (filters.excludeGenres === null) params.set("excludeGenres", "");
  if (filters.sortBy) params.set("sortBy", filters.sortBy);
  if (filters.sortOrder) params.set("sortOrder", filters.sortOrder);
  if (filters.limit) params.set("limit", filters.limit);
  if (filters.language) params.set("language", filters.language);
  if (filters.hasAwards) params.set("hasAwards", filters.hasAwards);
  if (filters.qualityMin) params.set("qualityMin", filters.qualityMin);
  if (filters.mood) params.set("mood", filters.mood);
  return request(`${BASE}/discover?${params}`);
}

export function searchKeywords(q, signal) {
  return request(`${BASE}/keywords/search?q=${encodeURIComponent(q)}`, { signal });
}

// ─── Lab / Feature Preview (read-only, R4-2C.2A) ───

export function getLabFeaturePreviewStatus() {
  return request(`${BASE}/lab/feature-preview/status`);
}

export function getLabTitleInspector(tconst, buildId = null) {
  const params = buildId ? `?build_id=${encodeURIComponent(buildId)}` : "";
  return request(`${BASE}/lab/feature-preview/title/${tconst}${params}`);
}

export function getLabRankingPreview(tconst, { buildId = null, n = 10, preset = "default" } = {}) {
  const params = new URLSearchParams({ tconst, n, preset });
  if (buildId) params.set("build_id", buildId);
  return request(`${BASE}/lab/feature-preview/ranking?${params}`);
}

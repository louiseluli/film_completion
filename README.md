# Film Completion

A personal film recommendation engine and filmography completion tracker.
Import your IMDb watchlist, enrich it with TMDB / Wikidata / DoesTheDogDie data,
build ML-powered feature vectors, and explore recommendations through a React frontend.

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│                     DATA PIPELINE (Python)                   │
│                                                              │
│  IMDb TSV datasets ─┐                                        │
│  User CSV export ───┤ (first-time seed only, see below) ──┐  │
│  TMDB / Wikidata ───┤                                     ▼  │
│  DoesTheDogDie ─────┘   SQLite DB (WAL mode) ─▶ FastAPI :8000│
│                          = authoritative watched state       │
│                          ──▶ mirrors back to user_ratings.csv│
│                                                              │
│  Feature builders ──▶ 9 feature vectors per title            │
│  Scorer registry  ──▶ 9 scorers × 6 presets                  │
│  Taste clusters   ──▶ K-Means user profile                   │
│                                                              │
└──────────────────────────────────────────────────────────────┘
                          │
                          ▼
┌──────────────────────────────────────────────────────────────┐
│               FRONTEND  (React 18 + Tailwind CSS)            │
│                                                              │
│  • Person search & filmography grid (watched / unwatched)    │
│  • Multi-person intersection view                            │
│  • Discover page with genre, year, keyword, mood filters     │
│  • Title detail with similar films, tags, notes              │
│  • Preset selector & advanced weight sliders                 │
│  • Completion ring per person                                │
│                                                              │
└──────────────────────────────────────────────────────────────┘
```

## Quick Start

```bash
# 1. Clone & install
git clone <repo-url> && cd film_completion
pip install -r requirements.txt          # or: pip install -e ".[dev,ml]"

# 2. Copy .env and add your API keys
cp .env.example .env                     # TMDB_API_KEY, DDD_API_KEY

# 3. Import your IMDb CSV export
cp ~/Downloads/ratings.csv data/user_ratings.csv

# 4. Download IMDb datasets (~1.5 GB compressed)
python pipeline/download_datasets.py

# 5. Parse your CSV
python parse_user_csv.py

# 6. Build the database (10-30 min)
python pipeline/build_database.py

# 7. Enrich titles (TMDB, Wikidata, DoesTheDogDie)
python pipeline/enrich.py

# 8. Build feature vectors
python pipeline/build_features.py        # taste clusters build automatically; add --skip-clusters to opt out

# 9. Start the server
uvicorn server:app --reload --port 8000

# 10. Start the frontend (separate terminal)
cd frontend && npm install && npm start
```

Or use the Makefile:

```bash
make install        # pip install + frontend npm install
make run            # uvicorn server:app
make test           # pytest tests/ -v
make lint           # ruff check + ruff format --check
make build-features # python pipeline/build_features.py --force
```

## Data Pipeline

All pipeline scripts live under `pipeline/` and run in this order:

| Step | Script | Description |
|------|--------|-------------|
| 1 | `pipeline/download_datasets.py` | Downloads 6 IMDb TSV files to `data/raw/` |
| 2 | `parse_user_csv.py` | Parses IMDb CSV export into `data/user_ratings.csv` |
| 3 | `pipeline/build_database.py` | Builds SQLite DB: titles, persons, principals, crew, ratings, akas |
| 4 | `pipeline/verify_db.py` | Verifies row counts and schema integrity |
| 5 | `pipeline/enrich.py` | Enriches titles via TMDB, Wikidata, DoesTheDogDie APIs |
| 6 | `pipeline/build_features.py` | Builds 8 feature vectors + optional autoencoder + taste clusters |
| 7 | `pipeline/cinemorgue.py` | Imports character death data from Cinemorgue |

## Feature Vectors

Nine feature vectors are computed per title and stored as BLOBs in `title_features`:

| Vector | Dimensions | Builder | Description |
|--------|-----------|---------|-------------|
| `genre_vector` | ~28 | TF-IDF | IMDb genre distribution |
| `keyword_vector` | 500 | TF-IDF | TMDB keyword space (top 500 terms) |
| `text_vector` | 384 | Sentence-BERT | `all-MiniLM-L6-v2` encoding of overview + tagline |
| `metadata_vector` | 5 | Manual | Year, runtime, rating, votes, popularity (normalised) |
| `person_set` | — | JSON set | Cast & crew nconst IDs (Jaccard similarity) |
| `mood_vector` | ~204 | TF-IDF | 7 mood keyword groups × keyword co-occurrence |
| `quality_vector` | 18 | Manual | Award counts, review scores, vote stats |
| `nn_embedding` | 128 | Autoencoder | PyTorch autoencoder (765→256→128→256→765) |
| `watch2vec` | 64 | TruncatedSVD | User-item co-watch matrix factorisation |

## Recommendation System

### 9 Scorers

Each scorer computes a 0–1 similarity between two titles:

| Scorer | Method | Weight (default) |
|--------|--------|-------------------|
| `genre` | Cosine on genre vectors | 0.20 |
| `keyword` | Cosine on keyword vectors | 0.15 |
| `text` | Cosine on text vectors | 0.15 |
| `metadata` | Cosine on metadata vectors | 0.10 |
| `person` | Jaccard on cast/crew sets | 0.10 |
| `mood` | Cosine on mood vectors | 0.10 |
| `quality` | Cosine on quality vectors | 0.05 |
| `nn` | Cosine on autoencoder embeddings | 0.05 |
| `watch2vec` | Cosine on user-item factors | 0.10 |

### 6 Presets

Presets redistribute scorer weights for different use cases:

| Preset | Emphasis |
|--------|----------|
| `default` | Balanced across all scorers |
| `vibe_match` | High mood + text + nn |
| `hidden_gem` | Low popularity bias, high quality + keyword |
| `award_circuit` | Heavy quality + metadata |
| `same_director` | Person scorer dominant |
| `genre_deep_dive` | Genre + keyword heavy |

### 6 Recommendation Sections

The home page generates six sections for each user:

| Section | Strategy |
|---------|----------|
| `becauseYouWatched` | Top-N similar to a random highly-rated watched film |
| `directorsYouMightLike` | Unwatched films by directors of watched favourites |
| `hiddenGems` | High similarity, low vote count |
| `expandYourHorizons` | High similarity to watched films in unseen genres |
| `sameVibe` | Mood-vector nearest neighbours |
| `awardWinners` | Award-circuit preset on award-winning pool |

## API Reference

All endpoints are prefixed with `/api`.

### Search
- `GET /api/search/title?q=...` — full-text title search
- `GET /api/search/person?q=...` — person name search
- `GET /api/search/semantic?q=...&n=20&watchedOnly=false` — natural language movie search (uses text embeddings)

### Titles
- `GET /api/title/{tconst}` — full title detail (cast, enrichment, keywords, awards, triggers, images)
- `GET /api/title/{tconst}/similar?n=10&preset=default` — similar titles (supports `w_genre=80` etc. for custom weights)

### People
- `GET /api/person/{nconst}` — person detail
- `GET /api/person/{nconst}/filmography` — filmography with watched status

### Discovery
- `GET /api/discover?genre=Drama&yearFrom=2000&yearTo=2024&mood=tense&keyword=space&sort=rating` — filtered browse

### Tags & Notes
- `POST /api/title/{tconst}/tags` — add a tag (body: `{"tag": "..."}`)
- `GET /api/title/{tconst}/tags` — list tags
- `DELETE /api/title/{tconst}/tags/{tag}` — remove a tag
- `GET /api/title/{tconst}/note` — get note
- `PUT /api/title/{tconst}/note` — save note (body: `{"note": "..."}`)

### Metadata
- `GET /api/genres` — list all genres (no commas)
- `GET /api/presets` — list all recommendation presets with weights
- `GET /api/recommendations` — home page recommendation sections
- `GET /api/intersection?persons=nm1,nm2` — filmography intersection

## Testing

```bash
# Run all tests
python -m pytest tests/ -v

# Unit tests only
python -m pytest tests/test_scorers.py tests/test_recommender.py tests/test_features.py -v

# Integration tests only
python -m pytest tests/test_api.py -v
```

**Test coverage:**

| File | Tests | Covers |
|------|-------|--------|
| `test_scorers.py` | 24 | Cosine/Jaccard primitives, all 9 scorers, registry, 6 presets |
| `test_recommender.py` | 13 | Feature loading, similarity, match reasons, presets, custom weights |
| `test_features.py` | 3 | Taste cluster builder |
| `test_api.py` | 8 | Search, genres, presets, tags CRUD, discover, title detail |

## Tech Stack

- **Python 3.11+** — data pipeline, API server
- **FastAPI + Uvicorn** — async JSON API
- **SQLite (WAL mode)** — single-file portable database
- **React 18 + Tailwind CSS** — frontend SPA
- **scikit-learn** — TF-IDF, TruncatedSVD, K-Means
- **sentence-transformers** — `all-MiniLM-L6-v2` text embeddings
- **PyTorch** (optional) — autoencoder for `nn_embedding`
- **ruff** — linting & formatting
- **pytest** — unit & integration testing

## Watched-State Authority & Updating Data

**SQLite is the authoritative source of watched state at runtime.** Marking a
title watched/unwatched through the API (and the frontend, which uses that
API) updates the database directly; `data/user_ratings.csv` is then
best-effort synchronized *from* the database as an interoperability/backup
mirror, not the other way around.

**Initial setup only:** if no database exists yet, `pipeline/build_database.py`
seeds the very first watched set from `data/user_ratings.csv` (see Quick
Start above). Once a database exists, rebuilding it (including
`--force`) reads watched state from the existing database, not the CSV —
replacing the CSV file has no effect on watched state for an existing
installation.

**Restoring/importing watched state from a CSV** (e.g. to recover from an
edited or externally-modified file) is an explicit, confirmed operation,
not an implicit side effect of any other command:

```bash
curl -X POST localhost:8000/api/watched/import/preview
# review wouldAddCount / wouldRemoveCount / unknownTconstCount, then:
curl -X POST localhost:8000/api/watched/import/apply \
  -H 'Content-Type: application/json' \
  -d '{"confirm": true, "csvFingerprint": "...", "dbWatchedFingerprint": "..."}'
```

`POST /api/watched/csv-sync` re-synchronizes the mirror from the current
database on demand (this is what normal watched-toggle operations already
do automatically after every change).

**Refreshing canonical IMDb/enrichment data** (new titles, updated
ratings, etc. — independent of watched state) still uses the pipeline
scripts:

1. Download fresh IMDb datasets: `python pipeline/download_datasets.py`
2. Run `python pipeline/build_database.py` (add `--force` to reload
   canonical tables from the new datasets; existing watched state, tags,
   and notes are preserved automatically)
3. Run `python pipeline/enrich.py` (incremental — skips already-enriched titles)
4. Run `python pipeline/build_features.py`
5. The API serves the new data immediately

## License

MIT

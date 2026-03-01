# Film Completion — Filmography Completion Tracker

A personal filmography completion website that cross-references your IMDb watchlist (exported CSV) against the full IMDb non-commercial datasets to show which films by a given actor/director you've seen, which are missing, and intersection views across multiple people.

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    DATA PIPELINE (Python)                │
│                                                         │
│  IMDb TSV Datasets ──┐                                  │
│                      ├──▶ SQLite Database ──▶ JSON API  │
│  User IMDb CSV ──────┘        (film_completion.db)      │
│                                                         │
└─────────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────┐
│               FRONTEND (React Single Page App)          │
│                                                         │
│  • Person Search (actors, directors)                    │
│  • Filmography Grid with watched/unwatched status       │
│  • Multi-person intersection view                       │
│  • Genre, year, title language filters                  │
│  • Original title + English title display               │
│                                                         │
└─────────────────────────────────────────────────────────┘
```

## Quick Start

```bash
# 1. Install Python dependencies
pip install -r requirements.txt

# 2. Copy your IMDb CSV export to data/user_ratings.csv
cp your-imdb-export.csv data/user_ratings.csv

# 3. Download IMDb datasets (~1.5 GB compressed)
python 01_download_datasets.py

# 4. Build the database (10-30 minutes)
python 03_build_database.py

# 5. Verify data
python 04_verify_db.py

# 6. Start the API server
uvicorn server:app --reload --port 8000

# 7. In another terminal, start the React frontend
cd frontend
npm install
npm start
```

## Updating Data

1. Export a new CSV from IMDb
2. Replace `data/user_ratings.csv`
3. Run `python 03_build_database.py`
4. The API serves the new data immediately

## Tech Stack

- **Data Pipeline:** Python 3.11+ (csv, gzip, sqlite3)
- **Database:** SQLite (single-file, portable)
- **Backend API:** FastAPI
- **Frontend:** React + Tailwind CSS

"""
Centralized configuration for the film_completion project.

All file paths and shared constants live here so every script
and the server import from a single source of truth.
"""
import os

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

# ── Base directory is the project root (where this file lives) ──
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Data paths ──
DATA_DIR = os.path.join(BASE_DIR, "data")
RAW_DIR = os.path.join(DATA_DIR, "raw")
DB_PATH = os.path.join(DATA_DIR, "film_completion.db")
USER_CSV_PATH = os.path.join(DATA_DIR, "user_ratings.csv")

# ── IMDb dataset URLs ──
IMDB_BASE_URL = "https://datasets.imdbws.com/"
IMDB_DATASETS = [
    "title.basics.tsv.gz",
    "title.akas.tsv.gz",
    "title.ratings.tsv.gz",
    "title.principals.tsv.gz",
    "title.crew.tsv.gz",
    "name.basics.tsv.gz",
]

# ── Database table list (used by verification) ──
DB_TABLES = ["titles", "persons", "principals", "crew", "ratings", "title_akas"]
DB_SCHEMA_VERSION = 2

# ── Batch size for DB inserts ──
INSERT_BATCH_SIZE = 50_000

# ── Enrichment staleness: re-fetch TMDB data older than this on a normal
#    (non --force) run, so ratings/popularity/collection data doesn't stay
#    frozen at whatever it was the first time a title was enriched. ──
ENRICHMENT_STALE_DAYS = 30

# ── External API keys (loaded from .env) ──
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")
TMDB_READ_TOKEN = os.getenv("TMDB_READ_TOKEN", "")
DDD_API_KEY = os.getenv("DDD_API_KEY", "")
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/"

# ── Genre mapping: source label → canonical name ──
# Normalises IMDb, TMDB and Wikidata labels to a single canonical form.
GENRE_ALIAS = {
    # IMDb → canonical
    "Sci-Fi": "Science Fiction",
    "Film-Noir": "Film Noir",
    "Game-Show": "Game Show",
    "Talk-Show": "Talk Show",
    "Reality-TV": "Reality TV",
    "Sport": "Sports",
    # TMDB TV combined genres → canonical
    "Action & Adventure": "Action Adventure",
    "Sci-Fi & Fantasy": "Science Fiction & Fantasy",
    "War & Politics": "War & Politics",
}

# ── Complete IMDb genre list (from title.basics.tsv) ──
IMDB_GENRES = [
    "Action", "Adult", "Adventure", "Animation", "Biography", "Comedy",
    "Crime", "Documentary", "Drama", "Family", "Fantasy", "Film-Noir",
    "Game-Show", "History", "Horror", "Musical", "Music", "Mystery",
    "News", "Reality-TV", "Romance", "Sci-Fi", "Short", "Sport",
    "Talk-Show", "Thriller", "War", "Western",
]

# ── Recommender configuration ──
RECOMMENDER_WEIGHTS = {
    "genre": 0.35,
    "keyword": 0.20,
    "text": 0.25,
    "metadata": 0.10,
    "person": 0.10,
}
RECOMMENDER_MMR_LAMBDA = 0.7       # diversity vs relevance trade-off
RECOMMENDER_POPULARITY_ALPHA = 0.1 # popularity de-bias exponent
RECOMMENDER_MMR_GENRE_BONUS = 0.05 # MMR bonus for unseen genre
RECOMMENDER_MMR_LANGUAGE_BONUS = 0.03  # MMR bonus for unseen language
SENTENCE_MODEL_NAME = "all-MiniLM-L6-v2"
# R4-2B.2: SentenceTransformer(SENTENCE_MODEL_NAME) alone is not a complete
# model identity — confirmed live, the local HuggingFace cache holds two
# distinct snapshot hashes for this exact model name. Pinned per controller
# authorization to the current local refs/main snapshot for the NEW (v1)
# feature-generation contract only — this does NOT claim the legacy
# title_features store (built 2026-08-09) used this exact revision.
SENTENCE_MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
# Identifies pipeline.build_features._build_text_embeddings's exact input
# construction (primaryTitle + tagline + overview + "Genres: ..." joined
# with ". ", trailing-period stripping) — bump whenever that construction
# changes in a way that would change the embedded text for the same row.
TEXT_INPUT_RECIPE_VERSION = "title+tagline+overview+genres@1"
# Whether pipeline.build_features._build_text_embeddings() L2-normalizes
# its SentenceTransformer output. This changes embedding geometry (cosine
# vs. dot-product similarity behave identically only when normalized), so
# a shadow build reconstructing from a frozen manifest must verify this
# still matches the live encoder, not just model name/revision/recipe.
TEXT_NORMALIZE_EMBEDDINGS = True
KEYWORD_TF_IDF_MAX_FEATURES = 500  # top-N keyword terms for TF-IDF

# ── Metadata vector fixed-coordinate bin definitions ──
# Hoisted here (R4-2B.2) so pipeline/build_features.py's encoder and
# pipeline/feature_contract.py's read-only contract description share
# the byte-identical bin boundaries instead of each carrying its own
# copy that could silently drift apart.
METADATA_DECADE_BINS = list(range(1900, 2030, 10))  # 13 bins
METADATA_RUNTIME_BINS = [0, 60, 90, 120, 150, 180, 999]  # 6 bins (5 buckets)
METADATA_RATING_BINS = [0, 2, 4, 6, 8, 10]  # 5 bins (5 buckets)

# ── Composite rating weights (for multi-source fusion) ──
COMPOSITE_RATING_WEIGHTS = {
    "imdb": 0.40,
    "tmdb": 0.20,
    "rt": 0.20,
    "metacritic": 0.20,
}

# ── Mood keyword groups (for mood vector builder) ──
MOOD_KEYWORD_GROUPS = {
    "dark": ["death", "murder", "violence", "torture", "serial killer", "gore",
             "dark", "disturbing", "brutal", "grim", "sinister", "nightmare"],
    "uplifting": ["hope", "inspiration", "triumph", "feel-good", "heartwarming",
                  "redemption", "uplifting", "joyful", "happiness", "optimism"],
    "tense": ["suspense", "thriller", "tension", "chase", "hostage", "escape",
              "conspiracy", "paranoia", "kidnapping", "surveillance", "stalker"],
    "funny": ["comedy", "humor", "satire", "parody", "slapstick", "farce",
              "absurd", "witty", "gag", "prank", "hilarious", "funny"],
    "romantic": ["romance", "love", "relationship", "passion", "wedding",
                 "heartbreak", "kiss", "soulmate", "affair", "courtship"],
    "scary": ["horror", "ghost", "zombie", "supernatural", "demon", "haunted",
              "creature", "monster", "vampire", "werewolf", "possession", "fear"],
    "thoughtful": ["philosophical", "existential", "identity", "memory", "dream",
                   "consciousness", "moral", "ethics", "perception", "reality"],
}

# ── Award ceremony names (for quality vector) ──
AWARD_CEREMONY_NAMES = [
    "Academy Awards",
    "Golden Globe",
    "BAFTA",
    "Cannes",
    "Venice Film Festival",
]

# ── Watch2Vec ──
WATCH2VEC_DIM = 64
GENRE_TFIDF_MIN_DF = 3

# ── Autoencoder ──
AUTOENCODER_DIM = 128
AUTOENCODER_EPOCHS = 50
AUTOENCODER_BATCH_SIZE = 256

# ── Scorer & Preset system ──
SCORER_NAMES = [
    "genre", "keyword", "text", "metadata", "person",
    "mood", "quality", "nn", "watch2vec",
]
SCORER_DEFAULT_WEIGHTS = {
    "genre": 0.20, "keyword": 0.15, "text": 0.15, "metadata": 0.10,
    "person": 0.10, "mood": 0.10, "quality": 0.05, "nn": 0.05, "watch2vec": 0.10,
}
PRESET_NAMES = ["default", "vibe_match", "hidden_gem", "award_circuit", "same_director", "genre_deep_dive"]

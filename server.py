"""
FastAPI backend for Film Completion.

Run with:  uvicorn server:app --reload --port 8000

Endpoints:
    GET  /api/search/person?q=…       — autocomplete person search
    GET  /api/search/title?q=…        — autocomplete title search
    GET  /api/person/{nconst}         — person details
    GET  /api/person/{nconst}/filmography — filmography + filters
    GET  /api/intersection?nconsts=…  — multi-person shared films
    GET  /api/title/{tconst}          — title details + alt. names
    GET  /api/stats                   — global watched statistics
    GET  /api/genres                  — all distinct genre values
    POST /api/reload                  — re-parse CSV, update watched flags
    PUT  /api/title/{tconst}/watched  — mark a title as watched
    DELETE /api/title/{tconst}/watched — mark a title as unwatched
    PUT  /api/watched/batch           — batch toggle watched status
"""
import json
import logging
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from config import DB_PATH, MOOD_KEYWORD_GROUPS, TMDB_IMAGE_BASE, USER_CSV_PATH
from db_lifecycle import shared_database_access
from db_migrations import apply_migrations
from pipeline.feature_lab import (
    LabBuildNotAvailableError,
    compare_rankings,
    compute_paired_candidates,
    describe_title_components,
    find_deterministic_candidates,
    get_legacy_store_summary,
    get_shadow_store_summary,
    list_shadow_builds,
    rank_title_similarity,
    resolve_legacy_target,
    resolve_shadow_target,
)
from presets import list_presets
from recommender import _load_title_info, get_personalised_recommendations, get_similar
from watched_csv import (
    ImportConflictError,
    MalformedCsvError,
    MissingCsvError,
    UnknownTconstsError,
    apply_import,
    get_csv_status,
    preview_import,
    sync_watched_csv_from_db,
)

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────
# App Setup
# ─────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Hold the DB lifecycle shared lock for the server's entire process
    lifetime.

    This is what makes a canonical rebuild (pipeline/build_database.py,
    which needs the exclusive lock) structurally unable to start while
    this server is running, and therefore unable to race one of its
    writes — see db_lifecycle.py. If a rebuild is already in progress when
    the server starts, acquisition raises DatabaseBusyError, which aborts
    startup with a clear error instead of opening the database anyway.
    """
    with shared_database_access(DB_PATH):
        _ensure_filmography_column()
        with get_db() as conn:
            apply_migrations(conn)
        log.info("Film Completion API started")
        yield
    log.info("Film Completion API shutting down")


app = FastAPI(
    title="Film Completion API",
    description="Filmography completion tracker powered by IMDb non-commercial data.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@contextmanager
def get_db():
    """Context manager that yields a database connection."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_lab_db():
    """Context manager for the /api/lab/... (R4-2C.2A.1) read-only
    surface. Unlike `get_db()`, this never executes `PRAGMA
    journal_mode = WAL` (a write-capable statement — it can touch the
    DB file's header/mode bits) or any other write-capable setup.

    Opened via the SQLite URI `mode=ro` flag — genuinely read-only at
    the OS/SQLite level, not merely "a connection I promise not to
    write with" — plus `PRAGMA query_only=ON` as an explicit second
    belt: any write attempt through this connection raises
    `sqlite3.OperationalError` before it could ever reach the file.
    No migrations, no schema installers, no write initialization of
    any kind happen on this path."""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _ensure_filmography_column():
    """Add filmography_completed column to person_enrichment if missing.

    Called once at startup so the column is always available.
    """
    try:
        with get_db() as conn:
            conn.execute(
                "ALTER TABLE person_enrichment ADD COLUMN filmography_completed INTEGER DEFAULT 0"
            )
            conn.commit()
            log.info("Added filmography_completed column to person_enrichment")
    except sqlite3.OperationalError:
        pass  # column already exists or table missing


# ─────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────

def _split_genres(genres_str):
    """Split a comma-separated genres string, handling None."""
    return genres_str.split(",") if genres_str else []


def _multi_word_like(column: str, query: str):
    """Build a WHERE clause matching every query word independently.

    Each word is shortened to a prefix (min 4 chars, or word-length − 2)
    to tolerate common spelling variations — e.g. 'Philip' (6 chars) →
    '%Phil%' matches both 'Philip' and 'Phillip'.

    Returns (sql_fragment, params_list).
    """
    words = query.split()
    if not words:
        return "1=1", []
    clauses = []
    params = []
    for w in words:
        if len(w) > 4:
            prefix = w[:max(4, len(w) - 2)]
        else:
            prefix = w
        clauses.append(f"{column} LIKE ?")
        params.append(f"%{prefix}%")
    return " AND ".join(clauses), params


def _title_or_original_like(query: str):
    """WHERE clause matching a query against `primaryTitle` OR
    `originalTitle` — an IMDb-sourced title's display name and its
    original-language name are both legitimate search targets (e.g.
    "Masquerade in Vienna" / "Maskerade"). Each column independently
    must satisfy every query word (via `_multi_word_like`) — this is
    not a per-word mix across the two columns, since that would match
    on an incoherent combination of two different title strings.
    Returns (sql_fragment, params_list)."""
    primary_sql, primary_params = _multi_word_like("t.primaryTitle", query)
    original_sql, original_params = _multi_word_like("t.originalTitle", query)
    return f"(({primary_sql}) OR ({original_sql}))", primary_params + original_params


def _apply_filters(film_list, *, genres=None, yearFrom=None, yearTo=None,
                   titleType=None, excludeTypes=None, watchedOnly=None,
                   excludeGenres=None):
    """Apply common filters to a list of film dicts."""
    if excludeTypes:
        exclude_set = {t.strip() for t in excludeTypes.split(",")}
        film_list = [f for f in film_list if f["titleType"] not in exclude_set]
    if excludeGenres:
        exclude_genre_set = {g.strip().lower() for g in excludeGenres.split(",")}
        film_list = [
            f for f in film_list
            if not (exclude_genre_set & {g.lower() for g in f["genres"]})
        ]
    if genres:
        genre_set = {g.strip().lower() for g in genres.split(",")}
        film_list = [
            f for f in film_list
            if genre_set & {g.lower() for g in f["genres"]}
        ]
    if yearFrom is not None:
        film_list = [f for f in film_list if f["startYear"] and f["startYear"] >= yearFrom]
    if yearTo is not None:
        film_list = [f for f in film_list if f["startYear"] and f["startYear"] <= yearTo]
    if titleType:
        film_list = [f for f in film_list if f["titleType"] == titleType]
    if watchedOnly is True:
        film_list = [f for f in film_list if f["isWatched"]]
    elif watchedOnly is False:
        film_list = [f for f in film_list if not f["isWatched"]]
    return film_list


def _completion_stats(film_list):
    """Return total / watched / unwatched / completion %."""
    total = len(film_list)
    watched = sum(1 for f in film_list if f["isWatched"])
    return {
        "total": total,
        "watched": watched,
        "unwatched": total - watched,
        "completionPercent": round(watched / total * 100, 1) if total > 0 else 0,
    }


# ─────────────────────────────────────────────────────────
# Enrichment Helpers (lazy on-demand via TMDB/DDD)
# ─────────────────────────────────────────────────────────

def _get_title_enrichment(conn, tconst: str) -> dict | None:
    """Return enrichment data for a title, or None if not yet enriched."""
    row = conn.execute(
        "SELECT * FROM title_enrichment WHERE tconst = ?", (tconst,)
    ).fetchone()
    if not row:
        return None
    return {
        "tmdbId": row["tmdb_id"],
        "overview": row["overview"] or "",
        "tagline": row["tagline"] or "",
        "posterUrl": f"{TMDB_IMAGE_BASE}w500{row['poster_path']}" if row["poster_path"] else None,
        "backdropUrl": f"{TMDB_IMAGE_BASE}w1280{row['backdrop_path']}" if row["backdrop_path"] else None,
        "posterPath": row["poster_path"] or "",
        "backdropPath": row["backdrop_path"] or "",
        "collectionName": row["collection_name"],
        "budget": row["budget"],
        "revenue": row["revenue"],
        "spokenLanguages": json.loads(row["spoken_languages"]) if row["spoken_languages"] else [],
        "tmdbGenres": json.loads(row["tmdb_genres"]) if row["tmdb_genres"] else [],
    }


def _get_title_triggers(conn, tconst: str) -> list[dict]:
    """Return content triggers grouped by category.

    Batch 4.1A.1: filters to signal-bearing rows only, via
    `pipeline.enrich.DDD_SIGNAL_SQL_PREDICATE` — the same rule the
    sparse writer (`persist_title_ddd_result`) uses to decide what to
    store. This makes the payload representation-independent: a
    legacy dense title (stored with every DDD topic, including
    zero-signal defaults) and a title written sparsely by the new
    writer return identical trigger lists for identical underlying
    DDD evidence, without requiring production compaction of existing
    dense rows."""
    from pipeline.enrich import DDD_SIGNAL_SQL_PREDICATE

    try:
        rows = conn.execute(
            f"""SELECT category, topic_name, slug, yes_votes, no_votes, result, top_comment
               FROM title_triggers WHERE tconst = ? AND {DDD_SIGNAL_SQL_PREDICATE}
               ORDER BY category, topic_name""",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "category": r["category"],
            "topicName": r["topic_name"],
            "slug": r["slug"],
            "yesVotes": r["yes_votes"],
            "noVotes": r["no_votes"],
            "result": r["result"],
            "comment": r["top_comment"],
        }
        for r in rows
    ]


def _get_title_keywords(conn, tconst: str) -> list[dict]:
    """Return TMDB keywords for a title."""
    rows = conn.execute(
        "SELECT keyword_id, keyword FROM title_keywords WHERE tconst = ?",
        (tconst,),
    ).fetchall()
    return [{"id": r["keyword_id"], "name": r["keyword"]} for r in rows]


def _get_title_images(conn, tconst: str) -> dict:
    """Return images grouped by type."""
    try:
        rows = conn.execute(
            """SELECT type, file_path, width, height, vote_average, vote_count
               FROM title_images WHERE tconst = ?
               ORDER BY vote_average DESC""",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {"backdrops": [], "posters": [], "logos": []}
    result = {"backdrops": [], "posters": [], "logos": []}
    for r in rows:
        img_type = r["type"] + "s"  # 'backdrop' → 'backdrops'
        if img_type in result:
            result[img_type].append({
                "url": f"{TMDB_IMAGE_BASE}w780{r['file_path']}",
                "width": r["width"],
                "height": r["height"],
                "voteAverage": r["vote_average"],
            })
    return result


def _get_title_deaths(conn, tconst: str) -> list[dict]:
    """Return Cinemorgue character-death data for a title."""
    try:
        rows = conn.execute(
            """SELECT actor_name, character_name, death_description,
                      death_sex, qualifiers, nconst
               FROM cinemorgue_deaths
               WHERE tconst = ?
               ORDER BY death_sex, actor_name""",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []  # table may not exist yet

    return [
        {
            "actorName": r["actor_name"],
            "characterName": r["character_name"],
            "deathDescription": r["death_description"],
            "sex": r["death_sex"],
            "qualifiers": r["qualifiers"],
            "nconst": r["nconst"],
        }
        for r in rows
    ]


def _get_title_review_scores(conn, tconst: str) -> list[dict]:
    """Return external review scores (Rotten Tomatoes, Metacritic, etc.)."""
    try:
        rows = conn.execute(
            """SELECT source_name, score, score_normalized, determination_qid
               FROM title_review_scores WHERE tconst = ?
               ORDER BY source_name""",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "source": r["source_name"],
            "score": r["score"],
            "scoreNormalized": r["score_normalized"],
            "type": r["determination_qid"],
        }
        for r in rows
    ]


def _get_title_awards(conn, tconst: str) -> list[dict]:
    """Return awards won and nominated."""
    try:
        rows = conn.execute(
            """SELECT award_label, result, ceremony_label, year
               FROM title_awards WHERE tconst = ?
               ORDER BY year DESC, result""",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "award": r["award_label"],
            "result": r["result"],
            "ceremony": r["ceremony_label"],
            "year": r["year"],
        }
        for r in rows
    ]


def _get_title_wikidata_genres(conn, tconst: str) -> list[dict]:
    """Return granular Wikidata sub-genres."""
    try:
        rows = conn.execute(
            "SELECT genre_qid, genre_label FROM title_wikidata_genres WHERE tconst = ?",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"qid": r["genre_qid"], "label": r["genre_label"]} for r in rows]


def _get_title_recommendations(conn, tconst: str) -> list[dict]:
    """Return TMDB's per-film recommendations, with posters and watched
    status resolved locally where the recommended film is in our own
    catalog (recommended_tconst is only set when it already was)."""
    try:
        rows = conn.execute(
            """SELECT recommended_tconst, title, vote_average, vote_count, poster_path
               FROM title_recommendations WHERE tconst = ?
               ORDER BY vote_average DESC NULLS LAST""",
            (tconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    local_tconsts = [r["recommended_tconst"] for r in rows if r["recommended_tconst"]]
    watched_map: dict[str, bool] = {}
    if local_tconsts:
        placeholders = ",".join("?" * len(local_tconsts))
        watched_map = {
            r["tconst"]: bool(r["isWatched"])
            for r in conn.execute(
                f"SELECT tconst, isWatched FROM titles WHERE tconst IN ({placeholders})",
                local_tconsts,
            ).fetchall()
        }

    return [
        {
            "tconst": r["recommended_tconst"],
            "title": r["title"],
            "voteAverage": r["vote_average"],
            "voteCount": r["vote_count"],
            "posterUrl": f"{TMDB_IMAGE_BASE}w342{r['poster_path']}" if r["poster_path"] else None,
            "isWatched": watched_map.get(r["recommended_tconst"]),
        }
        for r in rows
    ]


def _get_person_deaths(conn, nconst: str) -> list[dict]:
    """Return Cinemorgue death filmography for a person."""
    try:
        rows = conn.execute(
            """SELECT film_title, film_year, character_name,
                      death_description, qualifiers, tconst
               FROM cinemorgue_deaths
               WHERE nconst = ?
               ORDER BY film_year""",
            (nconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    return [
        {
            "filmTitle": r["film_title"],
            "filmYear": r["film_year"],
            "characterName": r["character_name"],
            "deathDescription": r["death_description"],
            "qualifiers": r["qualifiers"],
            "tconst": r["tconst"],
        }
        for r in rows
    ]


def _get_person_death_categories(conn, nconst: str) -> list[dict]:
    """Return death-scene categories for a person with counts."""
    try:
        rows = conn.execute(
            """SELECT category, COUNT(*) as count
               FROM cinemorgue_death_categories WHERE nconst = ?
               GROUP BY category ORDER BY count DESC""",
            (nconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"category": r["category"], "count": r["count"]} for r in rows]


def _get_person_enrichment(conn, nconst: str) -> dict | None:
    """Return enrichment data for a person, or None if not enriched."""
    row = conn.execute(
        "SELECT * FROM person_enrichment WHERE nconst = ?", (nconst,)
    ).fetchone()
    if not row:
        return None

    # Parse also_known_as JSON
    aka_raw = row["also_known_as"] if "also_known_as" in row.keys() else "[]"
    try:
        also_known_as = json.loads(aka_raw) if aka_raw else []
    except (json.JSONDecodeError, TypeError):
        also_known_as = []

    # Profile images
    images = []
    try:
        img_rows = conn.execute(
            "SELECT file_path, width, height, vote_average, vote_count FROM person_images WHERE nconst = ? ORDER BY vote_average DESC",
            (nconst,),
        ).fetchall()
        for ir in img_rows:
            images.append({
                "url": f"{TMDB_IMAGE_BASE}w185{ir['file_path']}",
                "hdUrl": f"{TMDB_IMAGE_BASE}w500{ir['file_path']}",
                "originalUrl": f"{TMDB_IMAGE_BASE}original{ir['file_path']}",
                "width": ir["width"],
                "height": ir["height"],
            })
    except sqlite3.OperationalError:
        pass  # person_images table may not exist yet

    # Gender label
    gender_map = {0: None, 1: "female", 2: "male", 3: "non-binary"}
    gender_val = row["gender"] if "gender" in row.keys() else 0
    birthday_val = row["birthday"] if "birthday" in row.keys() else ""
    deathday_val = row["deathday"] if "deathday" in row.keys() else ""

    def _commons_url(filename: str | None) -> str | None:
        if not filename:
            return None
        from urllib.parse import quote
        return f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(filename)}"

    cols = row.keys()
    return {
        "tmdbId": row["tmdb_id"],
        "profileUrl": f"{TMDB_IMAGE_BASE}w185{row['profile_path']}" if row["profile_path"] else None,
        "profileHdUrl": f"{TMDB_IMAGE_BASE}w500{row['profile_path']}" if row["profile_path"] else None,
        "biography": row["biography"] or "",
        "birthday": birthday_val or None,
        "deathday": deathday_val or None,
        "gender": gender_map.get(gender_val),
        "alsoKnownAs": also_known_as,
        "placeOfBirth": row["place_of_birth"] or "",
        "homepage": row["homepage"] or "",
        "images": images,
        "knownForDepartment": row["known_for_department"] if "known_for_department" in cols else None,
        # Wikidata-derived identity fields (see enrich_person_wikidata).
        "wdGender": row["wd_gender"] if "wd_gender" in cols else None,
        "nativeName": row["native_name"] if "native_name" in cols else None,
        "nativeNameLang": row["native_name_lang"] if "native_name_lang" in cols else None,
        "birthName": row["birth_name"] if "birth_name" in cols else None,
        "nickname": row["nickname"] if "nickname" in cols else None,
        "pseudonym": row["pseudonym"] if "pseudonym" in cols else None,
        "nameInKana": row["name_in_kana"] if "name_in_kana" in cols else None,
        "handedness": row["handedness"] if "handedness" in cols else None,
        "wdImageUrl": _commons_url(row["wd_image_filename"]) if "wd_image_filename" in cols else None,
        "signatureUrl": _commons_url(row["signature_filename"]) if "signature_filename" in cols else None,
        "plaqueImageUrl": _commons_url(row["plaque_image_filename"]) if "plaque_image_filename" in cols else None,
        "graveImageUrl": _commons_url(row["grave_image_filename"]) if "grave_image_filename" in cols else None,
    }


def _get_person_citizenship(conn, nconst: str) -> list[str]:
    """Return country-of-citizenship labels (P27), most people have 1, some 2+."""
    try:
        rows = conn.execute(
            "SELECT country_label FROM person_citizenship WHERE nconst = ? ORDER BY country_label",
            (nconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [r["country_label"] for r in rows if r["country_label"]]


def _get_person_death_details(conn, nconst: str) -> dict | None:
    """Return structured death date/manner/cause (P570/P1196/P509) —
    complements Cinemorgue's free-text death_description rather than
    duplicating it."""
    try:
        row = conn.execute(
            """SELECT death_date, manner_of_death_label, cause_of_death_label
               FROM person_death_details WHERE nconst = ?""",
            (nconst,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row or not (row["death_date"] or row["manner_of_death_label"] or row["cause_of_death_label"]):
        return None
    return {
        "date": row["death_date"],
        "manner": row["manner_of_death_label"],
        "cause": row["cause_of_death_label"],
    }


_RELATION_LABELS = {
    "father": "Father", "mother": "Mother", "sibling": "Sibling",
    "unmarried_partner": "Partner", "spouse": "Spouse",
    "child": "Child", "significant_person": "Significant person",
}


def _get_person_relations(conn, nconst: str) -> list[dict]:
    """Return family/personal relations (father/mother/sibling/spouse/
    partner/child/significant person), cross-linked to our own persons
    table by name where a match exists."""
    try:
        rows = conn.execute(
            """SELECT relation_type, related_label, related_nconst
               FROM person_relations WHERE nconst = ?
               ORDER BY relation_type, related_label""",
            (nconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "type": r["relation_type"],
            "typeLabel": _RELATION_LABELS.get(r["relation_type"], r["relation_type"]),
            "label": r["related_label"],
            "nconst": r["related_nconst"],
        }
        for r in rows
    ]


def _get_person_occupations(conn, nconst: str) -> list[str]:
    """Return Wikidata occupation labels (P106), e.g. 'film actor', 'director'."""
    try:
        rows = conn.execute(
            "SELECT occupation_label FROM person_occupations WHERE nconst = ? ORDER BY occupation_label",
            (nconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [r["occupation_label"] for r in rows if r["occupation_label"]]


def _get_person_awards(conn, nconst: str) -> list[dict]:
    """Return the person's own Wikidata awards (P166/P1411) — as opposed
    to title_awards, which is per-film."""
    try:
        rows = conn.execute(
            """SELECT award_label, result, ceremony_label, year
               FROM person_awards WHERE nconst = ?
               ORDER BY year DESC, result""",
            (nconst,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "award": r["award_label"],
            "result": r["result"],
            "ceremony": r["ceremony_label"],
            "year": r["year"],
        }
        for r in rows
    ]


# ─────────────────────────────────────────────────────────
# Person Search
# ─────────────────────────────────────────────────────────

def _fts_query(raw: str) -> str:
    """Convert user input into an FTS5 prefix query.

    Each word gets a trailing '*' for prefix matching.  Special FTS
    characters are stripped to avoid query-syntax errors.
    """
    safe = "".join(c if c.isalnum() or c in " -" else " " for c in raw)
    words = safe.split()
    if not words:
        return ""
    return " ".join(f'"{w}"*' for w in words)


def _resolve_known_for(conn, tconst_csv):
    """Return a list of {tconst, title, year} for a comma-separated tconst string."""
    if not tconst_csv:
        return []
    tconsts = [t.strip() for t in tconst_csv.split(",") if t.strip()]
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"""SELECT tconst, primaryTitle, startYear
            FROM titles WHERE tconst IN ({placeholders})""",
        tconsts,
    ).fetchall()
    return [{"tconst": r["tconst"], "title": r["primaryTitle"], "year": r["startYear"]} for r in rows]


def _attach_profile_urls(conn, results: list[dict]):
    """Batch-attach profileUrl to a list of person result dicts."""
    if not results:
        return
    nconsts = [r["nconst"] for r in results]
    placeholders = ",".join("?" * len(nconsts))
    photo_rows = conn.execute(
        f"SELECT nconst, profile_path FROM person_enrichment WHERE nconst IN ({placeholders})",
        nconsts,
    ).fetchall()
    photo_map = {r["nconst"]: r["profile_path"] for r in photo_rows}
    for r in results:
        pp = photo_map.get(r["nconst"])
        r["profileUrl"] = f"{TMDB_IMAGE_BASE}w185{pp}" if pp else None


def _attach_poster_urls(conn, films: list[dict]):
    """Batch-attach posterUrl to a list of film dicts."""
    if not films:
        return
    tconsts = [f["tconst"] for f in films]
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"SELECT tconst, poster_path FROM title_enrichment WHERE tconst IN ({placeholders})",
        tconsts,
    ).fetchall()
    poster_map = {r["tconst"]: r["poster_path"] for r in rows}
    for f in films:
        pp = poster_map.get(f["tconst"])
        f["posterUrl"] = f"{TMDB_IMAGE_BASE}w342{pp}" if pp else None


@app.get("/api/search/person")
def search_person(q: str = Query(..., min_length=2), limit: int = 15) -> dict:
    """Search for persons by name or nconst.

    Uses FTS5 full-text search when available, and falls back to
    LIKE-based matching for existing databases that do not yet have the
    persons_fts virtual table. Direct nconst lookup (e.g. 'nm0000229')
    is also supported. Results include known-for titles.
    """
    q = q.strip()
    with get_db() as conn:
        # ── Direct nconst lookup ──
        if q.lower().startswith("nm") and q[2:].isdigit():
            row = conn.execute(
                "SELECT * FROM persons WHERE nconst = ?", (q.lower(),)
            ).fetchone()
            if row:
                known_for_titles = row["knownForTitles"] if "knownForTitles" in row.keys() else None
                credit_count = row["creditCount"] if "creditCount" in row.keys() else 0
                result = [{
                    "nconst": row["nconst"],
                    "name": row["primaryName"],
                    "birthYear": row["birthYear"],
                    "deathYear": row["deathYear"],
                    "professions": row["primaryProfession"].split(",") if row["primaryProfession"] else [],
                    "creditCount": credit_count or 0,
                    "knownFor": _resolve_known_for(conn, known_for_titles),
                }]
                _attach_profile_urls(conn, result)
                return {"results": result, "query": q}
            return {"results": [], "query": q}

        results = []
        try:
            # ── FTS5 full-text search ──
            fts_q = _fts_query(q)
            if not fts_q:
                return {"results": [], "query": q}

            rows = conn.execute(
                """SELECT p.nconst, p.primaryName, p.birthYear, p.deathYear,
                          p.primaryProfession
                   FROM persons_fts fts
                   JOIN persons p ON p.nconst = fts.nconst
                   WHERE persons_fts MATCH ?
                   LIMIT ?""",
                (fts_q, limit),
            ).fetchall()

            for r in rows:
                known_for_titles = None
                credit_count = 0
                if "knownForTitles" in r.keys():
                    known_for_titles = r["knownForTitles"]
                if "creditCount" in r.keys():
                    credit_count = r["creditCount"] or 0
                results.append({
                    "nconst": r["nconst"],
                    "name": r["primaryName"],
                    "birthYear": r["birthYear"],
                    "deathYear": r["deathYear"],
                    "professions": r["primaryProfession"].split(",") if r["primaryProfession"] else [],
                    "creditCount": credit_count,
                    "knownFor": _resolve_known_for(conn, known_for_titles),
                })
        except sqlite3.OperationalError:
            # Fallback for databases that have not built the FTS table yet.
            like_terms = [w for w in q.split() if w]
            if like_terms:
                clauses = []
                params = []
                for term in like_terms:
                    clauses.append("(p.primaryName LIKE ? OR p.nconst LIKE ?)")
                    prefix = f"%{term}%"
                    params.extend([prefix, prefix])
                where_sql = " AND ".join(clauses)
                rows = conn.execute(
                    f"""SELECT p.nconst, p.primaryName, p.birthYear, p.deathYear,
                               p.primaryProfession
                           FROM persons p
                           WHERE {where_sql}
                           LIMIT ?""",
                    (*params, limit),
                ).fetchall()
                for r in rows:
                    known_for_titles = None
                    credit_count = 0
                    if "knownForTitles" in r.keys():
                        known_for_titles = r["knownForTitles"]
                    if "creditCount" in r.keys():
                        credit_count = r["creditCount"] or 0
                    results.append({
                        "nconst": r["nconst"],
                        "name": r["primaryName"],
                        "birthYear": r["birthYear"],
                        "deathYear": r["deathYear"],
                        "professions": r["primaryProfession"].split(",") if r["primaryProfession"] else [],
                        "creditCount": credit_count,
                        "knownFor": _resolve_known_for(conn, known_for_titles),
                    })

        # Attach profile photos from enrichment table
        _attach_profile_urls(conn, results)

    return {"results": results, "query": q}


# ─────────────────────────────────────────────────────────
# Title Search
# ─────────────────────────────────────────────────────────

@app.get("/api/search/title")
def search_title(q: str = Query(..., min_length=2), limit: int = 20) -> dict:
    """Search for titles by name or tconst.

    Uses multi-word LIKE matching for flexibility (FTS5 is not
    built for titles since the corpus is too large and partial
    title matching works well with LIKE). Matches against BOTH
    `primaryTitle` and `originalTitle` (R4-2C.2B.2B) — an IMDb-sourced
    catalog should not make a film's original-language title
    effectively unsearchable just because a localized/display title
    exists (e.g. "Masquerade in Vienna" / original "Maskerade").

    Ordering tiers (R4-2C.2B.2B.1 — parity correction): an exact
    originalTitle match ranks EQUALLY with an exact primaryTitle match,
    not below it — an original-language title is a first-class search
    identity, not a secondary one, so which column happened to match
    must not by itself change a title's rank. Earlier tiering ranked
    exact-primary strictly above exact-original, which could push a
    correct original-title match (e.g. "Maskerade") outside a typical
    results window when enough other titles shared an exact primary
    match. Tie-break: numVotes DESC, then tconst ASC for fully
    deterministic, stable ordering.
    """
    q_stripped = q.strip()

    with get_db() as conn:
        # Direct tconst lookup
        if q_stripped.lower().startswith("tt") and q_stripped[2:].isdigit():
            row = conn.execute(
                """SELECT t.tconst, t.primaryTitle, t.originalTitle,
                          t.titleType, t.startYear, t.genres, t.isWatched,
                          r.averageRating, r.numVotes
                   FROM titles t LEFT JOIN ratings r ON t.tconst = r.tconst
                   WHERE t.tconst = ?""",
                (q_stripped.lower(),),
            ).fetchone()
            if row:
                return {
                    "results": [{
                        "tconst": row["tconst"],
                        "primaryTitle": row["primaryTitle"],
                        "originalTitle": row["originalTitle"],
                        "titleType": row["titleType"],
                        "startYear": row["startYear"],
                        "genres": _split_genres(row["genres"]),
                        "isWatched": bool(row["isWatched"]),
                        "averageRating": row["averageRating"],
                        "numVotes": row["numVotes"],
                    }],
                    "query": q,
                }
            return {"results": [], "query": q}

        where_sql, where_params = _title_or_original_like(q)
        exact_param = q_stripped
        prefix_param = f"{q_stripped}%"
        rows = conn.execute(
            f"""SELECT t.tconst, t.primaryTitle, t.originalTitle,
                      t.titleType, t.startYear, t.genres, t.isWatched,
                      r.averageRating, r.numVotes
               FROM titles t
               LEFT JOIN ratings r ON t.tconst = r.tconst
               WHERE {where_sql} AND t.isAdult = 0
               ORDER BY
                   CASE
                       WHEN t.primaryTitle LIKE ? OR t.originalTitle LIKE ? THEN 0
                       WHEN t.primaryTitle LIKE ? OR t.originalTitle LIKE ? THEN 1
                       ELSE 2
                   END,
                   r.numVotes DESC NULLS LAST,
                   t.tconst ASC
               LIMIT ?""",
            (*where_params, exact_param, exact_param, prefix_param, prefix_param, limit),
        ).fetchall()

    return {
        "results": [
            {
                "tconst": r["tconst"],
                "primaryTitle": r["primaryTitle"],
                "originalTitle": r["originalTitle"],
                "titleType": r["titleType"],
                "startYear": r["startYear"],
                "genres": _split_genres(r["genres"]),
                "isWatched": bool(r["isWatched"]),
                "averageRating": r["averageRating"],
                "numVotes": r["numVotes"],
            }
            for r in rows
        ],
        "query": q,
    }


# ─────────────────────────────────────────────────────────
# Semantic Movie Search (natural language)
# ─────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────
# Semantic Search — Hybrid scoring (embedding + keywords + people + year)
# ─────────────────────────────────────────────────────────

# Lazy-loaded model — initialized once on first semantic search request
_semantic_model = None


def _get_semantic_model():
    """Load sentence-transformer model lazily (first call ~2-5s, then cached)."""
    global _semantic_model
    if _semantic_model is None:
        from sentence_transformers import SentenceTransformer
        from config import SENTENCE_MODEL_NAME
        log.info("Loading sentence-transformer model for semantic search...")
        _semantic_model = SentenceTransformer(SENTENCE_MODEL_NAME)
        log.info("Sentence-transformer model loaded.")
    return _semantic_model


# Stopwords excluded from keyword matching
_SEARCH_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "is", "are", "was", "were", "be", "been",
    "being", "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "can", "about", "into", "through",
    "during", "before", "after", "above", "below", "between", "out", "off",
    "over", "under", "again", "then", "once", "here", "there", "when",
    "where", "why", "how", "all", "each", "every", "both", "few", "more",
    "most", "other", "some", "such", "no", "not", "only", "so", "than",
    "too", "very", "just", "that", "this", "it", "its", "who", "whom",
    "which", "what", "their", "they", "them", "my", "your", "his", "her",
    "up", "down", "as", "movie", "film", "story", "scene", "man", "woman",
    "one", "two", "new", "old", "get", "gets", "got", "set",
})

# Hybrid score weights
_W_EMBED = 0.60
_W_KEYWORD = 0.25
_W_PERSON = 0.10
_W_YEAR = 0.05


def _tokenize_query(q: str) -> list[str]:
    """Extract meaningful words from a search query (lowercase, no stopwords, len >= 3)."""
    import re
    words = re.findall(r"[a-zA-Z]+", q.lower())
    return [w for w in words if w not in _SEARCH_STOPWORDS and len(w) >= 3]


def _keyword_match_scores(
    conn: sqlite3.Connection, query_words: list[str],
) -> dict[str, tuple[float, list[str]]]:
    """Find movies whose TMDB keywords match query words.

    Returns: {tconst: (score 0-1, [matched_keywords])}
    """
    if not query_words:
        return {}

    from collections import defaultdict

    # Parameterized LIKE conditions (query_words are pure-alpha from regex)
    conditions = " OR ".join("LOWER(keyword) LIKE ?" for _ in query_words)
    params = [f"%{w}%" for w in query_words]

    try:
        rows = conn.execute(
            f"SELECT tconst, keyword FROM title_keywords WHERE {conditions}",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}

    matches: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        matches[r["tconst"]].add(r["keyword"])

    return {
        tconst: (min(len(kws) / len(query_words), 1.0), sorted(kws))
        for tconst, kws in matches.items()
    }


def _extract_person_candidates(q: str) -> list[str]:
    """Extract potential person names from query (2+ consecutive capitalized words)."""
    import re

    names: list[str] = []
    # Standard "Firstname Lastname" patterns
    names.extend(re.findall(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b", q))
    # After directing/acting cues even if lowercase ("directed by ridley scott")
    for m in re.finditer(
        r"(?:directed|starring|with|by|actor|actress|director|written)\s+"
        r"([A-Za-z]+(?:\s+[A-Za-z]+){1,3})",
        q, re.IGNORECASE,
    ):
        candidate = m.group(1).strip()
        # Filter out obvious non-names (all lowercase common words)
        words = candidate.split()
        if any(w[0].isupper() for w in words) or len(words) >= 2:
            names.append(candidate)

    return list(set(names))


def _person_match_scores(
    conn: sqlite3.Connection, person_names: list[str],
) -> dict[str, tuple[float, list[dict]]]:
    """Find movies featuring people whose names match the query.

    Returns: {tconst: (1.0, [{"name": str, "role": str}])}
    """
    if not person_names:
        return {}

    from collections import defaultdict

    all_matches: dict[str, list[dict]] = defaultdict(list)

    for name in person_names:
        name_lower = name.lower()
        # Search principals (actors, actresses, directors, etc.)
        try:
            rows = conn.execute("""
                SELECT p.primaryName, pr.tconst, pr.category
                FROM persons p
                JOIN effective_principals pr ON p.nconst = pr.nconst
                WHERE LOWER(p.primaryName) = ?
            """, (name_lower,)).fetchall()
            for r in rows:
                all_matches[r["tconst"]].append({
                    "name": r["primaryName"], "role": r["category"],
                })
        except sqlite3.OperationalError:
            pass

        # Search crew table (directors, writers)
        try:
            rows = conn.execute("""
                SELECT p.primaryName, c.tconst, c.role
                FROM persons p
                JOIN crew c ON p.nconst = c.nconst
                WHERE LOWER(p.primaryName) = ?
            """, (name_lower,)).fetchall()
            for r in rows:
                all_matches[r["tconst"]].append({
                    "name": r["primaryName"], "role": r["role"],
                })
        except sqlite3.OperationalError:
            pass

    # Deduplicate per movie
    result: dict[str, tuple[float, list[dict]]] = {}
    for tconst, people in all_matches.items():
        seen: set[tuple[str, str]] = set()
        unique: list[dict] = []
        for p in people:
            key = (p["name"], p["role"])
            if key not in seen:
                seen.add(key)
                unique.append(p)
        result[tconst] = (1.0, unique)

    return result


def _extract_year_from_query(q: str) -> tuple[int | None, int | None]:
    """Extract year or decade from query text.

    Returns: (year_from, year_to)  or  (None, None)
    """
    import re

    # Exact year: "1997", "from 2015"
    m = re.search(r"\b(19\d{2}|20[0-2]\d)\b", q)
    if m:
        year = int(m.group(1))
        return year, year

    # Decade: "1980s", "80s", "the 90s"
    m = re.search(r"\b(?:the\s+)?(19|20)?(\d)0s\b", q, re.IGNORECASE)
    if m:
        decade_digit = int(m.group(2))
        if m.group(1):
            century = int(m.group(1)) * 100
        else:
            century = 1900 if decade_digit >= 2 else 2000
        start = century + decade_digit * 10
        return start, start + 9

    return None, None


@app.get("/api/search/semantic")
def search_semantic(
    q: str = Query(..., min_length=3, description="Natural language description of a movie"),
    n: int = Query(20, ge=1, le=100),
    watchedOnly: bool | None = None,
) -> dict:
    """Hybrid semantic search combining embedding similarity with keyword,
    person, and year matching for richer, more intelligent results.

    Signals used:
      1. Embedding cosine similarity (60%) — semantic understanding of plot/theme
      2. TMDB keyword overlap (25%) — exact topic matching (e.g. "iceberg")
      3. Person name matching (10%) — actors, directors, writers
      4. Year / decade matching (5%) — temporal relevance
    """
    import numpy as np

    model = _get_semantic_model()
    query_vec = model.encode(
        [q], normalize_embeddings=True, show_progress_bar=False,
    )[0].astype(np.float32)

    # Extract search signals from query text
    query_words = _tokenize_query(q)
    person_names = _extract_person_candidates(q)
    year_from, year_to = _extract_year_from_query(q)

    with get_db() as conn:
        # Check if the rich search index has been built
        has_search_index = False
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM movie_search_index WHERE search_embedding IS NOT NULL"
            ).fetchone()[0]
            has_search_index = cnt > 0
        except sqlite3.OperationalError:
            pass

        watched_filter = ""
        if watchedOnly is True:
            watched_filter = "AND t.isWatched = 1"
        elif watchedOnly is False:
            watched_filter = "AND t.isWatched = 0"

        # Prefer rich search_embedding; fall back to title_features.text_embedding
        if has_search_index:
            rows = conn.execute(f"""
                SELECT si.tconst, si.search_embedding AS embedding,
                       t.primaryTitle, t.originalTitle, t.titleType,
                       t.startYear, t.runtimeMinutes, t.genres, t.isWatched,
                       r.averageRating, r.numVotes,
                       te.origin_country, te.overview, te.original_language
                FROM movie_search_index si
                JOIN titles t ON t.tconst = si.tconst
                LEFT JOIN ratings r ON t.tconst = r.tconst
                LEFT JOIN title_enrichment te ON t.tconst = te.tconst
                WHERE si.search_embedding IS NOT NULL AND t.isAdult = 0
                {watched_filter}
            """).fetchall()
        else:
            rows = conn.execute(f"""
                SELECT tf.tconst, tf.text_embedding AS embedding,
                       t.primaryTitle, t.originalTitle, t.titleType,
                       t.startYear, t.runtimeMinutes, t.genres, t.isWatched,
                       r.averageRating, r.numVotes,
                       te.origin_country, te.overview, te.original_language
                FROM title_features tf
                JOIN titles t ON t.tconst = tf.tconst
                LEFT JOIN ratings r ON t.tconst = r.tconst
                LEFT JOIN title_enrichment te ON t.tconst = te.tconst
                WHERE tf.text_embedding IS NOT NULL AND t.isAdult = 0
                {watched_filter}
            """).fetchall()

        if not rows:
            return {"results": [], "query": q, "total": 0}

        # Compute bonus scores from keywords and people
        keyword_scores = _keyword_match_scores(conn, query_words)
        person_scores = _person_match_scores(conn, person_names)

        # Score every title
        scored: list[tuple] = []
        for row in rows:
            tconst = row["tconst"]

            # 1. Embedding similarity
            vec = np.frombuffer(row["embedding"], dtype=np.float32)
            embed_sim = float(np.dot(query_vec, vec))

            # 2. Keyword bonus
            kw_score, kw_matched = keyword_scores.get(tconst, (0.0, []))

            # 3. Person bonus
            p_score, p_matched = person_scores.get(tconst, (0.0, []))

            # 4. Year bonus
            year_score = 0.0
            if year_from is not None and row["startYear"]:
                if year_from <= row["startYear"] <= (year_to or year_from):
                    year_score = 1.0
                elif abs(row["startYear"] - year_from) <= 2:
                    year_score = 0.5

            hybrid = (
                _W_EMBED * embed_sim
                + _W_KEYWORD * kw_score
                + _W_PERSON * p_score
                + _W_YEAR * year_score
            )

            scored.append((
                hybrid, embed_sim, kw_score, kw_matched,
                p_score, p_matched, year_score, row,
            ))

        # Rank by hybrid score
        scored.sort(key=lambda x: x[0], reverse=True)
        top = scored[:n]

        results = []
        for (
            hybrid, embed_sim, kw_score, kw_matched,
            p_score, p_matched, year_score, row,
        ) in top:
            countries = []
            if row["origin_country"]:
                try:
                    countries = json.loads(row["origin_country"])
                except (json.JSONDecodeError, TypeError):
                    pass

            results.append({
                "tconst": row["tconst"],
                "primaryTitle": row["primaryTitle"],
                "originalTitle": row["originalTitle"],
                "titleType": row["titleType"],
                "startYear": row["startYear"],
                "runtimeMinutes": row["runtimeMinutes"],
                "genres": _split_genres(row["genres"]),
                "isWatched": bool(row["isWatched"]),
                "averageRating": row["averageRating"],
                "numVotes": row["numVotes"],
                "similarity": round(hybrid, 4),
                "embeddingSimilarity": round(embed_sim, 4),
                "matchedKeywords": kw_matched,
                "matchedPeople": p_matched,
                "yearMatch": year_score > 0,
                "countries": countries,
                "overview": row["overview"] or None,
                "originalLanguage": row["original_language"] or None,
            })

        _attach_poster_urls(conn, results)

    return {
        "results": results,
        "query": q,
        "total": len(rows),
        "queryAnalysis": {
            "tokens": query_words,
            "detectedPeople": person_names,
            "detectedYear": [year_from, year_to] if year_from else None,
        },
        "usingSearchIndex": has_search_index,
    }


@app.post("/api/search/build-index")
def build_search_index() -> dict:
    """Build the rich search index with all available metadata baked into
    sentence-transformer embeddings.

    For each movie, creates a text blob from:  title, tagline, overview,
    genres, TMDB keywords, top-5 cast with character names, directors,
    writers, year, and country.

    One-time operation (~5-10 min for 80k movies on CPU).
    """
    import numpy as np

    model = _get_semantic_model()

    with get_db() as conn:
        # Ensure table exists
        conn.execute("""
            CREATE TABLE IF NOT EXISTS movie_search_index (
                tconst TEXT PRIMARY KEY,
                search_text TEXT NOT NULL,
                search_embedding BLOB
            )
        """)

        # ── Gather all metadata ──

        titles = conn.execute("""
            SELECT t.tconst, t.primaryTitle, t.startYear, t.genres,
                   te.overview, te.tagline, te.origin_country,
                   te.original_language, te.collection_name
            FROM titles t
            JOIN title_enrichment te ON t.tconst = te.tconst
            WHERE te.overview IS NOT NULL AND te.overview != ''
              AND t.isAdult = 0
        """).fetchall()

        if not titles:
            return {"status": "error", "message": "No titles with overviews found"}

        # Keywords per movie
        kw_map: dict[str, str] = {}
        for r in conn.execute(
            "SELECT tconst, GROUP_CONCAT(keyword, ', ') AS kws "
            "FROM title_keywords GROUP BY tconst"
        ).fetchall():
            kw_map[r["tconst"]] = r["kws"]

        # Top-5 cast per movie
        cast_map: dict[str, list[str]] = {}
        for r in conn.execute("""
            SELECT pr.tconst, p.primaryName, pr.category, pr.characters
            FROM principals pr
            JOIN persons p ON p.nconst = pr.nconst
            WHERE pr.category IN ('actor', 'actress', 'self')
            ORDER BY pr.tconst, pr.ordering
        """).fetchall():
            lst = cast_map.setdefault(r["tconst"], [])
            if len(lst) < 5:
                chars = ""
                if r["characters"]:
                    try:
                        chars = ", ".join(json.loads(r["characters"]))
                    except (json.JSONDecodeError, TypeError):
                        chars = str(r["characters"])
                entry = f"{r['primaryName']} as {chars}" if chars else r["primaryName"]
                lst.append(entry)

        # Directors per movie
        dir_map: dict[str, list[str]] = {}
        for r in conn.execute("""
            SELECT c.tconst, p.primaryName
            FROM crew c
            JOIN persons p ON p.nconst = c.nconst
            WHERE c.role = 'director'
        """).fetchall():
            dir_map.setdefault(r["tconst"], []).append(r["primaryName"])

        # Writers per movie
        writer_map: dict[str, list[str]] = {}
        for r in conn.execute("""
            SELECT c.tconst, p.primaryName
            FROM crew c
            JOIN persons p ON p.nconst = c.nconst
            WHERE c.role = 'writer'
        """).fetchall():
            writer_map.setdefault(r["tconst"], []).append(r["primaryName"])

        # ── Build rich text per movie ──

        tconsts: list[str] = []
        texts: list[str] = []

        for t in titles:
            tc = t["tconst"]
            parts: list[str] = []

            if t["primaryTitle"]:
                parts.append(t["primaryTitle"])
            if t["tagline"]:
                parts.append(t["tagline"])
            if t["overview"]:
                parts.append(t["overview"])
            if t["genres"]:
                parts.append(f"Genres: {t['genres']}")

            kws = kw_map.get(tc)
            if kws:
                parts.append(f"Keywords: {kws}")

            cast = cast_map.get(tc)
            if cast:
                parts.append(f"Cast: {', '.join(cast)}")

            dirs = dir_map.get(tc)
            if dirs:
                parts.append(f"Director: {', '.join(dirs)}")

            writers = writer_map.get(tc)
            if writers:
                parts.append(f"Writer: {', '.join(writers[:3])}")

            if t["startYear"]:
                parts.append(f"Year: {t['startYear']}")

            if t["collection_name"]:
                parts.append(f"Collection: {t['collection_name']}")

            if t["origin_country"]:
                try:
                    cc = json.loads(t["origin_country"])
                    if cc:
                        parts.append(f"Country: {', '.join(cc)}")
                except (json.JSONDecodeError, TypeError):
                    pass

            cleaned = [p.rstrip(".").strip() for p in parts if p]
            texts.append(". ".join(cleaned) + "." if cleaned else "")
            tconsts.append(tc)

        # ── Encode in batches ──

        log.info("Building search index: encoding %d texts…", len(texts))
        embeddings = model.encode(
            texts, batch_size=64, show_progress_bar=True,
            normalize_embeddings=True,
        )

        # ── Store ──

        conn.execute("DELETE FROM movie_search_index")
        for i, tc in enumerate(tconsts):
            vec_bytes = embeddings[i].astype(np.float32).tobytes()
            conn.execute(
                "INSERT INTO movie_search_index (tconst, search_text, search_embedding) "
                "VALUES (?, ?, ?)",
                (tc, texts[i], vec_bytes),
            )
        conn.commit()

    log.info("Search index built: %d movies indexed.", len(tconsts))
    return {
        "status": "ok",
        "indexed": len(tconsts),
        "message": f"Search index built for {len(tconsts):,} movies",
    }


# ─────────────────────────────────────────────────────────
# Person Detail
# ─────────────────────────────────────────────────────────

@app.get("/api/person/{nconst}")
def get_person(nconst: str) -> dict:
    """Get a single person's details, including enrichment if available."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM persons WHERE nconst = ?", (nconst,)
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Person not found")

        enrichment = _get_person_enrichment(conn, nconst)
        person_deaths = _get_person_deaths(conn, nconst)
        death_categories = _get_person_death_categories(conn, nconst)
        citizenship = _get_person_citizenship(conn, nconst)
        wd_death_details = _get_person_death_details(conn, nconst)
        relations = _get_person_relations(conn, nconst)
        occupations = _get_person_occupations(conn, nconst)
        person_awards = _get_person_awards(conn, nconst)

    result = {
        "nconst": row["nconst"],
        "name": row["primaryName"],
        "birthYear": row["birthYear"],
        "deathYear": row["deathYear"],
        "professions": row["primaryProfession"].split(",") if row["primaryProfession"] else [],
    }
    if enrichment:
        result["enrichment"] = enrichment
    if person_deaths:
        result["deaths"] = person_deaths
    if citizenship:
        result["citizenship"] = citizenship
    if wd_death_details:
        result["deathDetails"] = wd_death_details
    if relations:
        result["relations"] = relations
    if occupations:
        result["occupations"] = occupations
    if person_awards:
        result["awards"] = person_awards
    if death_categories:
        result["deathCategories"] = death_categories
    return result


# ─────────────────────────────────────────────────────────
# Person Filmography
# ─────────────────────────────────────────────────────────

@app.get("/api/person/{nconst}/filmography")
def get_filmography(
    nconst: str,
    genres: str | None = None,
    yearFrom: int | None = None,
    yearTo: int | None = None,
    titleType: str | None = None,
    excludeTypes: str | None = "tvEpisode,tvSeries,tvSpecial",
    excludeGenres: str | None = "Documentary",
    watchedOnly: bool | None = None,
    sortBy: str | None = "year",
    sortOrder: str | None = "asc",
) -> dict:
    """Full effective filmography for a person (IMDb canonical + non-shadowed
    supplemental credits, plus crew), with filters.

    Read-only (Part 2 Repair R3-1): this endpoint used to silently trigger
    complete_person_filmography() on first visit for any enriched-but-not-
    yet-completed person, writing TMDB-derived rows directly into the
    IMDb-canonical `principals` table as a GET side effect — confirmed
    live to have produced 203 such rows across 11 people. Filmography
    completion is now exclusively an explicit action via
    POST /api/enrich/person/{nconst}; this endpoint only reads.
    """
    with get_db() as conn:
        # ── From effective_principals (IMDb canonical + supplemental,
        #    canonical wins on (tconst,nconst,category) overlap) ──
        principals = conn.execute("""
            SELECT p.tconst, p.category, p.characters, p.credit_source,
                   t.primaryTitle, t.originalTitle, t.titleType,
                   t.startYear, t.runtimeMinutes, t.genres, t.isWatched,
                   r.averageRating, r.numVotes
            FROM effective_principals p
            JOIN titles t ON p.tconst = t.tconst
            LEFT JOIN ratings r ON t.tconst = r.tconst
            WHERE p.nconst = ? AND t.isAdult = 0
        """, (nconst,)).fetchall()

        # ── From crew (directors, writers) ──
        crew_rows = conn.execute("""
            SELECT cr.tconst, cr.role,
                   t.primaryTitle, t.originalTitle, t.titleType,
                   t.startYear, t.runtimeMinutes, t.genres, t.isWatched,
                   r.averageRating, r.numVotes
            FROM crew cr
            JOIN titles t ON cr.tconst = t.tconst
            LEFT JOIN ratings r ON t.tconst = r.tconst
            WHERE cr.nconst = ? AND t.isAdult = 0
        """, (nconst,)).fetchall()

        # Store rows for later processing (conn closes after this block)
        principal_data = [dict(r) for r in principals]
        crew_data = [dict(r) for r in crew_rows]

    # Merge into a dict keyed by tconst
    films = {}
    for row in principal_data:
        tc = row["tconst"]
        if tc not in films:
            films[tc] = {
                "tconst": tc,
                "primaryTitle": row["primaryTitle"],
                "originalTitle": row["originalTitle"],
                "titleType": row["titleType"],
                "startYear": row["startYear"],
                "runtimeMinutes": row["runtimeMinutes"],
                "genres": _split_genres(row["genres"]),
                "isWatched": bool(row["isWatched"]),
                "averageRating": row["averageRating"],
                "numVotes": row["numVotes"],
                "roles": [],
            }
        films[tc]["roles"].append({
            "category": row["category"],
            "characters": row["characters"],
        })

    # Deduplicate roles within each film (same person can have
    # multiple principal entries for one title, e.g. actor + actor
    # with different character lists).
    for tc in films:
        seen = {}
        deduped = []
        for r in films[tc]["roles"]:
            key = r["category"]
            if key not in seen:
                seen[key] = r
                deduped.append(r)
            else:
                # Merge character info (keep the one that has characters)
                existing = seen[key]
                if r["characters"] and (not existing["characters"] or existing["characters"] == "\\N"):
                    existing["characters"] = r["characters"]
        films[tc]["roles"] = deduped

    for row in crew_data:
        tc = row["tconst"]
        if tc not in films:
            films[tc] = {
                "tconst": tc,
                "primaryTitle": row["primaryTitle"],
                "originalTitle": row["originalTitle"],
                "titleType": row["titleType"],
                "startYear": row["startYear"],
                "runtimeMinutes": row["runtimeMinutes"],
                "genres": _split_genres(row["genres"]),
                "isWatched": bool(row["isWatched"]),
                "averageRating": row["averageRating"],
                "numVotes": row["numVotes"],
                "roles": [],
            }
        # Avoid duplicate roles (same category may appear in both principals & crew)
        existing_cats = {r["category"] for r in films[tc]["roles"]}
        if row["role"] not in existing_cats:
            films[tc]["roles"].append({"category": row["role"], "characters": None})

    # Filter + sort
    film_list = _apply_filters(
        list(films.values()),
        genres=genres, yearFrom=yearFrom, yearTo=yearTo,
        titleType=titleType, excludeTypes=excludeTypes,
        excludeGenres=excludeGenres,
        watchedOnly=watchedOnly,
    )

    sort_key = {
        "year":   lambda f: (f["startYear"] or 0),
        "title":  lambda f: (f["primaryTitle"] or "").lower(),
        "rating": lambda f: (f["averageRating"] or 0),
    }.get(sortBy, lambda f: (f["startYear"] or 0))
    film_list.sort(key=sort_key, reverse=(sortOrder == "desc"))

    # Attach poster URLs for enriched titles
    with get_db() as conn:
        _attach_poster_urls(conn, film_list)

    return {**_completion_stats(film_list), "films": film_list}


# ─────────────────────────────────────────────────────────
# Multi-Person Intersection
# ─────────────────────────────────────────────────────────

@app.get("/api/intersection")
def get_intersection(
    nconsts: str = Query(..., description="Comma-separated nconst IDs"),
    genres: str | None = None,
    yearFrom: int | None = None,
    yearTo: int | None = None,
    titleType: str | None = None,
    excludeTypes: str | None = "tvEpisode,tvSeries,tvSpecial",
    excludeGenres: str | None = "Documentary",
    watchedOnly: bool | None = None,
    sortBy: str | None = "year",
    sortOrder: str | None = "asc",
) -> dict:
    """Find films that ALL specified persons have worked on together."""
    nconst_list = [n.strip() for n in nconsts.split(",") if n.strip()]
    if len(nconst_list) < 2:
        raise HTTPException(status_code=400, detail="Provide at least 2 nconst IDs")

    with get_db() as conn:
        person_names = {}
        person_films = {}

        for nc in nconst_list:
            prow = conn.execute(
                "SELECT primaryName FROM persons WHERE nconst = ?", (nc,)
            ).fetchone()
            person_names[nc] = prow["primaryName"] if prow else nc

            rows = conn.execute("""
                SELECT DISTINCT tconst FROM effective_principals WHERE nconst = ?
                UNION
                SELECT DISTINCT tconst FROM crew WHERE nconst = ?
            """, (nc, nc)).fetchall()
            person_films[nc] = {r["tconst"] for r in rows}

        common = set.intersection(*person_films.values()) if person_films else set()

        films = []
        for tc in common:
            row = conn.execute("""
                SELECT t.*, r.averageRating, r.numVotes
                FROM titles t LEFT JOIN ratings r ON t.tconst = r.tconst
                WHERE t.tconst = ? AND t.isAdult = 0
            """, (tc,)).fetchone()
            if not row:
                continue

            roles_by_person = {}
            for nc in nconst_list:
                roles = [
                    {"category": r["category"], "characters": r["characters"]}
                    for r in conn.execute(
                        "SELECT category, characters FROM effective_principals WHERE tconst = ? AND nconst = ?",
                        (tc, nc),
                    ).fetchall()
                ]
                roles += [
                    {"category": r["role"], "characters": None}
                    for r in conn.execute(
                        "SELECT role FROM crew WHERE tconst = ? AND nconst = ?",
                        (tc, nc),
                    ).fetchall()
                ]
                roles_by_person[nc] = roles

            films.append({
                "tconst": row["tconst"],
                "primaryTitle": row["primaryTitle"],
                "originalTitle": row["originalTitle"],
                "titleType": row["titleType"],
                "startYear": row["startYear"],
                "runtimeMinutes": row["runtimeMinutes"],
                "genres": _split_genres(row["genres"]),
                "isWatched": bool(row["isWatched"]),
                "averageRating": row["averageRating"],
                "numVotes": row["numVotes"],
                "rolesByPerson": roles_by_person,
            })

    films = _apply_filters(
        films, genres=genres, yearFrom=yearFrom, yearTo=yearTo,
        titleType=titleType, excludeTypes=excludeTypes,
        excludeGenres=excludeGenres,
        watchedOnly=watchedOnly,
    )
    sort_key = {
        "year":   lambda f: (f["startYear"] or 0),
        "title":  lambda f: (f["primaryTitle"] or "").lower(),
        "rating": lambda f: (f["averageRating"] or 0),
    }.get(sortBy, lambda f: (f["startYear"] or 0))
    films.sort(key=sort_key, reverse=(sortOrder == "desc"))

    # Attach poster URLs for enriched titles
    with get_db() as conn:
        _attach_poster_urls(conn, films)

    return {"persons": person_names, **_completion_stats(films), "films": films}


# ─────────────────────────────────────────────────────────
# Title Details
# ─────────────────────────────────────────────────────────

@app.get("/api/title/{tconst}")
def get_title(tconst: str) -> dict:
    """Full title details including enrichment, triggers, keywords, and images."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT t.*, r.averageRating, r.numVotes
            FROM titles t LEFT JOIN ratings r ON t.tconst = r.tconst
            WHERE t.tconst = ?
        """, (tconst,)).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Title not found")

        akas = [
            {
                "title": a["title"],
                "region": a["region"],
                "language": a["language"],
                "types": a["types"],
                "isOriginalTitle": bool(a["isOriginalTitle"]) if a["isOriginalTitle"] is not None else None,
            }
            for a in conn.execute(
                "SELECT title, region, language, types, isOriginalTitle FROM title_akas WHERE titleId = ? ORDER BY ordering",
                (tconst,),
            ).fetchall()
        ]

        # Canonical (IMDb) rows first in their real ordering; supplemental
        # rows afterward, ordered by the source's own billing order when
        # available (never pretended to be IMDb ordering — see
        # effective_principals' view definition), then source_credit_id.
        # Recovered legacy rows (origin='legacy_principals_recovery', the
        # 203-row repair) deliberately have BOTH source_order AND
        # source_credit_id NULL — TMDB's credit_id was never captured by
        # the old writer — so those two columns alone can still tie for
        # multiple such rows on one title. nconst/category/job/characters
        # are added as a final source-independent semantic fallback: once
        # two rows tie all the way down to identical observable payload,
        # any remaining physical-order difference is unobservable to the
        # user anyway. All of these columns are already exposed by the
        # live v6 view, so this needs no schema/view change (v6 is
        # frozen: production already applied that exact definition).
        cast = [
            {
                "nconst": p["nconst"],
                "name": p["primaryName"],
                "category": p["category"],
                "characters": p["characters"],
                "creditSource": p["credit_source"],
            }
            for p in conn.execute("""
                SELECT p.nconst, p.category, p.characters, p.ordering,
                       p.credit_source, p.source_order, p.source_credit_id,
                       n.primaryName
                FROM effective_principals p JOIN persons n ON p.nconst = n.nconst
                WHERE p.tconst = ?
                ORDER BY CASE WHEN p.credit_source = 'imdb' THEN 0 ELSE 1 END,
                         p.ordering,
                         p.source_order IS NULL, p.source_order,
                         p.source_credit_id,
                         p.nconst, p.category,
                         COALESCE(p.job, ''), COALESCE(p.characters, '')
            """, (tconst,)).fetchall()
        ]

        # Enrichment data
        enrichment = _get_title_enrichment(conn, tconst)
        triggers = _get_title_triggers(conn, tconst)
        keywords = _get_title_keywords(conn, tconst)
        images = _get_title_images(conn, tconst)
        deaths = _get_title_deaths(conn, tconst)
        review_scores = _get_title_review_scores(conn, tconst)
        awards = _get_title_awards(conn, tconst)
        wikidata_genres = _get_title_wikidata_genres(conn, tconst)
        recommendations = _get_title_recommendations(conn, tconst)

        # Load profile photos for cast members (if enriched)
        cast_nconsts = [c["nconst"] for c in cast]
        if cast_nconsts:
            placeholders = ",".join("?" * len(cast_nconsts))
            photo_rows = conn.execute(
                f"SELECT nconst, profile_path FROM person_enrichment WHERE nconst IN ({placeholders})",
                cast_nconsts,
            ).fetchall()
            photo_map = {r["nconst"]: r["profile_path"] for r in photo_rows}
            for c in cast:
                pp = photo_map.get(c["nconst"])
                c["profileUrl"] = f"{TMDB_IMAGE_BASE}w92{pp}" if pp else None

        from pipeline.genre_facets import get_effective_genres
        effective_genres = get_effective_genres(conn, tconst)

    result = {
        "tconst": row["tconst"],
        "primaryTitle": row["primaryTitle"],
        "originalTitle": row["originalTitle"],
        "titleType": row["titleType"],
        "startYear": row["startYear"],
        "runtimeMinutes": row["runtimeMinutes"],
        # Normal product-facing genres = effective normalized facets
        # (IMDb + TMDB + mapped Wikidata); titles.genres itself is raw
        # IMDb-only canonical storage, exposed separately below for
        # provenance/deep-data use (Part 2 Repair R3-2B).
        "genres": effective_genres,
        "imdbGenres": _split_genres(row["genres"]),
        "isWatched": bool(row["isWatched"]),
        "averageRating": row["averageRating"],
        "numVotes": row["numVotes"],
        "alternativeTitles": akas,
        "cast": cast,
    }

    if enrichment:
        result["enrichment"] = enrichment
    if triggers:
        result["triggers"] = triggers
    if keywords:
        result["keywords"] = keywords
    if images and any(images.values()):
        result["images"] = images
    if deaths:
        result["deaths"] = deaths
    if review_scores:
        result["reviewScores"] = review_scores
    if awards:
        result["awards"] = awards
    if wikidata_genres:
        result["wikidataGenres"] = wikidata_genres
    if recommendations:
        result["recommendations"] = recommendations

    return result


# ─────────────────────────────────────────────────────────
# On-Demand Enrichment
# ─────────────────────────────────────────────────────────

@app.post("/api/enrich/title/{tconst}")
def enrich_title_endpoint(tconst: str) -> dict:
    """Trigger on-demand enrichment for a title (fetches TMDB + DDD)."""
    from pipeline.enrich import enrich_title as do_enrich_title
    from pipeline.enrich import ensure_schema

    with get_db() as conn:
        row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Title not found")

        ensure_schema(conn)
        result = do_enrich_title(conn, tconst, force=False)

    if result:
        return {"message": "Enriched", "tconst": tconst}
    return {"message": "Enrichment failed", "tconst": tconst}


@app.post("/api/enrich/person/{nconst}")
def enrich_person_endpoint(nconst: str) -> dict:
    """Trigger on-demand enrichment for a person (fetches TMDB + completes
    filmography). This is now the ONLY path that can write supplemental
    filmography credits — GET /api/person/{nconst}/filmography is read-only
    (Part 2 Repair R3-1).

    `filmography_completed`'s honest meaning after this change: "the
    explicit TMDB filmography-completion step has run to completion at
    least once for this person" — not a guarantee TMDB's own data (or
    this person's real filmography) will never grow further; it can go
    stale the moment TMDB adds something new, with nothing here detecting
    that.
    """
    from pipeline.enrich import complete_person_filmography, ensure_schema
    from pipeline.enrich import enrich_person as do_enrich_person

    with get_db() as conn:
        row = conn.execute("SELECT nconst FROM persons WHERE nconst = ?", (nconst,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Person not found")

        ensure_schema(conn)
        result = do_enrich_person(conn, nconst, force=False)  # commits its own writes

        # Supplemental-credit writes + the filmography_completed flag are
        # one coherent transaction: complete_person_filmography() no
        # longer commits internally, so either both land or neither does
        # — no partial state where credits were recorded but the flag
        # wasn't updated (or vice versa).
        added = 0
        if result:
            try:
                added = complete_person_filmography(conn, nconst)
                conn.execute(
                    "UPDATE person_enrichment SET filmography_completed = 1 WHERE nconst = ?",
                    (nconst,),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    if result:
        return {"message": "Enriched", "nconst": nconst, "filmographyAdded": added}
    return {"message": "Enrichment failed", "nconst": nconst}


@app.post("/api/enrich/cinemorgue/title/{tconst}")
def enrich_cinemorgue_title_endpoint(tconst: str, force: bool = False) -> dict:
    """On-demand Cinemorgue enrichment for a title (scrapes character deaths).

    force=True re-scrapes even if this page was already scraped before —
    used by the title page's "Refresh" button, since the wiki page may
    have been edited since our last visit.
    """
    from pipeline.cinemorgue import enrich_title_deaths
    from pipeline.cinemorgue import ensure_schema as cm_schema

    with get_db() as conn:
        row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Title not found")

        cm_schema(conn)
        count = enrich_title_deaths(conn, tconst, force=force)

    return {"message": f"Found {count} character deaths", "tconst": tconst, "deathCount": count}


@app.post("/api/enrich/cinemorgue/person/{nconst}")
def enrich_cinemorgue_person_endpoint(nconst: str, force: bool = False) -> dict:
    """On-demand Cinemorgue enrichment for a person (scrapes death filmography).

    force=True re-scrapes even if this page was already scraped before —
    used by the person page's "Refresh" button.
    """
    from pipeline.cinemorgue import enrich_person_deaths
    from pipeline.cinemorgue import ensure_schema as cm_schema

    with get_db() as conn:
        row = conn.execute("SELECT nconst FROM persons WHERE nconst = ?", (nconst,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Person not found")

        cm_schema(conn)
        count = enrich_person_deaths(conn, nconst, force=force)

    return {"message": f"Found {count} death entries", "nconst": nconst, "deathCount": count}


# ─────────────────────────────────────────────────────────
# Browse by Keyword / Trigger
# ─────────────────────────────────────────────────────────

def _browse_titles(conn, tconsts: list[str], *, limit: int = 200) -> list[dict]:
    """Given a list of tconsts, return enriched title dicts for FilmCard."""
    if not tconsts:
        return []
    placeholders = ",".join("?" * len(tconsts))
    rows = conn.execute(
        f"""SELECT t.tconst, t.primaryTitle, t.originalTitle, t.titleType,
                   t.startYear, t.runtimeMinutes, t.genres, t.isWatched,
                   r.averageRating, r.numVotes
            FROM titles t
            LEFT JOIN ratings r ON t.tconst = r.tconst
            WHERE t.tconst IN ({placeholders}) AND t.isAdult = 0
            ORDER BY r.numVotes DESC NULLS LAST
            LIMIT ?""",
        tconsts + [limit],
    ).fetchall()
    films = []
    for row in rows:
        films.append({
            "tconst": row["tconst"],
            "primaryTitle": row["primaryTitle"],
            "originalTitle": row["originalTitle"],
            "titleType": row["titleType"],
            "startYear": row["startYear"],
            "runtimeMinutes": row["runtimeMinutes"],
            "genres": _split_genres(row["genres"]),
            "isWatched": bool(row["isWatched"]),
            "averageRating": row["averageRating"],
            "numVotes": row["numVotes"],
            "roles": [],
        })
    _attach_poster_urls(conn, films)
    return films


# ─────────────────────────────────────────────────────────
# Recommendations
# ─────────────────────────────────────────────────────────

# get_personalised_recommendations recomputes all 6 home-page sections
# from scratch on every call — measured 2.5-7s even after the ORDER BY
# RANDOM() fix (see recommender.py), dominated by BLOB feature reads for
# up to 3000 candidates per section. The anchor titles for several
# sections are picked with np.random.choice/randint, so every load was
# already reshuffling — a long cache would flatten that into identical
# repeat views, which defeats the point. Kept deliberately short: just
# enough to make rapid back-and-forth navigation (e.g. home -> title ->
# back) feel instant, while a genuine revisit a bit later still re-rolls
# and feels fresh. Keyed by (n, preset); invalidated eagerly by the
# watch-toggle endpoints below rather than relying on the TTL alone, so a
# freshly-marked-watched title is reflected immediately.
RECS_CACHE_TTL_SECONDS = 45
_recs_cache: dict[tuple[int, str], tuple[dict, float]] = {}


def _invalidate_recs_cache() -> None:
    _recs_cache.clear()


@app.get("/api/title/{tconst}/similar")
def title_similar(
    tconst: str,
    request: Request,
    n: int = Query(12, ge=1, le=50),
    preset: str = Query("default"),
) -> dict:
    """Find similar titles based on ML feature vectors.

    Returns up to `n` similar unwatched titles with similarity
    scores and human-readable match reasons.
    Accepts optional w_<scorer>=<float> query params for custom weights.
    """
    # Collect custom weights from w_* query params
    custom_weights = {}
    for key, val in request.query_params.items():
        if key.startswith("w_"):
            scorer_name = key[2:]
            try:
                custom_weights[scorer_name] = float(val) / 100.0
            except ValueError:
                pass
    custom_weights = custom_weights or None

    with get_db() as conn:
        # Verify the title exists
        row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not row:
            raise HTTPException(404, f"Title {tconst} not found.")

        try:
            results = get_similar(
                conn, tconst, n=n, preset=preset, custom_weights=custom_weights,
            )
        except Exception:
            log.exception("Error computing similar titles for %s", tconst)
            raise HTTPException(500, "Failed to compute similar titles.") from None

    return {"tconst": tconst, "similar": results, "preset": preset}


@app.get("/api/recommendations")
def recommendations(
    n: int = Query(30, ge=1, le=100),
    preset: str = Query("default"),
) -> dict:
    """Personalised recommendation sections.

    Returns themed sections: "Because you watched…",
    "Directors you might like", "Hidden gems",
    "Expand your horizons", "Same vibe", "Award winners".

    Cached for RECS_CACHE_TTL_SECONDS per (n, preset) — see the comment
    above _recs_cache for why.
    """
    cache_key = (n, preset)
    cached = _recs_cache.get(cache_key)
    if cached is not None:
        result, cached_at = cached
        if time.time() - cached_at < RECS_CACHE_TTL_SECONDS:
            return result

    with get_db() as conn:
        try:
            result = get_personalised_recommendations(conn, n=n, preset=preset)
        except Exception:
            log.exception("Error computing recommendations")
            raise HTTPException(500, "Failed to compute recommendations.") from None

    _recs_cache[cache_key] = (result, time.time())
    return result


@app.get("/api/presets")
def get_presets() -> dict:
    """Return all recommendation presets with descriptions and weights."""
    return list_presets()


# ─────────────────────────────────────────────────────────
# Discover / Search Engine
# ─────────────────────────────────────────────────────────

@app.get("/api/discover")
def discover(
    genres: str | None = None,
    keywords: str | None = None,
    persons: str | None = None,
    yearFrom: int | None = None,
    yearTo: int | None = None,
    ratingMin: float | None = None,
    votesMin: int | None = None,
    titleType: str | None = "movie",
    watchedOnly: bool | None = None,
    excludeGenres: str | None = "Documentary",
    sortBy: str | None = "rating",
    sortOrder: str | None = "desc",
    language: str | None = None,
    hasAwards: bool | None = None,
    qualityMin: float | None = None,
    mood: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    """Search/discover movies by genre, keywords, people, years, rating, etc.

    Parameters:
        genres: comma-separated genre names (AND logic)
        keywords: comma-separated keyword search terms
        persons: comma-separated nconst IDs (all must appear in the title)
        yearFrom/yearTo: year range
        ratingMin: minimum average rating
        votesMin: minimum number of votes
        titleType: movie, tvMovie, short, etc.
        watchedOnly: null=all, true=watched, false=unwatched
        excludeGenres: comma-separated genres to exclude
        sortBy: rating, year, title, votes
        sortOrder: asc, desc
    """
    with get_db() as conn:
        # Build query dynamically
        conditions = ["t.isAdult = 0"]
        params = []

        # Title type filter
        if titleType:
            types = [tt.strip() for tt in titleType.split(",")]
            placeholders = ",".join("?" * len(types))
            conditions.append(f"t.titleType IN ({placeholders})")
            params.extend(types)

        # Year range
        if yearFrom:
            conditions.append("t.startYear >= ?")
            params.append(yearFrom)
        if yearTo:
            conditions.append("t.startYear <= ?")
            params.append(yearTo)

        # Rating filter
        if ratingMin:
            conditions.append("r.averageRating >= ?")
            params.append(ratingMin)

        # Votes filter
        if votesMin:
            conditions.append("r.numVotes >= ?")
            params.append(votesMin)

        # Watched filter
        if watchedOnly is True:
            conditions.append("t.isWatched = 1")
        elif watchedOnly is False:
            conditions.append("t.isWatched = 0")

        # Genre filter (AND logic: all specified genres must be present).
        # Uses the normalized title_genres table (indexed on genre) rather
        # than `t.genres LIKE '%X%'`: a leading-wildcard LIKE can't use an
        # index (full string-scan over every candidate row — confirmed
        # live at ~0.7s baseline, spiking under write contention) and is
        # also substring-unsafe (LIKE '%Music%' incorrectly matched titles
        # tagged only "Musical", never "Music" — confirmed live on "Carmen").
        if genres:
            for genre in genres.split(","):
                genre = genre.strip()
                conditions.append(
                    "EXISTS (SELECT 1 FROM title_genres tg WHERE tg.tconst = t.tconst AND tg.genre = ?)"
                )
                params.append(genre)

        # Exclude genres
        if excludeGenres:
            for genre in excludeGenres.split(","):
                genre = genre.strip()
                conditions.append(
                    "NOT EXISTS (SELECT 1 FROM title_genres tg WHERE tg.tconst = t.tconst AND tg.genre = ?)"
                )
                params.append(genre)

        # Language filter
        enrichment_join = ""
        if language or qualityMin:
            enrichment_join = " LEFT JOIN title_enrichment te ON t.tconst = te.tconst"
            if language:
                conditions.append("te.original_language = ?")
                params.append(language.strip().lower())
            if qualityMin:
                conditions.append("COALESCE(te.composite_rating, 0) >= ?")
                params.append(qualityMin)

        # Has awards filter
        awards_join = ""
        if hasAwards:
            awards_join = " JOIN title_awards ta ON t.tconst = ta.tconst AND ta.result = 'win'"

        # Person filter: all specified persons must be in the title
        person_join = ""
        person_params = []
        if persons:
            person_list = [p.strip() for p in persons.split(",") if p.strip()]
            for i, nconst in enumerate(person_list):
                alias = f"pr{i}"
                person_join += f" JOIN effective_principals {alias} ON t.tconst = {alias}.tconst AND {alias}.nconst = ?"
                person_params.append(nconst)

        # Keyword filter
        keyword_join = ""
        kw_params = []
        if keywords:
            kw_terms = [k.strip().lower() for k in keywords.split(",") if k.strip()]
            for i, kw in enumerate(kw_terms):
                alias = f"kw{i}"
                keyword_join += f" JOIN title_keywords {alias} ON t.tconst = {alias}.tconst AND LOWER({alias}.keyword) LIKE ?"
                kw_params.append(f"%{kw}%")

        # Mood filter: match titles with keywords from the mood group
        mood_join = ""
        mood_params = []
        if mood and mood in MOOD_KEYWORD_GROUPS:
            mood_keywords = MOOD_KEYWORD_GROUPS[mood]
            mood_placeholders = ",".join("?" * len(mood_keywords))
            mood_join = (
                f" JOIN title_keywords mk ON t.tconst = mk.tconst"
                f" AND LOWER(mk.keyword) IN ({mood_placeholders})"
            )
            mood_params = [kw.lower() for kw in mood_keywords]

        where_clause = " AND ".join(conditions)

        sort_col = {
            "rating": "r.averageRating",
            "year": "t.startYear",
            "title": "t.primaryTitle",
            "votes": "r.numVotes",
        }.get(sortBy, "r.averageRating")
        order = "DESC" if sortOrder == "desc" else "ASC"

        sql = f"""
            SELECT DISTINCT t.tconst, t.primaryTitle, t.originalTitle, t.titleType,
                   t.startYear, t.runtimeMinutes, t.genres, t.isWatched,
                   r.averageRating, r.numVotes
            FROM titles t
            LEFT JOIN ratings r ON t.tconst = r.tconst
            {enrichment_join}
            {awards_join}
            {keyword_join}
            {mood_join}
            {person_join}
            WHERE {where_clause}
            ORDER BY {sort_col} {order} NULLS LAST
            LIMIT ?
        """
        # Params order: keyword JOINs → mood JOINs → person JOINs → WHERE conditions → LIMIT
        all_params = kw_params + mood_params + person_params + params + [limit]

        rows = conn.execute(sql, all_params).fetchall()

        films = []
        for row in rows:
            films.append({
                "tconst": row["tconst"],
                "primaryTitle": row["primaryTitle"],
                "originalTitle": row["originalTitle"],
                "titleType": row["titleType"],
                "startYear": row["startYear"],
                "runtimeMinutes": row["runtimeMinutes"],
                "genres": _split_genres(row["genres"]),
                "isWatched": bool(row["isWatched"]),
                "averageRating": row["averageRating"],
                "numVotes": row["numVotes"],
            })

        _attach_poster_urls(conn, films)

    return {
        "total": len(films),
        "films": films,
    }


@app.get("/api/keywords/search")
def search_keywords(q: str = Query(..., min_length=2)) -> list[dict]:
    """Search for keywords by name (autocomplete)."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT keyword_id, keyword, COUNT(*) as title_count
               FROM title_keywords
               WHERE LOWER(keyword) LIKE ?
               GROUP BY keyword_id, keyword
               ORDER BY title_count DESC
               LIMIT 20""",
            (f"%{q.lower()}%",),
        ).fetchall()

    return [
        {"keywordId": r["keyword_id"], "keyword": r["keyword"], "titleCount": r["title_count"]}
        for r in rows
    ]


@app.get("/api/browse/keyword/{keyword_id}")
def browse_keyword(keyword_id: int, limit: int = 200):
    """Find all titles sharing a given TMDB keyword."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT tconst, keyword FROM title_keywords WHERE keyword_id = ?",
            (keyword_id,),
        ).fetchall()
        if not rows:
            return {"keyword": None, "total": 0, "films": []}
        keyword_name = rows[0]["keyword"]
        tconsts = [r["tconst"] for r in rows]
        films = _browse_titles(conn, tconsts, limit=limit)
    return {
        "keyword": keyword_name,
        "keywordId": keyword_id,
        "total": len(tconsts),
        "films": films,
    }


@app.get("/api/browse/trigger/{slug}")
def browse_trigger(slug: str, limit: int = 200):
    """Find all titles where a given trigger is flagged YES."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT tconst, topic_name, category
               FROM title_triggers
               WHERE slug = ? AND result = 'yes'""",
            (slug,),
        ).fetchall()
        if not rows:
            return {"trigger": None, "total": 0, "films": []}
        topic_name = rows[0]["topic_name"]
        category = rows[0]["category"]
        tconsts = [r["tconst"] for r in rows]
        films = _browse_titles(conn, tconsts, limit=limit)
    return {
        "trigger": topic_name,
        "slug": slug,
        "category": category,
        "total": len(tconsts),
        "films": films,
    }


# ─────────────────────────────────────────────────────────
# Stats
# ─────────────────────────────────────────────────────────

@app.get("/api/stats")
def get_stats() -> dict:
    """Global user statistics."""
    with get_db() as conn:
        total_watched  = conn.execute("SELECT COUNT(*) AS n FROM titles WHERE isWatched = 1").fetchone()["n"]
        total_movies   = conn.execute("SELECT COUNT(*) AS n FROM titles WHERE titleType = 'movie'").fetchone()["n"]
        watched_movies = conn.execute("SELECT COUNT(*) AS n FROM titles WHERE titleType = 'movie' AND isWatched = 1").fetchone()["n"]

    return {
        "totalWatched": total_watched,
        "totalMovies": total_movies,
        "watchedMovies": watched_movies,
    }


# ─────────────────────────────────────────────────────────
# Genres
# ─────────────────────────────────────────────────────────

@app.get("/api/genres")
def get_genres() -> dict:
    """List all distinct effective (product-facing) genre values —
    feeds Discover's genre filter, so this must reflect the same
    vocabulary that filter can actually match on: title_genres, not a
    live re-scan of titles.genres (which is IMDb-only canonical storage
    as of Part 2 Repair R3-2B, and would otherwise silently drop every
    TMDB/Wikidata-derived genre from the filter's own option list)."""
    with get_db() as conn:
        rows = conn.execute("SELECT DISTINCT genre FROM title_genres").fetchall()
    return {"genres": sorted(row["genre"] for row in rows)}


# ─────────────────────────────────────────────────────────
# Watched-state CSV mirror
#
# Architecture (Part 2 Repair R2): SQLite titles.isWatched is the sole
# runtime authority for watched state. data/user_ratings.csv is a
# synchronized interoperability/backup mirror, kept convergent with the
# DB by *reconciliation* (see watched_csv.sync_watched_csv_from_db) —
# never by replaying "add/remove this one row" as an independent second
# mutation. A CSV sync failure never undoes or vetoes a successful DB
# watched-state commit; it is reported alongside a still-successful
# response so the caller/UI can know the mirror needs attention.
# ─────────────────────────────────────────────────────────

def _sync_csv_mirror_or_warn() -> tuple[bool, str | None]:
    """Best-effort CSV mirror reconciliation after a DB watched-state
    commit. Never raises — the DB mutation has already succeeded and
    committed by the time this runs, and a mirror problem must not turn
    that into an API failure."""
    with get_db() as conn:
        try:
            sync_watched_csv_from_db(conn, USER_CSV_PATH)
            return True, None
        except MalformedCsvError as e:
            log.warning("CSV mirror sync skipped (malformed mirror): %s", e)
            return False, str(e)
        except Exception as e:  # noqa: BLE001 — deliberately broad: mirror sync must never surface as an API failure
            log.warning("CSV mirror sync failed: %s", e)
            return False, "Watched state was saved, but the CSV mirror could not be synchronized."


@app.get("/api/watched/csv-status")
def watched_csv_status():
    """Read-only comparison of DB watched state vs the CSV mirror. Never
    mutates either side."""
    with get_db() as conn:
        return get_csv_status(conn, USER_CSV_PATH)


@app.post("/api/watched/csv-sync")
def watched_csv_sync():
    """Explicitly reconcile the CSV mirror to match the current
    authoritative DB watched state (DB -> CSV only; never touches
    isWatched). This is how a csvMirrorSynced=false warning from a prior
    watched-state mutation is repaired."""
    with get_db() as conn:
        before = get_csv_status(conn, USER_CSV_PATH)
        try:
            result = sync_watched_csv_from_db(conn, USER_CSV_PATH)
        except MalformedCsvError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        after = get_csv_status(conn, USER_CSV_PATH)

    return {
        **result,
        "before": {"dbCount": before["dbCount"], "csvCount": before.get("csvCount")},
        "after": {"dbCount": after["dbCount"], "csvCount": after.get("csvCount")},
        "inSync": after["inSync"],
    }


@app.post("/api/watched/import/preview")
def watched_import_preview():
    """Read-only: what a CSV -> DB import/restore WOULD change. Never
    mutates DB or CSV. Use the returned fingerprints with
    /api/watched/import/apply."""
    with get_db() as conn:
        try:
            return preview_import(conn, USER_CSV_PATH)
        except MissingCsvError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except MalformedCsvError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e


class ImportApplyRequest(BaseModel):
    confirm: bool
    csvFingerprint: str
    dbWatchedFingerprint: str


@app.post("/api/watched/import/apply")
def watched_import_apply(body: ImportApplyRequest):
    """Apply a previously previewed CSV -> DB watched-state import.
    Requires confirm=true and the exact fingerprints /import/preview just
    returned; re-verifies both against current state and rejects a stale
    preview (409) rather than applying outdated assumptions. Blocks (422)
    if the CSV references any tconst absent from the canonical titles
    table, rather than silently discarding it."""
    with get_db() as conn:
        try:
            return apply_import(
                conn, USER_CSV_PATH,
                confirm=body.confirm,
                csv_fingerprint=body.csvFingerprint,
                db_watched_fingerprint=body.dbWatchedFingerprint,
            )
        except MissingCsvError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except MalformedCsvError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except UnknownTconstsError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except ImportConflictError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/api/reload")
def reload_user_csv():
    """Deprecated: this endpoint used to destructively replace the entire
    DB watched set from the CSV on every call — exactly the
    CSV-as-competing-authority behavior R2 removes. It performs no
    mutation now. Use POST /api/watched/import/preview then
    POST /api/watched/import/apply for an explicit, confirmed CSV -> DB
    restore instead."""
    return {
        "deprecated": True,
        "message": (
            "/api/reload no longer mutates watched state. Use "
            "POST /api/watched/import/preview followed by "
            "POST /api/watched/import/apply for an explicit, confirmed "
            "CSV -> DB import."
        ),
    }


# ─────────────────────────────────────────────────────────
# Watched Toggle (single title)
# ─────────────────────────────────────────────────────────

@app.put("/api/title/{tconst}/watched")
def mark_watched(tconst: str):
    """Mark a title as watched. SQLite is the authority: the DB commit
    below is what defines success. The CSV mirror is reconciled
    afterward on a best-effort basis — its failure is reported via
    csvMirrorSynced, never as an API failure for an already-successful
    watched-state change."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT tconst, isWatched FROM titles WHERE tconst = ?", (tconst,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Title not found")

        if row["isWatched"]:
            return {
                "tconst": tconst, "isWatched": True, "message": "Already watched",
                "csvMirrorSynced": True,
            }

        conn.execute("UPDATE titles SET isWatched = 1 WHERE tconst = ?", (tconst,))
        conn.commit()
        _invalidate_recs_cache()

    synced, warning = _sync_csv_mirror_or_warn()
    result = {"tconst": tconst, "isWatched": True, "message": "Marked as watched", "csvMirrorSynced": synced}
    if warning:
        result["warning"] = warning
    return result


@app.delete("/api/title/{tconst}/watched")
def mark_unwatched(tconst: str):
    """Mark a title as unwatched. Same DB-authoritative/mirror-reconciled
    contract as mark_watched above."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT tconst, isWatched FROM titles WHERE tconst = ?", (tconst,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Title not found")

        if not row["isWatched"]:
            return {
                "tconst": tconst, "isWatched": False, "message": "Already unwatched",
                "csvMirrorSynced": True,
            }

        conn.execute("UPDATE titles SET isWatched = 0 WHERE tconst = ?", (tconst,))
        conn.commit()
        _invalidate_recs_cache()

    synced, warning = _sync_csv_mirror_or_warn()
    result = {"tconst": tconst, "isWatched": False, "message": "Marked as unwatched", "csvMirrorSynced": synced}
    if warning:
        result["warning"] = warning
    return result


# ─────────────────────────────────────────────────────────
# Batch Watched Toggle
# ─────────────────────────────────────────────────────────

class BatchWatchedRequest(BaseModel):
    tconsts: list[str]
    watched: bool  # True = mark all as watched, False = unwatch all


@app.put("/api/watched/batch")
def batch_toggle_watched(body: BatchWatchedRequest):
    """Mark multiple titles as watched/unwatched at once. All DB updates
    for the batch commit in one transaction; the CSV mirror is reconciled
    once afterward (a single reconciliation naturally covers every title
    the batch touched, rather than one sync call per title)."""
    updated = []
    skipped = []
    not_found = []

    with get_db() as conn:
        for tconst in body.tconsts:
            row = conn.execute(
                "SELECT tconst, isWatched FROM titles WHERE tconst = ?", (tconst,)
            ).fetchone()
            if not row:
                not_found.append(tconst)
                continue

            already = bool(row["isWatched"]) == body.watched
            if already:
                skipped.append(tconst)
                continue

            new_val = 1 if body.watched else 0
            conn.execute("UPDATE titles SET isWatched = ? WHERE tconst = ?", (new_val, tconst))
            updated.append(tconst)

        conn.commit()
        if updated:
            _invalidate_recs_cache()

    synced, warning = (True, None)
    if updated:
        synced, warning = _sync_csv_mirror_or_warn()

    result = {
        "updated": len(updated),
        "skipped": len(skipped),
        "notFound": len(not_found),
        "message": f"{len(updated)} titles {'marked as watched' if body.watched else 'unmarked'}.",
        "csvMirrorSynced": synced,
    }
    if warning:
        result["warning"] = warning
    return result


# ─────────────────────────────────────────────────────────
# Tags & Notes CRUD
# ─────────────────────────────────────────────────────────


class TagRequest(BaseModel):
    tag: str


class NoteRequest(BaseModel):
    note: str


@app.post("/api/title/{tconst}/tags")
def add_tag(tconst: str, body: TagRequest) -> dict:
    """Add a tag to a title. Normalized to lowercase, max 50 chars."""
    tag = body.tag.strip().lower()[:50]
    if not tag:
        raise HTTPException(400, "Tag cannot be empty.")
    with get_db() as conn:
        row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not row:
            raise HTTPException(404, f"Title {tconst} not found.")
        try:
            conn.execute(
                "INSERT INTO user_tags (tconst, tag, created_at) VALUES (?, ?, datetime('now'))",
                (tconst, tag),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            pass  # Already exists (UNIQUE constraint)
    return {"tconst": tconst, "tag": tag}


@app.get("/api/title/{tconst}/tags")
def get_title_tags(tconst: str) -> list[dict]:
    """List all tags for a title."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT tag, created_at FROM user_tags WHERE tconst = ? ORDER BY created_at",
            (tconst,),
        ).fetchall()
    return [{"tag": r["tag"], "createdAt": r["created_at"]} for r in rows]


@app.delete("/api/title/{tconst}/tags/{tag}")
def remove_tag(tconst: str, tag: str) -> dict:
    """Remove a tag from a title."""
    with get_db() as conn:
        conn.execute("DELETE FROM user_tags WHERE tconst = ? AND tag = ?", (tconst, tag.lower()))
        conn.commit()
    return {"deleted": True}


@app.get("/api/tags")
def list_all_tags() -> list[dict]:
    """List all tags with counts."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT tag, COUNT(*) as count FROM user_tags GROUP BY tag ORDER BY count DESC"
        ).fetchall()
    return [{"tag": r["tag"], "count": r["count"]} for r in rows]


@app.get("/api/title/{tconst}/note")
def get_note(tconst: str) -> dict:
    """Get note for a title."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT note, updated_at FROM user_notes WHERE tconst = ?", (tconst,)
        ).fetchone()
    if not row:
        return {"tconst": tconst, "note": None}
    return {"tconst": tconst, "note": row["note"], "updatedAt": row["updated_at"]}


@app.put("/api/title/{tconst}/note")
def save_note(tconst: str, body: NoteRequest) -> dict:
    """Create or update a note for a title."""
    with get_db() as conn:
        row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not row:
            raise HTTPException(404, f"Title {tconst} not found.")
        conn.execute(
            "INSERT OR REPLACE INTO user_notes (tconst, note, updated_at) VALUES (?, ?, datetime('now'))",
            (tconst, body.note.strip()),
        )
        conn.commit()
    return {"tconst": tconst, "note": body.note.strip()}


# ─────────────────────────────────────────────────────────
# Lab (read-only) — R4-2C.2A Feature Preview
#
# Every handler in this section is READ ONLY: no conn.commit() anywhere
# below. Never installs the feature-store schema, never creates a shadow
# table, never runs a shadow build, never marks anything ACTIVE. The
# browser only ever supplies a `build_id`; table names are always
# resolved server-side via pipeline.feature_lab's validated
# FeatureStoreTarget helpers, never accepted as raw request text.
# ─────────────────────────────────────────────────────────

@app.get("/api/lab/feature-preview/status")
def lab_feature_preview_status() -> dict:
    """Current legacy store summary + (if a feature-store schema has
    ever been installed) the list of shadow builds. Returns a normal,
    useful response — never a 500/stack-trace — when no feature_builds
    table exists yet, which is production's current, expected state."""
    with get_lab_db() as conn:
        legacy = get_legacy_store_summary(conn)
        builds = list_shadow_builds(conn)
        schema_installed = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feature_builds'"
        ).fetchone() is not None

        enriched_builds = []
        for b in builds:
            summary = None
            if b["selectable"]:
                try:
                    _, manifest = resolve_shadow_target(conn, b["buildId"])
                    summary = get_shadow_store_summary(manifest, b)
                except LabBuildNotAvailableError:
                    summary = None
            enriched_builds.append({**b, "summary": summary})

    return {
        "legacy": legacy,
        "featureStoreSchemaInstalled": schema_installed,
        "builds": enriched_builds,
    }


@app.get("/api/lab/feature-preview/title/{tconst}")
def lab_feature_preview_title(tconst: str, build_id: str | None = Query(None)) -> dict:
    """Per-component feature diagnostics for one title: current legacy
    store always, plus a validated COMPLETE shadow build if `build_id`
    is supplied and resolves. An invalid/not-yet-COMPLETE/unknown
    `build_id` returns a `shadowError` string, not a 500."""
    with get_lab_db() as conn:
        title_row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not title_row:
            raise HTTPException(404, f"Title {tconst} not found.")

        movie = _load_title_info(conn, [tconst]).get(tconst)
        current = describe_title_components(conn, tconst, target=resolve_legacy_target(), manifest=None)

        shadow = None
        shadow_error = None
        if build_id:
            try:
                target, manifest = resolve_shadow_target(conn, build_id)
                shadow = describe_title_components(conn, tconst, target=target, manifest=manifest)
            except (LabBuildNotAvailableError, ValueError) as exc:
                shadow_error = str(exc)

    return {
        "tconst": tconst,
        "movie": movie,
        "current": current,
        "shadow": shadow,
        "shadowError": shadow_error,
    }


@app.get("/api/lab/feature-preview/ranking")
def lab_feature_preview_ranking(
    tconst: str = Query(...),
    build_id: str | None = Query(None),
    n: int = Query(10, ge=1, le=25),
    preset: str = Query("default"),
) -> dict:
    """Title Similarity Feature Ranking Preview: current legacy ranking
    always, plus a shadow-store ranking + rank-delta comparison if
    `build_id` resolves to a validated COMPLETE build. This is an A/B
    diagnostic for feature representations using the same scorer
    machinery as `/api/title/{tconst}/similar` — explicitly NOT the full
    Home recommendation feed (no MMR re-rank, no popularity de-bias, no
    themed sections).

    R4-2C.2B.2B.1: CURRENT and SHADOW are scored over the exact same
    ACTUAL candidate set, not just the same requested one. The
    deterministic base universe (`find_deterministic_candidates()`) is
    computed once; when a shadow build is selected, that base is then
    pre-intersected against BOTH stores' real feature-row coverage
    (`compute_paired_candidates()`) before either side is scored — so
    `scoredCount` is structurally guaranteed equal on both sides,
    instead of only the pre-filter requested list being equal (see
    `pipeline/feature_lab.py`'s module comments for the full history:
    R4-2C.2B.2B fixed the independent-random-draw bug; this fix closes
    the remaining requested-vs-actually-scored gap the controller found
    in that fix)."""
    with get_lab_db() as conn:
        title_row = conn.execute("SELECT tconst FROM titles WHERE tconst = ?", (tconst,)).fetchone()
        if not title_row:
            raise HTTPException(404, f"Title {tconst} not found.")

        base_candidates = find_deterministic_candidates(conn, tconst, limit=2000)
        legacy_target = resolve_legacy_target()

        shadow_target = None
        manifest = None
        shadow_error = None
        if build_id:
            try:
                shadow_target, manifest = resolve_shadow_target(conn, build_id)
            except (LabBuildNotAvailableError, ValueError) as exc:
                shadow_error = str(exc)

        if shadow_target is not None:
            paired_candidates = compute_paired_candidates(
                conn, base_candidates, current_target=legacy_target, shadow_target=shadow_target,
            )
            current_candidate_tconsts = paired_candidates
        else:
            current_candidate_tconsts = base_candidates

        current = rank_title_similarity(
            conn, tconst, target=legacy_target, manifest=None, n=n, preset=preset,
            candidate_tconsts=current_candidate_tconsts, base_candidate_tconsts=base_candidates,
        )

        shadow = None
        comparison = None
        if shadow_target is not None:
            shadow = rank_title_similarity(
                conn, tconst, target=shadow_target, manifest=manifest, n=n, preset=preset,
                candidate_tconsts=paired_candidates, base_candidate_tconsts=base_candidates,
            )
            if current.get("available") and shadow.get("available"):
                comparison = compare_rankings(current["results"], shadow["results"])

    return {
        "tconst": tconst,
        "preset": preset,
        "current": current,
        "shadow": shadow,
        "shadowError": shadow_error,
        "comparison": comparison,
    }

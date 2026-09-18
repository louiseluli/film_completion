"""Tracked, reproducible watched-cohort IMDb import for
film_completion_v2. Replaces the original scratchpad prototype.

Idempotent and resumable: registers the snapshot in provenance first
(status 'running'), upserts core.* rows, and only flips the snapshot to
'complete' at the end -- a crash mid-run leaves a 'running'/'failed'
row rather than a silently-incomplete 'complete' one. Safe to call
against a NEW snapshot directory for titles already imported from an
older snapshot: every core.* write is an upsert, and diffs against the
prior stored values are computed BEFORE overwriting (see imdb_diff.py)
so a re-import never silently loses the ability to say what changed.

IMDb's own bulk files use literal, unescaped double-quote characters in
free-text fields (titles, character names). Python's csv.reader
defaults to treating '"' as a quote character, which -- undetected --
merges multiple lines into one field until a matching quote turns up,
corrupting every row in between. All readers here pass
quoting=csv.QUOTE_NONE. (This is also documented as the root cause of
a 2026-09-17 import that silently landed only 57/2357 titles before
the bug was found and fixed.)
"""
from __future__ import annotations

import csv
import gzip
import io
import json
from dataclasses import dataclass, field

import psycopg2.extras

from pipeline.postgres.imdb_diff import (
    diff_akas_count,
    diff_genre_set,
    diff_people_set,
    diff_rating,
    diff_title_record,
    summarize_diff_report,
)


def nn(v: str) -> str | None:
    return None if v == r"\N" else v


def open_tsv(path: str) -> io.TextIOWrapper:
    return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8")


def read_tsv_rows(path: str):
    with open_tsv(path) as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(reader)
        idx = {c: i for i, c in enumerate(header)}
        for row in reader:
            yield row, idx


@dataclass
class ImportReport:
    snapshot_id: str
    tconsts_requested: int
    tconsts_found_in_basics: int
    missing_from_basics: list[str] = field(default_factory=list)
    people_imported: int = 0
    per_title_diffs: dict = field(default_factory=dict)
    diff_summary: dict = field(default_factory=dict)


def fetch_existing_title_records(cur, tconsts: list[str]) -> dict[str, dict]:
    if not tconsts:
        return {}
    ph = ",".join(["%s"] * len(tconsts))
    cur.execute(
        f"SELECT tconst, title_type, primary_title, original_title, is_adult, "
        f"start_year, end_year, runtime_minutes FROM core.titles WHERE tconst IN ({ph})", tconsts,
    )
    out = {}
    for tconst, tt, pt, ot, adult, sy, ey, rt in cur.fetchall():
        out[tconst] = {
            "title_type": tt, "primary_title": pt, "original_title": ot, "is_adult": adult,
            "start_year": sy, "end_year": ey, "runtime_minutes": rt,
        }
    return out


def fetch_existing_genres(cur, tconsts: list[str]) -> dict[str, set[str]]:
    if not tconsts:
        return {}
    ph = ",".join(["%s"] * len(tconsts))
    cur.execute(f"SELECT tconst, genre FROM core.title_genres_imdb WHERE tconst IN ({ph})", tconsts)
    out: dict[str, set[str]] = {}
    for t, g in cur.fetchall():
        out.setdefault(t, set()).add(g)
    return out


def fetch_existing_ratings(cur, tconsts: list[str]) -> dict[str, tuple[float, int]]:
    if not tconsts:
        return {}
    ph = ",".join(["%s"] * len(tconsts))
    cur.execute(f"SELECT tconst, average_rating, num_votes FROM core.ratings WHERE tconst IN ({ph})", tconsts)
    return {t: (r, v) for t, r, v in cur.fetchall()}


def fetch_existing_akas_count(cur, tconsts: list[str]) -> dict[str, int]:
    if not tconsts:
        return {}
    ph = ",".join(["%s"] * len(tconsts))
    cur.execute(f"SELECT tconst, count(*) FROM core.title_akas WHERE tconst IN ({ph}) GROUP BY tconst", tconsts)
    return dict(cur.fetchall())


def fetch_existing_crew_people(cur, tconsts: list[str]) -> dict[str, set[str]]:
    if not tconsts:
        return {}
    ph = ",".join(["%s"] * len(tconsts))
    cur.execute(f"SELECT tconst, nconst FROM core.title_crew_members WHERE tconst IN ({ph})", tconsts)
    out: dict[str, set[str]] = {}
    for t, n in cur.fetchall():
        out.setdefault(t, set()).add(n)
    return out


def import_watched_cohort(pg_conn, raw_dir: str, snapshot_id: str, watched_tconsts: list[str],
                           downloaded_at_iso: str) -> ImportReport:
    """Idempotent, diff-aware import of the watched cohort from an
    IMDb bulk-file directory into film_completion_v2. Safe to call
    repeatedly (upserts) and against a newer snapshot directory for
    already-imported titles (computes+returns diffs before writing)."""
    cur = pg_conn.cursor()
    watched_set = set(watched_tconsts)

    cur.execute(
        "INSERT INTO provenance.imdb_snapshots (snapshot_id, downloaded_at, import_status) "
        "VALUES (%s, %s, 'running') ON CONFLICT (snapshot_id) DO UPDATE SET import_status='running'",
        (snapshot_id, downloaded_at_iso),
    )
    pg_conn.commit()

    existing_titles = fetch_existing_title_records(cur, watched_tconsts)
    existing_genres = fetch_existing_genres(cur, watched_tconsts)
    existing_ratings = fetch_existing_ratings(cur, watched_tconsts)
    existing_akas_count = fetch_existing_akas_count(cur, watched_tconsts)
    existing_crew = fetch_existing_crew_people(cur, watched_tconsts)

    # ── title.basics ──
    titles_rows, found_tconsts, new_titles_by_t, new_genres_by_t = [], set(), {}, {}
    for row, idx in read_tsv_rows(f"{raw_dir}/title.basics.tsv.gz"):
        t = row[idx["tconst"]]
        if t not in watched_set:
            continue
        found_tconsts.add(t)
        rec = {
            "title_type": row[idx["titleType"]], "primary_title": row[idx["primaryTitle"]],
            "original_title": nn(row[idx["originalTitle"]]), "is_adult": row[idx["isAdult"]] == "1",
            "start_year": int(nn(row[idx["startYear"]])) if nn(row[idx["startYear"]]) else None,
            "end_year": int(nn(row[idx["endYear"]])) if nn(row[idx["endYear"]]) else None,
            "runtime_minutes": int(nn(row[idx["runtimeMinutes"]])) if nn(row[idx["runtimeMinutes"]]) else None,
        }
        new_titles_by_t[t] = rec
        genres = nn(row[idx["genres"]])
        new_genres_by_t[t] = set(genres.split(",")) if genres else set()
        titles_rows.append((
            t, rec["title_type"], rec["primary_title"], rec["original_title"], rec["is_adult"],
            rec["start_year"], rec["end_year"], rec["runtime_minutes"], snapshot_id,
        ))

    psycopg2.extras.execute_values(
        cur, "INSERT INTO core.titles (tconst, title_type, primary_title, original_title, is_adult, "
        "start_year, end_year, runtime_minutes, snapshot_id) VALUES %s ON CONFLICT (tconst) DO UPDATE SET "
        "title_type=EXCLUDED.title_type, primary_title=EXCLUDED.primary_title, "
        "original_title=EXCLUDED.original_title, is_adult=EXCLUDED.is_adult, start_year=EXCLUDED.start_year, "
        "end_year=EXCLUDED.end_year, runtime_minutes=EXCLUDED.runtime_minutes, snapshot_id=EXCLUDED.snapshot_id, "
        "updated_at=now()", titles_rows,
    )
    genre_rows = [(t, g, i + 1) for t, gs in new_genres_by_t.items() for i, g in enumerate(sorted(gs))]
    cur.execute("DELETE FROM core.title_genres_imdb WHERE tconst = ANY(%s)", (list(found_tconsts),))
    psycopg2.extras.execute_values(
        cur, "INSERT INTO core.title_genres_imdb (tconst, genre, rank) VALUES %s", genre_rows,
    )
    pg_conn.commit()

    # ── ratings ──
    new_ratings_by_t = {}
    for row, idx in read_tsv_rows(f"{raw_dir}/title.ratings.tsv.gz"):
        t = row[idx["tconst"]]
        if t in found_tconsts:
            new_ratings_by_t[t] = (float(row[idx["averageRating"]]), int(row[idx["numVotes"]]))
    if new_ratings_by_t:
        psycopg2.extras.execute_values(
            cur, "INSERT INTO core.ratings (tconst, average_rating, num_votes) VALUES %s "
            "ON CONFLICT (tconst) DO UPDATE SET average_rating=EXCLUDED.average_rating, "
            "num_votes=EXCLUDED.num_votes",
            [(t, r, v) for t, (r, v) in new_ratings_by_t.items()],
        )
    pg_conn.commit()

    # ── akas ──
    akas_rows, new_akas_count = [], {}
    for row, idx in read_tsv_rows(f"{raw_dir}/title.akas.tsv.gz"):
        t = row[idx["titleId"]]
        if t not in found_tconsts:
            continue
        new_akas_count[t] = new_akas_count.get(t, 0) + 1
        akas_rows.append((
            t, int(row[idx["ordering"]]), row[idx["title"]], nn(row[idx["region"]]), nn(row[idx["language"]]),
            nn(row[idx["types"]]), nn(row[idx["attributes"]]), row[idx["isOriginalTitle"]] == "1",
        ))
    cur.execute("DELETE FROM core.title_akas WHERE tconst = ANY(%s)", (list(found_tconsts),))
    psycopg2.extras.execute_values(
        cur, "INSERT INTO core.title_akas (tconst, ordering, title, region, language, types, attributes, "
        "is_original_title) VALUES %s", akas_rows,
    )
    pg_conn.commit()

    # ── crew + principals + characters + referenced people ──
    crew_pairs, referenced_nconsts = [], set()
    for row, idx in read_tsv_rows(f"{raw_dir}/title.crew.tsv.gz"):
        t = row[idx["tconst"]]
        if t not in found_tconsts:
            continue
        for role_key, role in (("directors", "director"), ("writers", "writer")):
            vals = nn(row[idx[role_key]])
            if vals:
                for n in vals.split(","):
                    crew_pairs.append((t, n, role))
                    referenced_nconsts.add(n)

    principal_rows, character_rows = [], []
    for row, idx in read_tsv_rows(f"{raw_dir}/title.principals.tsv.gz"):
        t = row[idx["tconst"]]
        if t not in found_tconsts:
            continue
        n, ordering = row[idx["nconst"]], int(row[idx["ordering"]])
        principal_rows.append((t, ordering, n, row[idx["category"]], nn(row[idx["job"]])))
        referenced_nconsts.add(n)
        chars_raw = nn(row[idx["characters"]])
        if chars_raw:
            try:
                for ch in json.loads(chars_raw):
                    character_rows.append((t, ordering, ch))
            except (json.JSONDecodeError, TypeError):
                character_rows.append((t, ordering, chars_raw))

    person_rows, profession_rows, known_for_rows, found_nconsts = [], [], [], set()
    for row, idx in read_tsv_rows(f"{raw_dir}/name.basics.tsv.gz"):
        n = row[idx["nconst"]]
        if n not in referenced_nconsts:
            continue
        found_nconsts.add(n)
        person_rows.append((n, row[idx["primaryName"]], nn(row[idx["birthYear"]]), nn(row[idx["deathYear"]]), snapshot_id))
        professions = nn(row[idx["primaryProfession"]])
        if professions:
            for i, p in enumerate(professions.split(","), start=1):
                profession_rows.append((n, p, i))
        known_for = nn(row[idx["knownForTitles"]])
        if known_for:
            for kt in known_for.split(","):
                known_for_rows.append((n, kt))

    if person_rows:
        psycopg2.extras.execute_values(
            cur, "INSERT INTO core.persons (nconst, primary_name, birth_year, death_year, snapshot_id) "
            "VALUES %s ON CONFLICT (nconst) DO UPDATE SET primary_name=EXCLUDED.primary_name, "
            "birth_year=EXCLUDED.birth_year, death_year=EXCLUDED.death_year, snapshot_id=EXCLUDED.snapshot_id",
            person_rows,
        )
        cur.execute("DELETE FROM core.person_professions WHERE nconst = ANY(%s)", (list(found_nconsts),))
        psycopg2.extras.execute_values(
            cur, "INSERT INTO core.person_professions (nconst, profession, rank) VALUES %s", profession_rows,
        )
        known_for_in_scope = [(n, t) for n, t in known_for_rows if t in found_tconsts]
        psycopg2.extras.execute_values(
            cur, "INSERT INTO core.person_known_for_titles (nconst, tconst) VALUES %s ON CONFLICT DO NOTHING",
            known_for_in_scope,
        )
    pg_conn.commit()

    new_crew_by_t: dict[str, set[str]] = {}
    crew_in_scope = [(t, n, role) for t, n, role in crew_pairs if n in found_nconsts]
    for t, n, _role in crew_in_scope:
        new_crew_by_t.setdefault(t, set()).add(n)
    cur.execute("DELETE FROM core.title_crew_members WHERE tconst = ANY(%s)", (list(found_tconsts),))
    psycopg2.extras.execute_values(
        cur, "INSERT INTO core.title_crew_members (tconst, nconst, role) VALUES %s", crew_in_scope,
    )
    principals_in_scope = [(t, o, n, cat, job) for t, o, n, cat, job in principal_rows if n in found_nconsts]
    # title_principal_characters FK-references title_principals(tconst, ordering) --
    # must delete the dependent rows first, or the parent delete violates the FK.
    cur.execute("DELETE FROM core.title_principal_characters WHERE tconst = ANY(%s)", (list(found_tconsts),))
    cur.execute("DELETE FROM core.title_principals WHERE tconst = ANY(%s)", (list(found_tconsts),))
    psycopg2.extras.execute_values(
        cur, "INSERT INTO core.title_principals (tconst, ordering, nconst, category, job) VALUES %s",
        principals_in_scope,
    )
    psycopg2.extras.execute_values(
        cur, "INSERT INTO core.title_principal_characters (tconst, ordering, character) VALUES %s ON CONFLICT DO NOTHING",
        character_rows,
    )
    pg_conn.commit()

    # ── episodes (new in this refresh -- title.episode.tsv.gz was not
    # previously downloaded) ──
    episode_rows = []
    try:
        for row, idx in read_tsv_rows(f"{raw_dir}/title.episode.tsv.gz"):
            t = row[idx["tconst"]]
            if t not in found_tconsts:
                continue
            episode_rows.append((
                t, row[idx["parentTconst"]],
                int(nn(row[idx["seasonNumber"]])) if nn(row[idx["seasonNumber"]]) else None,
                int(nn(row[idx["episodeNumber"]])) if nn(row[idx["episodeNumber"]]) else None,
            ))
    except FileNotFoundError:
        pass
    if episode_rows:
        parent_tconsts = {p for _t, p, _s, _e in episode_rows}
        cur.execute("SELECT tconst FROM core.titles WHERE tconst = ANY(%s)", (list(parent_tconsts),))
        parents_present = {r[0] for r in cur.fetchall()}
        episode_rows = [r for r in episode_rows if r[1] in parents_present]
        if episode_rows:
            psycopg2.extras.execute_values(
                cur, "INSERT INTO core.title_episodes (tconst, parent_tconst, season_number, episode_number) "
                "VALUES %s ON CONFLICT (tconst) DO UPDATE SET parent_tconst=EXCLUDED.parent_tconst, "
                "season_number=EXCLUDED.season_number, episode_number=EXCLUDED.episode_number", episode_rows,
            )
    pg_conn.commit()

    # ── snapshot file registration + entity_snapshot_processing ──
    esp_rows = [
        ("title", t, snapshot_id, "title.basics.tsv.gz",
         "processed_with_rows" if t in found_tconsts else "absent_from_snapshot",
         1 if t in found_tconsts else 0)
        for t in watched_tconsts
    ]
    psycopg2.extras.execute_values(
        cur, "INSERT INTO provenance.entity_snapshot_processing "
        "(entity_type, entity_id, snapshot_id, file_name, outcome, row_count) VALUES %s "
        "ON CONFLICT DO NOTHING", esp_rows,
    )
    cur.execute("UPDATE provenance.imdb_snapshots SET import_status='complete' WHERE snapshot_id=%s", (snapshot_id,))
    pg_conn.commit()

    # ── diff report (computed against the pre-write snapshot fetched above) ──
    per_title_diffs = {}
    for t in found_tconsts:
        per_title_diffs[t] = {
            "title": diff_title_record(existing_titles.get(t), new_titles_by_t[t]),
            "genres": diff_genre_set(existing_genres.get(t, set()), new_genres_by_t.get(t, set())),
            "rating": diff_rating(existing_ratings.get(t), new_ratings_by_t.get(t)),
            "people": diff_people_set(existing_crew.get(t, set()), new_crew_by_t.get(t, set())),
            "akas_count": diff_akas_count(existing_akas_count.get(t, 0), new_akas_count.get(t, 0)),
        }

    cur.close()
    return ImportReport(
        snapshot_id=snapshot_id, tconsts_requested=len(watched_tconsts),
        tconsts_found_in_basics=len(found_tconsts),
        missing_from_basics=sorted(watched_set - found_tconsts),
        people_imported=len(person_rows),
        per_title_diffs=per_title_diffs,
        diff_summary=summarize_diff_report(per_title_diffs),
    )

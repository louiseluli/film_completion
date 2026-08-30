"""pipeline/acquisition_overlap.py — optional cross-source NETWORK
overlap for the post-TMDB acquisition lanes (Cinemorgue, DDD, Wikidata),
built on top of the resume-safe primitives in
pipeline.full_catalog_acquisition. Batch 9.1: after Wave 5's evidence
showed these three sources have zero dependency on each other (only on
TMDB full detail having already run — see
pipeline.full_catalog_acquisition's module docstring history), their
NETWORK fetch can run concurrently in separate threads while
persistence stays on exactly ONE SQLite connection, serial, in the
calling thread.

Shape:

    Cinemorgue producer thread  (max_workers=2, its own network calls)
    DDD producer thread         (max_workers=2, its own network calls)
    Wikidata producer thread    (<=50 QIDs/request, its own network calls)
                    |  each writes one atomic JSON file per completed
                    |  micro-batch to a durable spool directory
                    v
    spool_dir/<source>/pending/<batch_id>.json
                    |
                    v
    ONE consumer, in the caller's thread, persists each spooled batch
    through the exact same resume-safe run_*_chunk functions already
    proven in pipeline.full_catalog_acquisition, then moves the file to
    spool_dir/<source>/done/.

A crash between "producer wrote the spool file" and "consumer persisted
it" loses nothing: the spool file is still there on restart, and
because run_*_chunk itself is resume-safe, replaying it is a no-op for
anything already persisted and a normal fetch for anything not yet
persisted. No production schema change -- the spool lives entirely
under the caller-supplied scratch directory.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from pipeline.full_catalog_acquisition import (
    chunked,
    cinemorgue_unattempted,
    ddd_unattempted,
    persist_cinemorgue_results,
    persist_ddd_results,
    persist_wikidata_not_applicable,
    persist_wikidata_results,
    wikidata_unattempted,
)
from pipeline.cinemorgue import CinemorguePageLookupResult, fetch_cinemorgue_page_lookups_batch
from pipeline.enrich import DDDLookupResult, fetch_title_ddd_batch, fetch_titles_wikidata_batch

MICRO_BATCH_SIZE = 100


def _spool_dirs(spool_dir: Path, source: str) -> tuple[Path, Path]:
    pending = spool_dir / source / "pending"
    done = spool_dir / source / "done"
    pending.mkdir(parents=True, exist_ok=True)
    done.mkdir(parents=True, exist_ok=True)
    return pending, done


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(payload, f)
    os.replace(tmp, path)  # atomic on the same filesystem


def _cinemorgue_producer(conn_ro, tconsts: list[str], title_meta: dict, spool_dir: Path, errors: list) -> None:
    pending, _ = _spool_dirs(spool_dir, "cinemorgue")
    try:
        to_fetch = cinemorgue_unattempted(conn_ro, tconsts)
        for mb in chunked(to_fetch, MICRO_BATCH_SIZE):
            titles_for_fetch = [
                (t, title_meta[t]["primaryTitle"], title_meta[t].get("originalTitle"), title_meta[t]["startYear"])
                for t in mb
            ]
            fetched = fetch_cinemorgue_page_lookups_batch(titles_for_fetch, max_workers=2)
            payload = {"tconsts": mb, "results": {t: {"status": r.status, "page_name": r.page_name} for t, r in fetched.items()}}
            _atomic_write_json(pending / f"{uuid.uuid4().hex}.json", payload)
    except Exception as exc:  # noqa: BLE001 -- surfaced to the caller, not swallowed
        errors.append(("cinemorgue", exc))


def _ddd_producer(conn_ro, tconsts: list[str], title_meta: dict, spool_dir: Path, errors: list) -> None:
    pending, _ = _spool_dirs(spool_dir, "ddd")
    try:
        to_fetch = ddd_unattempted(conn_ro, tconsts)
        for mb in chunked(to_fetch, MICRO_BATCH_SIZE):
            titles_for_fetch = [(t, title_meta[t]["primaryTitle"], title_meta[t]["startYear"]) for t in mb]
            fetched = fetch_title_ddd_batch(titles_for_fetch, max_workers=2)
            payload = {"tconsts": mb, "results": {t: {"status": r.status, "media_id": r.media_id, "data": r.data} for t, r in fetched.items()}}
            _atomic_write_json(pending / f"{uuid.uuid4().hex}.json", payload)
    except Exception as exc:  # noqa: BLE001
        errors.append(("ddd", exc))


def _wikidata_producer(conn_ro, tconsts: list[str], spool_dir: Path, errors: list) -> None:
    pending, _ = _spool_dirs(spool_dir, "wikidata")
    try:
        to_fetch = wikidata_unattempted(conn_ro, tconsts)
        # not-applicable titles carry no QID and no network cost -- spool
        # them directly so the consumer can run the zero-network path.
        na_batch = []
        eligible = []
        for t in to_fetch:
            row = conn_ro.execute("SELECT wikidata_id FROM title_enrichment WHERE tconst=?", (t,)).fetchone()
            if row and row["wikidata_id"]:
                eligible.append((t, row["wikidata_id"]))
            else:
                na_batch.append(t)
        if na_batch:
            _atomic_write_json(pending / f"{uuid.uuid4().hex}.json", {"tconsts": na_batch, "not_applicable": True})

        qids = [q for _, q in eligible]
        qid_to_tconst = dict((q, t) for t, q in eligible)
        for mb_qids in chunked(qids, 50):
            entities, failed_qids = fetch_titles_wikidata_batch(mb_qids)
            payload = {
                "tconsts": [qid_to_tconst[q] for q in mb_qids],
                "qid_to_tconst": {q: qid_to_tconst[q] for q in mb_qids},
                "entities": entities, "failed_qids": list(failed_qids),
            }
            _atomic_write_json(pending / f"{uuid.uuid4().hex}.json", payload)
    except Exception as exc:  # noqa: BLE001
        errors.append(("wikidata", exc))


def run_overlapped_post_tmdb(
    conn, conn_ro, tconsts: list[str], title_meta: dict, spool_dir: Path,
) -> dict:
    """Runs the three producer threads concurrently, then drains
    whatever they spool with ONE serial consumer on `conn` (the
    caller's single writer connection). `conn_ro` is a SEPARATE
    read-only connection the producer threads use for their own
    resume-safety checks (SQLite connections are not thread-safe to
    share across threads; read-only, single-purpose, never written to).
    Blocks until every producer thread has finished AND every spooled
    batch has been persisted. Returns per-source outcome counts."""
    spool_dir = Path(spool_dir)
    errors: list = []

    threads = [
        threading.Thread(target=_cinemorgue_producer, args=(conn_ro, tconsts, title_meta, spool_dir, errors)),
        threading.Thread(target=_ddd_producer, args=(conn_ro, tconsts, title_meta, spool_dir, errors)),
        threading.Thread(target=_wikidata_producer, args=(conn_ro, tconsts, spool_dir, errors)),
    ]
    for t in threads:
        t.start()

    outcomes = {"cinemorgue": [], "ddd": [], "wikidata": []}

    def _drain(source: str) -> None:
        pending, done = _spool_dirs(spool_dir, source)
        for path in sorted(pending.glob("*.json")):
            with open(path) as f:
                payload = json.load(f)
            if source == "cinemorgue":
                fetched = {
                    t: CinemorguePageLookupResult(r["status"], r["page_name"])
                    for t, r in payload["results"].items()
                }
                outcomes["cinemorgue"].extend(persist_cinemorgue_results(conn, fetched))
            elif source == "ddd":
                fetched = {
                    t: DDDLookupResult(r["status"], r["media_id"], r["data"])
                    for t, r in payload["results"].items()
                }
                outcomes["ddd"].extend(persist_ddd_results(conn, fetched))
            else:
                if payload.get("not_applicable"):
                    outcomes["wikidata"].extend(persist_wikidata_not_applicable(conn, payload["tconsts"]))
                else:
                    outcomes["wikidata"].extend(persist_wikidata_results(
                        conn, payload["entities"], payload["failed_qids"], payload["qid_to_tconst"],
                    ))
            os.replace(path, done / path.name)

    # Drain while producers are still running (so the writer isn't idle
    # waiting for the slowest producer), then a final drain after join.
    while any(t.is_alive() for t in threads):
        for source in ("cinemorgue", "ddd", "wikidata"):
            _drain(source)
        time.sleep(0.5)
    for t in threads:
        t.join()
    for source in ("cinemorgue", "ddd", "wikidata"):
        _drain(source)

    if errors:
        source, exc = errors[0]
        raise RuntimeError(f"producer thread for {source!r} failed") from exc

    return outcomes

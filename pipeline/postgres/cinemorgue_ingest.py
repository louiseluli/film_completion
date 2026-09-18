"""Cinemorgue dump ingestion: streams the official Fandom MediaWiki XML
export (never a live scrape -- see module docstring in
cinemorgue_parse.py for why) into cinemorgue.source_snapshots /
source_pages, the immutable raw layer. Classification and claim
extraction live in cinemorgue_parse.py so a parser rewrite can reprocess
these rows without re-downloading anything.
"""
from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import psycopg2.extras

MEDIAWIKI_NS = "{http://www.mediawiki.org/xml/export-0.11/}"


@dataclass
class RawPage:
    page_id: str
    title: str
    namespace: int
    revision_id: str | None
    timestamp: str | None
    text: str | None


def stream_dump_pages(xml_path: str):
    """Memory-efficient streaming parse of a MediaWiki export XML file
    (the extracted dump can be 200MB+) -- never loads the whole tree."""
    context = ET.iterparse(xml_path, events=("end",))
    for _event, elem in context:
        if elem.tag != f"{MEDIAWIKI_NS}page":
            continue
        title_el = elem.find(f"{MEDIAWIKI_NS}title")
        ns_el = elem.find(f"{MEDIAWIKI_NS}ns")
        id_el = elem.find(f"{MEDIAWIKI_NS}id")
        rev_el = elem.find(f"{MEDIAWIKI_NS}revision")
        if title_el is None or rev_el is None:
            elem.clear()
            continue
        rev_id_el = rev_el.find(f"{MEDIAWIKI_NS}id")
        ts_el = rev_el.find(f"{MEDIAWIKI_NS}timestamp")
        text_el = rev_el.find(f"{MEDIAWIKI_NS}text")
        yield RawPage(
            page_id=id_el.text if id_el is not None else "",
            title=title_el.text or "",
            namespace=int(ns_el.text) if ns_el is not None and ns_el.text else 0,
            revision_id=rev_id_el.text if rev_id_el is not None else None,
            timestamp=ts_el.text if ts_el is not None else None,
            text=text_el.text if text_el is not None else None,
        )
        elem.clear()


def classify_page(title: str, namespace: int, text: str | None) -> str:
    """person / title / category / unknown -- content-based, not just
    namespace, since person and title pages share namespace 0."""
    if namespace == 14:
        return "category"
    if namespace != 0:
        return "unknown"
    if not text:
        return "unknown"
    if "imdb.com/name/" in text or "==Film Deaths==" in text.replace(" ", ""):
        return "person"
    import re

    if re.search(r"\(\d{4}\)\s*$", title.strip()) and re.search(
        r"==\s*(Male|Female)\s+Deaths\s*==", text, re.IGNORECASE
    ):
        return "title"
    return "unknown"


def import_snapshot(
    conn, xml_path: str, *, snapshot_id: str, dump_filename: str, dump_sha256: str,
    retrieval_url: str, downloaded_at_iso: str, retrieval_method: str = "fandom_xml_dump",
) -> dict:
    """Registers the snapshot and ingests every page (namespace 0 and
    14 only -- File/Talk/User/etc are not relevant to this pipeline and
    are skipped rather than stored). Idempotent: ON CONFLICT DO NOTHING
    on (snapshot_id, cinemorgue_page_id), so a rerun after a partial
    failure resumes rather than duplicating."""
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO cinemorgue.source_snapshots (snapshot_id, dump_filename, dump_sha256, retrieval_url, "
        "retrieval_method, import_status, downloaded_at) VALUES (%s, %s, %s, %s, %s, 'running', %s) "
        "ON CONFLICT (snapshot_id) DO UPDATE SET import_status = 'running'",
        (snapshot_id, dump_filename, dump_sha256, retrieval_url, retrieval_method, downloaded_at_iso),
    )
    conn.commit()

    counts = {"person": 0, "title": 0, "category": 0, "unknown": 0, "skipped_namespace": 0}
    batch = []
    for page in stream_dump_pages(xml_path):
        if page.namespace not in (0, 14):
            counts["skipped_namespace"] += 1
            continue
        page_type = classify_page(page.title, page.namespace, page.text)
        counts[page_type] += 1
        content_sha256 = hashlib.sha256((page.text or "").encode("utf-8")).hexdigest()
        batch.append((
            snapshot_id, page.page_id, page.title, page_type, page.namespace,
            page.revision_id, page.timestamp, page.text, content_sha256,
        ))
        if len(batch) >= 500:
            _flush_batch(cur, batch)
            conn.commit()
            batch = []
    if batch:
        _flush_batch(cur, batch)
        conn.commit()

    total_pages = counts["person"] + counts["title"] + counts["category"] + counts["unknown"]
    cur.execute(
        "UPDATE cinemorgue.source_snapshots SET import_status = 'complete', page_count = %s WHERE snapshot_id = %s",
        (total_pages, snapshot_id),
    )
    conn.commit()
    return counts


def _flush_batch(cur, batch):
    psycopg2.extras.execute_values(
        cur, "INSERT INTO cinemorgue.source_pages (snapshot_id, cinemorgue_page_id, page_title, page_type, "
        "namespace, revision_id, revision_timestamp, raw_wikitext, content_sha256) VALUES %s "
        "ON CONFLICT (snapshot_id, cinemorgue_page_id) DO NOTHING", batch,
    )

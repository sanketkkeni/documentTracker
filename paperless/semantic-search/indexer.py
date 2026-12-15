"""Periodic indexer: pulls documents from paperless-ngx and embeds their content."""

import logging
import os
import threading
import time

import requests

import db
from embedders import make_embedder

log = logging.getLogger("indexer")

PAPERLESS_BASE_URL = os.getenv("PAPERLESS_BASE_URL", "http://webserver:8000").rstrip("/")
PAPERLESS_API_TOKEN = os.getenv("PAPERLESS_API_TOKEN", "")
INDEX_INTERVAL = int(os.getenv("SEMANTIC_INDEX_INTERVAL", "300"))
CHUNK_SIZE = int(os.getenv("SEMANTIC_CHUNK_SIZE", "1000"))
CHUNK_OVERLAP = max(0, CHUNK_SIZE // 10)
PAGE_SIZE = 100

_lock = threading.Lock()
_last_run: dict = {"at": None, "indexed": 0, "documents": 0, "error": None}
# Schema DDL is idempotent but expensive; run it once per process.
_schema_ready = False


def status() -> dict:
    return dict(_last_run)


def _headers() -> dict:
    return {"Authorization": f"Token {PAPERLESS_API_TOKEN}"}


def fetch_documents() -> list[dict]:
    """Page through paperless-ngx /api/documents/, newest first."""
    docs: list[dict] = []
    page = 1
    while True:
        url = (
            f"{PAPERLESS_BASE_URL}/api/documents/"
            f"?page={page}&page_size={PAGE_SIZE}"
            "&fields=id,title,content,modified"
        )
        resp = requests.get(url, headers=_headers(), timeout=120)
        resp.raise_for_status()
        body = resp.json()
        results = body.get("results", [])
        docs.extend(results)
        if not body.get("next") or not results:
            break
        page += 1
    return docs


def chunk_text(text: str, size: int, overlap: int) -> list[str]:
    text = " ".join((text or "").split())
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks = []
    start = 0
    step = max(1, size - overlap)
    while start < len(text):
        chunks.append(text[start : start + size])
        start += step
    return chunks


def _to_iso(value) -> str | None:
    return db.normalize_modified(value)


def index_all(force: bool = False) -> dict:
    """One full indexing pass. `force` re-embeds everything."""
    global _schema_ready
    if not _lock.acquire(blocking=False):
        log.warning("Indexer already running; skipping this cycle")
        return status()
    try:
        embedder = make_embedder()
        conn = db.connect()
        try:
            if not _schema_ready:
                db.init_schema(conn)
                _schema_ready = True
            known = {} if force else db.get_indexed_modified_map(conn)
            docs = fetch_documents()
            log.info("Fetched %d documents from paperless-ngx", len(docs))

            indexed = 0
            seen = {doc["id"] for doc in docs}
            for doc in docs:
                doc_id = doc["id"]
                title = doc.get("title") or ""
                modified = _to_iso(doc.get("modified"))

                if not force and doc_id in known and known[doc_id] == modified:
                    continue

                content = doc.get("content") or ""
                pieces = chunk_text(f"{title}\n\n{content}", CHUNK_SIZE, CHUNK_OVERLAP)
                if not pieces:
                    db.delete_document(conn, doc_id)
                    continue

                embeddings = embedder.embed(pieces)
                db.replace_document_chunks(conn, doc_id, title, pieces, embeddings)
                db.upsert_document(conn, doc_id, title, modified)
                indexed += 1
                log.info("Indexed document %d (%d chunks)", doc_id, len(pieces))

            # Drop documents deleted from paperless-ngx; they are never visited
            # by the loop above, so without this they stay searchable forever.
            stale = set(db.get_indexed_modified_map(conn)) - seen
            for doc_id in stale:
                db.delete_document(conn, doc_id)
                log.info("Removed document %d (no longer in paperless-ngx)", doc_id)

            total = db.count_documents(conn)
            log.info("Indexed %d document(s); %d total in store", indexed, total)
            _last_run.update(
                at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                indexed=indexed,
                documents=total,
                error=None,
            )
            return status()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - keep the loop alive
        log.exception("Indexing pass failed")
        _last_run.update(
            at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), error=str(exc)
        )
        return status()
    finally:
        _lock.release()


def run_forever() -> None:
    while True:
        index_all()
        time.sleep(INDEX_INTERVAL)


def start_background() -> None:
    threading.Thread(target=run_forever, daemon=True, name="indexer").start()

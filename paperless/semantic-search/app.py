"""Semantic search service for paperless-ngx."""

import logging
import os
import time

import requests
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import db
import indexer
import pipeline
from embedders import make_embedder

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)

PAPERLESS_PUBLIC_URL = os.getenv("PAPERLESS_PUBLIC_URL", "http://localhost:8000").rstrip("/")

# Internal base URL, used to validate the user's Paperless session.
PAPERLESS_BASE_URL = os.getenv("PAPERLESS_BASE_URL", "http://webserver:8000").rstrip("/")

# Off by default so local development and the tests need no credentials. The
# cloud deployment turns it on: the search UI then reuses the paperless-ngx
# session cookie, which works because both are served from the same host.
REQUIRE_SESSION_AUTH = os.getenv("REQUIRE_SESSION_AUTH", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

AUTH_TIMEOUT_SECONDS = 10

_LOGIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Sign in required</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 32rem; margin: 4rem auto;
         padding: 0 1rem; line-height: 1.55; }
  a { color: #2563eb; }
</style>
</head>
<body>
  <h1>Sign in required</h1>
  <p>This page uses your Paperless-ngx login. Sign in there first, then come
     back &mdash; no separate account is needed.</p>
  <p><a href="/accounts/login/">Go to the Paperless-ngx login</a></p>
</body>
</html>"""


def session_cookie(cookie_header: str) -> str:
    """Extract only `sessionid=...` from a Cookie header.

    Forwarding the whole header to paperless would pass unrelated cookies along;
    the auth check only needs the session id.
    """
    for part in (cookie_header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip() == "sessionid":
            return f"sessionid={value.strip()}"
    return ""


def session_is_valid(cookie_header: str) -> bool:
    """True when paperless-ngx accepts this session cookie.

    Asking paperless itself avoids duplicating its auth logic: /api/profile/
    returns 200 only for a live, authenticated session.
    """
    cookie = session_cookie(cookie_header)
    if not cookie:
        return False
    try:
        resp = requests.get(
            f"{PAPERLESS_BASE_URL}/api/profile/",
            headers={"Cookie": cookie},
            timeout=AUTH_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        return False
    return resp.status_code == 200


def fetch_profile(cookie_header: str) -> dict | None:
    """The paperless profile for this session, or None when unauthenticated.

    Returns `{}` for a 200 with an unreadable body: the session is valid but the
    caller cannot be assumed to be a superuser.
    """
    cookie = session_cookie(cookie_header)
    if not cookie:
        return None
    try:
        resp = requests.get(
            f"{PAPERLESS_BASE_URL}/api/profile/",
            headers={"Cookie": cookie},
            timeout=AUTH_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return {}


# How long a user's permitted-document set is reused before it is re-read.
_ALLOWED_TTL = 60.0
# cookie -> (expiry, ids). Small and short-lived: it only smooths the 5s
# pipeline poll and back-to-back searches over the same session.
_allowed_cache: dict[str, tuple[float, frozenset[int]]] = {}


def fetch_allowed_doc_ids(cookie: str) -> set[int]:
    """The document ids this session may see, according to paperless-ngx.

    `/api/documents/` already applies ownership and guardian permissions, so the
    ids it returns are exactly the ones the user is allowed to open. Fails
    closed: any error returns an empty set, so a search can never degrade into
    showing the whole archive.
    """
    ids: set[int] = set()
    url = f"{PAPERLESS_BASE_URL}/api/documents/?fields=id&page_size=100"
    while url:
        try:
            resp = requests.get(
                url,
                headers={"Cookie": cookie},
                timeout=AUTH_TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            return set()
        if resp.status_code != 200:
            return set()
        body = resp.json()
        ids.update(item["id"] for item in body.get("results", []))
        url = body.get("next") or None
    return ids


def allowed_doc_ids(request: Request) -> set[int] | None:
    """Ids the requesting user may read, or None when auth is disabled.

    None means "do not filter": local development runs with REQUIRE_SESSION_AUTH
    off and a single user, so it keeps the original unfiltered behaviour.
    """
    if not REQUIRE_SESSION_AUTH:
        return None

    cookie = getattr(request.state, "session_cookie", "")
    if not cookie:
        return set()

    now = time.monotonic()
    cached = _allowed_cache.get(cookie)
    if cached and cached[0] > now:
        return set(cached[1])

    ids = fetch_allowed_doc_ids(cookie)
    if len(_allowed_cache) > 64:
        _allowed_cache.clear()
    _allowed_cache[cookie] = (now + _ALLOWED_TTL, frozenset(ids))
    return ids


def _recount(entries: list[dict]) -> dict:
    counts = {"ocr": 0, "title": 0, "queued": 0, "failed": 0, "done": 0}
    for entry in entries:
        counts[entry["phase"]] = counts.get(entry["phase"], 0) + 1
    return counts


app = FastAPI(title="paperless semantic search")


@app.middleware("http")
async def require_paperless_session(request: Request, call_next):
    """Reject requests that do not carry a valid Paperless session."""
    if not REQUIRE_SESSION_AUTH:
        return await call_next(request)
    cookie_header = request.headers.get("cookie", "")
    if not await run_in_threadpool(session_is_valid, cookie_header):
        return HTMLResponse(_LOGIN_PAGE, status_code=401)
    # Kept so the handlers can ask paperless which documents this user may read.
    request.state.session_cookie = cookie_header
    return await call_next(request)


@app.on_event("startup")
def _startup() -> None:
    indexer.start_background()


@app.get("/")
def home() -> FileResponse:
    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "index.html"))


@app.get("/health")
def health() -> dict:
    return {"status": "ok", **indexer.status()}


@app.get("/search")
def search(
    request: Request,
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=100),
) -> dict:
    allowed = allowed_doc_ids(request)
    if allowed is not None and not allowed:
        # Nothing is visible to this user, so skip the embedding call entirely.
        return {"query": q, "count": 0, "results": []}

    embedder = make_embedder()
    query_embedding = embedder.embed([q])[0]

    conn = db.connect()
    try:
        results = db.search(
            conn,
            query_embedding,
            top_k=max(limit * 3, 30),
            allowed_docs=sorted(allowed) if allowed is not None else None,
        )
    finally:
        conn.close()

    for r in results:
        r["url"] = f"{PAPERLESS_PUBLIC_URL}/documents/{r['id']}/details"

    return {"query": q, "count": len(results[:limit]), "results": results[:limit]}


@app.post("/reindex")
def reindex(request: Request, full: bool = False) -> dict:
    # A full pass embeds every document, which costs API quota. When auth is on,
    # only a superuser may trigger it; ordinary users can still search.
    if REQUIRE_SESSION_AUTH:
        profile = fetch_profile(getattr(request.state, "session_cookie", ""))
        if not profile or not profile.get("is_superuser"):
            return JSONResponse(
                {"error": "reindex requires a superuser session"}, status_code=403
            )
    return indexer.index_all(force=full)


@app.get("/pipeline/status")
def pipeline_status(request: Request) -> dict:
    result = pipeline.status()
    allowed = allowed_doc_ids(request)
    if allowed is not None:
        docs = [e for e in result.get("documents", []) if e["id"] in allowed]
        result["documents"] = docs
        result["counts"] = _recount(docs)
    return result


@app.get("/pipeline/runs")
def pipeline_runs(request: Request, limit: int = Query(50, ge=1, le=200)) -> dict:
    conn = db.connect()
    try:
        runs = db.recent_runs(conn, limit=limit)
    finally:
        conn.close()
    allowed = allowed_doc_ids(request)
    if allowed is not None:
        runs = [r for r in runs if r["doc_id"] in allowed]
    return {"runs": runs}


@app.get("/pipeline")
def pipeline_page() -> FileResponse:
    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "pipeline.html"))

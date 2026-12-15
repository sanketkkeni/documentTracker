"""Gemini API key-pool proxy.

Sits between paperless-gpt / semantic-search and generativelanguage.googleapis.com.
Owns a list of API keys and rotates to the next one when a key runs out of quota,
so callers never see a 429 and never have to be restarted.

Quota is tracked per bucket: "<line>:<model>", where line is "generation"
(OCR/title) or "embedding", because Google meters free-tier quota per model per
day, not per key alone. A key out of `gemini-3.8-flash` generation quota still
serves `gemini-3.5-flash-lite`, and embeddings are a separate allowance.
Per-minute limits are distinguished from per-day limits so a transient 429 does
not park a key for the day.
"""

import asyncio
import hmac
import json
import logging
import os
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

UPSTREAM_BASE = os.getenv(
    "UPSTREAM_BASE", "https://generativelanguage.googleapis.com"
).rstrip("/")
KEYS_FILE = os.getenv("KEYS_FILE", "/secrets/gemini.api")
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "300"))

# Shared secret that callers must present to use the proxy (via the same
# x-goog-api-key / key field they already send). Empty disables the check, which
# is what the tests and bare local runs rely on. This is defence in depth: the
# container is internal-only, but an unauthenticated relay to a paid API is one
# mis-published port away from abuse.
KEYPOOL_TOKEN = os.getenv("KEYPOOL_TOKEN", "").strip()

PACIFIC = ZoneInfo("America/Los_Angeles")

# Statuses that mean "this key cannot serve this request, try another key".
#
# 503 is included deliberately. It is Google-side capacity ("this model is
# currently experiencing high demand") and is not key-specific, but it is also
# not permanent: retrying the same key a second later usually fails again. The
# 5 keys are separate projects, so a different key often succeeds immediately.
# Leaving 503 out meant a single unlucky key could fail the document forever.
ROTATE_STATUSES = {400, 401, 403, 429, 503}
QUOTA_MARKERS = ("resource_exhausted", "quota", "rate limit", "limit exceeded")

log = logging.getLogger("keypool")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)


class KeyPool:
    """Key list + rotation state, tracked per bucket. Thread-safe; keys reload on mtime.

    A bucket is "<line>:<model>" because Google meters free-tier quota per
    model, not per API line alone: an exhausted `gemini-3.8-flash` key still
    serves `gemini-3.5-flash-lite`, and embeddings have their own allowance.
    Tracking one counter per line would park a key for a model it can still
    serve, and with every key parked the whole pipeline stalls.

    `mark_exhausted` is for per-day limits (cleared at midnight Pacific).
    `skip` is for per-minute limits and other transient rejections: it rotates
    for the current request without removing the key from rotation.
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._keys: list[str] = []
        self._mtime: float | None = None
        self._state: dict[str, dict] = {}

    def keys(self) -> list[str]:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return self._keys
        if mtime == self._mtime:
            return self._keys
        try:
            with open(self.path, encoding="utf-8") as fh:
                keys = [
                    line.strip()
                    for line in fh
                    if line.strip() and not line.lstrip().startswith("#")
                ]
        except OSError as exc:
            log.error("cannot read keys file %s: %s", self.path, exc)
            return self._keys
        self._keys = keys
        self._mtime = mtime
        log.info("loaded %d key(s) from %s", len(keys), self.path)
        return keys

    def _state_for(self, bucket: str) -> dict:
        """Per-bucket rotation state, created on first use."""
        state = self._state.get(bucket)
        if state is None:
            state = {"index": 0, "exhausted": set(), "day": None}
            self._state[bucket] = state
        return state

    def _reset_if_new_day(self, bucket: str) -> dict:
        today = datetime.now(PACIFIC).date()
        state = self._state_for(bucket)
        if state["day"] != today:
            state["day"] = today
            state["exhausted"] = set()
            state["index"] = 0
        return state

    def current_index(self, bucket: str, exclude: set[int] | None = None) -> int | None:
        with self._lock:
            state = self._reset_if_new_day(bucket)
            total = len(self._keys)
            if not total:
                return None
            for step in range(total):
                idx = (state["index"] + step) % total
                if idx in state["exhausted"]:
                    continue
                if exclude and idx in exclude:
                    continue
                state["index"] = idx
                return idx
            return None

    def mark_exhausted(self, bucket: str, index: int) -> None:
        with self._lock:
            state = self._reset_if_new_day(bucket)
            state["exhausted"].add(index)
            total = len(self._keys)
            if total:
                state["index"] = (index + 1) % total
            log.warning(
                "key #%d out for the day on %s (%d/%d used)",
                index + 1,
                bucket,
                len(state["exhausted"]),
                total,
            )

    def skip(self, bucket: str, index: int) -> None:
        """Move past a key for this request without marking it out for the day."""
        with self._lock:
            state = self._reset_if_new_day(bucket)
            total = len(self._keys)
            if total:
                state["index"] = (index + 1) % total

    def snapshot(self) -> dict:
        self.keys()
        with self._lock:
            buckets = {}
            for bucket in self._state:
                state = self._reset_if_new_day(bucket)
                buckets[bucket] = {
                    "current": state["index"] + 1 if self._keys else None,
                    "exhausted": sorted(i + 1 for i in state["exhausted"]),
                }
            return {"keys": len(self._keys), "buckets": buckets}


pool = KeyPool(KEYS_FILE)
app = FastAPI(title="gemini keypool")


class ModelList:
    """Ordered OCR model fallback list. Reloads on mtime, like KeyPool.keys().

    The first entry is the primary. The rest are tried in order when the
    primary fails on every key, so a model Google is struggling with degrades
    to the next one instead of stalling the document queue.
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._models: list[str] = []
        self._mtime: float | None = None

    def models(self) -> list[str]:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return self._models
        if mtime == self._mtime:
            return self._models
        try:
            with open(self.path, encoding="utf-8") as fh:
                models = [
                    line.strip()
                    for line in fh
                    if line.strip() and not line.lstrip().startswith("#")
                ]
        except OSError as exc:
            log.error("cannot read models file %s: %s", self.path, exc)
            return self._models
        self._models = models
        self._mtime = mtime
        log.info("loaded %d OCR model(s) from %s", len(models), self.path)
        return models

    def primary(self) -> str | None:
        models = self.models()
        return models[0] if models else None

    def chain(self, requested: str) -> list[str]:
        """Models to try for this request.

        Only the primary expands into a chain. Any other model (the title model,
        for instance) is used as-is: a title request must not be silently served
        by a vision model just because the OCR list says so.
        """
        models = self.models()
        if not models or models[0] != requested:
            return [requested]
        return models


models_file = os.getenv("VISION_MODELS_FILE", "/secrets/gemini-ocr-models.api")
model_list = ModelList(models_file)

# The model that served the most recent successful request, per quota line.
_last_used: dict[str, str] = {}

# The model that served the most recent OCR request, kept apart from
# _last_used["generation"] on purpose. OCR and title are both generateContent
# on the "generation" line, and paperless-gpt runs the title a second after the
# OCR, so a shared slot always ends up holding the *title* model. The pipeline
# page labels it "OCR model", so it must not be whatever ran last on that line.
# Only a request for the primary model counts as OCR: the title model is not in
# the chain, so it is never the primary and can never claim this slot.
_last_vision: str | None = None

# The model that served the most recent title call: a generation request for a
# model other than the OCR primary. Tracked separately so the title call cannot
# overwrite _last_vision, and so the pipeline can record the model that actually
# produced each phase (the title model is LLM_MODEL, not VISION_LLM_MODEL).
_last_title: str | None = None

# Which key (1-based, i.e. its line number in gemini.api) served each of the
# above. The caller records it per run so a quota problem can be traced to a
# project — the same reason _last_used exists, one level deeper.
_last_key: dict[str, int] = {}
_last_vision_key: int | None = None
_last_title_key: int | None = None


def classify(path: str) -> str:
    lowered = path.lower()
    if ":embedcontent" in lowered or ":batchembedcontents" in lowered:
        return "embedding"
    return "generation"


def model_from_path(path: str) -> str:
    """Extract the model id from a Gemini path.

    `v1beta/models/gemini-3.8-flash:generateContent` -> `gemini-3.8-flash`.

    Google meters free-tier quota per model, so rotation has to be tracked per
    model: a key out of `gemini-3.8-flash` quota still serves
    `gemini-3.5-flash-lite`.
    """
    cleaned = normalize_path(path).split(":", 1)[0]
    return cleaned.rsplit("/", 1)[-1] or "unknown"


def replace_model_in_path(path: str, model: str) -> str:
    """Point a Gemini path at a different model, keeping the method suffix.

    `v1beta/models/gemini-3.8-flash:generateContent` + `gemini-3.7-flash`
      -> `/v1beta/models/gemini-3.7-flash:generateContent`
    """
    normalized = normalize_path(path)
    head, sep, method = normalized.partition(":")
    prefix = head.rsplit("/", 1)[0]
    rebuilt = f"{prefix}/{model}"
    return f"{rebuilt}{sep}{method}" if sep else rebuilt


def bucket_for(path: str) -> str:
    return f"{classify(path)}:{model_from_path(path)}"


# A part counts as real content if it carries any of these.
CONTENT_KEYS = ("text", "functionCall", "inlineData", "executableCode")


def _part_has_content(part: dict) -> bool:
    for key in CONTENT_KEYS:
        if key not in part:
            continue
        value = part[key]
        if isinstance(value, str):
            if value.strip():
                return True
        elif value is not None:
            return True
    return False


def empty_candidate(resp: httpx.Response) -> tuple[bool, str]:
    """Detect a 200 response that carries no usable content.

    Google can answer 200 OK with a candidate whose parts are empty, or with an
    empty candidate list. paperless-gpt then fails the page outright, so without
    this the next model is never tried — a model that is reachable but useless
    for a page would be worse than one that is merely busy.

    Returns (is_empty, finish_reason). finish_reason is "" when absent.

    Deliberately narrow so nothing else is misread as empty:
      * only 200 with a JSON content type;
      * requires a top-level "candidates" key, so embedding responses (which
        have none) and error bodies are never treated as empty.
    """
    if resp.status_code != 200:
        return False, ""
    if "json" not in (resp.headers.get("content-type") or "").lower():
        return False, ""

    try:
        payload = json.loads(resp.content)
    except (ValueError, TypeError):
        return False, ""

    if not isinstance(payload, dict) or "candidates" not in payload:
        return False, ""

    candidates = payload.get("candidates") or []
    if not isinstance(candidates, list) or not candidates:
        return True, ""

    finish = ""
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        finish = finish or str(candidate.get("finishReason") or "")
        parts = (candidate.get("content") or {}).get("parts") or []
        if any(
            isinstance(part, dict) and _part_has_content(part) for part in parts
        ):
            return False, finish

    return True, finish


def normalize_path(path: str) -> str:
    """Accept /v1beta/..., /v1/... or a bare path and produce a versioned path."""
    cleaned = "/" + path.lstrip("/")
    if cleaned.startswith("/v1beta/") or cleaned.startswith("/v1/"):
        return cleaned
    return "/v1beta" + cleaned


def is_quota_error(status: int, body: bytes) -> bool:
    if status == 429:
        return True
    if status != 403:
        return False
    text = body[:2000].decode("utf-8", "ignore").lower()
    return any(marker in text for marker in QUOTA_MARKERS)


def classify_quota(body: bytes) -> str:
    """Classify a 429 body as 'daily', 'minute', or 'unknown'.

    Google's 429 payload names the exact quota that fired in
    `details[].violations[].quotaId`, e.g.:

      GenerateRequestsPerDayPerProjectPerModel-FreeTier
      GenerateRequestsPerMinutePerProjectPerModel-FreeTier

    A per-minute limit clears in ~a minute and must NOT park a key for the day;
    a per-day limit is out until midnight Pacific. `retryDelay` is a fallback
    when `quotaId` cannot be read: hours = daily, seconds = minute.
    """
    try:
        data = json.loads(body.decode("utf-8", "ignore"))
    except (ValueError, UnicodeDecodeError):
        return "unknown"

    for detail in data.get("error", {}).get("details", []):
        if "QuotaFailure" not in str(detail.get("@type", "")):
            continue
        for violation in detail.get("violations", []):
            quota_id = str(violation.get("quotaId", ""))
            if quota_id:
                if "PerMinute" in quota_id:
                    return "minute"
                if "PerDay" in quota_id:
                    return "daily"

    for detail in data.get("error", {}).get("details", []):
        if "RetryInfo" in str(detail.get("@type", "")):
            raw = detail.get("retryDelay", "")
            if raw.endswith("s"):
                try:
                    seconds = int(raw[:-1])
                except ValueError:
                    break
                if seconds >= 3600:
                    return "daily"
                return "minute"

    return "unknown"


def token_ok(presented: str) -> bool:
    """True when the caller may use the proxy (empty KEYPOOL_TOKEN disables)."""
    if not KEYPOOL_TOKEN:
        return True
    return hmac.compare_digest(presented or "", KEYPOOL_TOKEN)


@app.get("/health")
def health() -> dict:
    models = model_list.models()
    return {
        "status": "ok",
        **pool.snapshot(),
        "vision": {
            "primary": models[0] if models else None,
            "fallback": models[1:] if len(models) > 1 else [],
            "last_used": _last_used.get("generation"),
            "last_ocr": _last_vision,
            "last_title": _last_title,
            "last_ocr_key": _last_vision_key,
            "last_title_key": _last_title_key,
        },
    }


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(request: Request, path: str) -> Response:
    global _last_vision, _last_title, _last_vision_key, _last_title_key

    presented = (
        request.headers.get("x-goog-api-key")
        or request.query_params.get("key")
        or ""
    )
    if not token_ok(presented):
        return JSONResponse(
            status_code=401, content={"error": "invalid keypool token"}
        )

    keys = pool.keys()
    if not keys:
        return JSONResponse(
            status_code=503,
            content={"error": f"keypool has no keys (check {KEYS_FILE})"},
        )

    line = classify(path)
    requested = model_from_path(path)
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in {"host", "content-length", "x-goog-api-key"}
    }
    params = [(k, v) for k, v in request.query_params.multi_items() if k != "key"]

    # Only the primary model expands into a fallback chain; see ModelList.chain.
    chain = model_list.chain(requested) if line == "generation" else [requested]
    # A request for the primary model is an OCR call; any other generation
    # request (the title model) is a title call. Both must be attributed
    # separately, otherwise a title call a second after the OCR would claim the
    # model and key the pipeline reports for OCR. See _last_vision/_last_title.
    primary = model_list.primary()
    is_ocr_request = line == "generation" and primary is not None and requested == primary
    is_title_request = (
        line == "generation" and primary is not None and requested != primary
    )

    last: httpx.Response | None = None

    async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT) as client:
        for position, model in enumerate(chain):
            bucket = f"{line}:{model}"
            target = UPSTREAM_BASE + replace_model_in_path(path, model)
            tried: set[int] = set()

            while len(tried) < len(keys):
                index = pool.current_index(bucket, exclude=tried)
                if index is None:
                    break
                tried.add(index)

                call_headers = {**headers, "x-goog-api-key": keys[index]}
                call_params = [*params, ("key", keys[index])]

                try:
                    resp = await client.request(
                        request.method,
                        target,
                        headers=call_headers,
                        params=call_params,
                        content=body,
                    )
                except httpx.HTTPError as exc:
                    log.error(
                        "upstream request failed via key #%d on %s: %s",
                        index + 1,
                        bucket,
                        exc,
                    )
                    last = None
                    continue

                if resp.status_code == 503:
                    # Capacity error, not a key problem. Give it one quick retry
                    # on the same key, then fall through to rotation so another
                    # project gets a chance: a 503 is often per-project.
                    await asyncio.sleep(1)
                    try:
                        resp = await client.request(
                            request.method,
                            target,
                            headers=call_headers,
                            params=call_params,
                            content=body,
                        )
                    except httpx.HTTPError as exc:
                        log.error(
                            "upstream retry failed via key #%d on %s: %s",
                            index + 1,
                            bucket,
                            exc,
                        )
                        last = None
                        continue

                if resp.status_code in ROTATE_STATUSES:
                    if resp.status_code == 503:
                        # Still unavailable after the retry: try a different key.
                        pool.skip(bucket, index)
                        log.warning(
                            "key #%d: model busy (503) on %s; trying next key",
                            index + 1,
                            bucket,
                        )
                    elif is_quota_error(resp.status_code, resp.content):
                        kind = classify_quota(resp.content)
                        if kind == "minute":
                            # Per-minute limit: clears shortly. Rotate for this
                            # request only, but do not park the key for the day.
                            pool.skip(bucket, index)
                            log.info(
                                "key #%d hit a per-minute limit on %s; trying next key",
                                index + 1,
                                bucket,
                            )
                        else:
                            # Per-day quota: out until midnight Pacific.
                            pool.mark_exhausted(bucket, index)
                    else:
                        pool.skip(bucket, index)
                        log.warning(
                            "key #%d rejected request (%d) on %s; trying next key",
                            index + 1,
                            resp.status_code,
                            bucket,
                        )
                    last = resp
                    continue

                is_empty, finish = empty_candidate(resp)
                if is_empty:
                    # An empty 200 is a property of (model, page), not of this
                    # key: another key would repeat the same expensive OCR call
                    # and get the same nothing. Skip the rest of the keys and go
                    # straight to the next model, which may transcribe it fine.
                    log.warning(
                        "model %s returned 200 with no content via key #%d "
                        "(finishReason=%s); trying next model",
                        model,
                        index + 1,
                        finish or "absent",
                    )
                    last = resp
                    break

                suffix = ", fallback" if position else ""
                log.info(
                    "%s %s -> %d (key #%d, %s%s)",
                    request.method,
                    replace_model_in_path(path, model),
                    resp.status_code,
                    index + 1,
                    bucket,
                    suffix,
                )
                _last_used[line] = model
                _last_key[line] = index + 1
                if is_ocr_request:
                    _last_vision = model
                    _last_vision_key = index + 1
                elif is_title_request:
                    _last_title = model
                    _last_title_key = index + 1
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type"),
                )

            if position + 1 < len(chain):
                log.warning(
                    "%s failed on all %d key(s); falling back to %s",
                    bucket,
                    len(tried),
                    chain[position + 1],
                )

    if last is not None:
        return Response(
            content=last.content,
            status_code=last.status_code,
            media_type=last.headers.get("content-type"),
        )
    return JSONResponse(
        status_code=503,
        content={"error": "all keys failed or are exhausted"},
    )

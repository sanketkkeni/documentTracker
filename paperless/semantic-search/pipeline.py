"""Live pipeline status: what each document is doing right now.

paperless-gpt's own activity page marks a run `completed` as soon as OCR ends,
then generates the title with no record at all. That leaves the title phase
invisible, and the page looks idle for minutes at a time.

This module reconstructs both phases from two sources it can read without
changing either service:

  * paperless-ngx document tags — `ocr-title` means "in the pipeline",
    `ocr-title-done` means "finished".
  * paperless-gpt `/api/ocr/runs` — per-document OCR start/finish timestamps.

A document holding `ocr-title` whose latest run is already `completed` is in
the title phase: OCR is done, the title call is still running. That gap is
exactly what the activity page hides.
"""

import logging
import os
import time
from collections import deque
from datetime import datetime, timezone

import requests

import db

log = logging.getLogger("pipeline")

PAPERLESS_BASE_URL = os.getenv("PAPERLESS_BASE_URL", "http://webserver:8000").rstrip("/")
PAPERLESS_API_TOKEN = os.getenv("PAPERLESS_API_TOKEN", "")
PAPERLESS_GPT_BASE_URL = os.getenv(
    "PAPERLESS_GPT_BASE_URL", "http://paperless-gpt:8080"
).rstrip("/")
KEYPOOL_BASE_URL = os.getenv("KEYPOOL_BASE_URL", "http://keypool:8091").rstrip("/")

TRIGGER_TAG = "ocr-title"
DONE_TAG = "ocr-title-done"

# Rolling window for the ETA averages.
SAMPLE_SIZE = 10

# A title applied this long after OCR finished is not a title duration: it is
# almost certainly a later edit to the document.
MAX_TITLE_SECONDS = 3600.0

_ocr_seconds: deque[float] = deque(maxlen=SAMPLE_SIZE)
# Title duration is not reported anywhere, so it is derived from the document's
# `modified` timestamp (set when paperless-ngx applies the new title) minus the
# OCR finish time.
_title_seconds: deque[float] = deque(maxlen=SAMPLE_SIZE)
# Seconds per OCRed page, learned from finished runs that recorded a page total.
# Used to estimate the remaining time of an in-flight document when the live
# job's own pace is not yet meaningful (e.g. no page finished yet).
_ocr_seconds_per_page: deque[float] = deque(maxlen=SAMPLE_SIZE)
# Runs already counted, so a 5s refresh loop does not weight the average by
# how often it happened to poll.
_counted_runs: set[str] = set()
_counted_titles: set[int] = set()

_state: dict = {"checked_at": None, "error": None}

# The history write is wrapped separately so a DB problem cannot blank the live
# page, and the schema is created once per process rather than on every poll.
_schema_ready = False


def record_history(docs: list[dict], tag_names: dict[int, str], runs: list[dict], vision: dict | None) -> None:
    """Persist run history. Logged failures only; the page must still render."""
    global _schema_ready
    try:
        conn = db.connect()
    except Exception as exc:  # noqa: BLE001 - history is not worth a 500
        log.warning("cannot reach vectordb for run history: %s", exc)
        return
    try:
        if not _schema_ready:
            db.init_schema(conn)
            _schema_ready = True
        persist_runs(conn, docs, tag_names, runs, vision)
    except Exception as exc:  # noqa: BLE001
        log.warning("cannot record run history: %s", exc)
    finally:
        conn.close()


def _headers() -> dict:
    return {"Authorization": f"Token {PAPERLESS_API_TOKEN}"}


def fetch_documents() -> list[dict]:
    """All documents, with their tag ids."""
    docs: list[dict] = []
    page = 1
    while True:
        url = (
            f"{PAPERLESS_BASE_URL}/api/documents/"
            f"?page={page}&page_size=100"
            "&fields=id,title,tags,modified,created,"
            "original_file_name,archived_file_name"
        )
        resp = requests.get(url, headers=_headers(), timeout=60)
        resp.raise_for_status()
        body = resp.json()
        results = body.get("results", [])
        docs.extend(results)
        if not body.get("next") or not results:
            break
        page += 1
    return docs


def fetch_tag_names() -> dict[int, str]:
    resp = requests.get(
        f"{PAPERLESS_BASE_URL}/api/tags/?page_size=200&fields=id,name",
        headers=_headers(),
        timeout=60,
    )
    resp.raise_for_status()
    return {t["id"]: t["name"] for t in resp.json().get("results", [])}


def fetch_runs(limit: int = 100) -> list[dict]:
    """paperless-gpt OCR runs, newest first. Empty if the service is unreachable."""
    try:
        resp = requests.get(
            f"{PAPERLESS_GPT_BASE_URL}/api/ocr/runs?limit={limit}", timeout=30
        )
        resp.raise_for_status()
        return resp.json().get("runs", [])
    except (requests.RequestException, ValueError) as exc:
        log.warning("cannot read paperless-gpt runs: %s", exc)
        return []


def fetch_live_job(job_id: str) -> dict | None:
    """Live page counters for one in-flight OCR job.

    `/api/ocr/runs` only writes `pages_done`/`total_pages` when a run ends, so
    it cannot show mid-run progress. paperless-gpt's in-memory job store does:
    the worker bumps `pages_done` after every OCRed page, and `total_pages` is
    set before the page loop starts. That is the only real progress signal
    available, so it is what the page uses instead of a time guess.

    Best-effort: returns None when the job has already been evicted from the
    in-memory store (finished runs are pruned) or paperless-gpt is unreachable,
    so the caller falls back to the time-based estimate.
    """
    if not job_id:
        return None
    try:
        resp = requests.get(
            f"{PAPERLESS_GPT_BASE_URL}/api/jobs/ocr/{job_id}", timeout=10
        )
        resp.raise_for_status()
        job = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.debug("cannot read live OCR job %s: %s", job_id, exc)
        return None
    return job if isinstance(job, dict) else None


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _seconds_since(value, now: datetime) -> float | None:
    parsed = _parse(value)
    if parsed is None:
        return None
    return max(0.0, (now - parsed).total_seconds())


def latest_runs_by_document(runs: list[dict]) -> dict[int, dict]:
    """The newest run per document (runs arrive newest-first)."""
    latest: dict[int, dict] = {}
    for run in runs:
        doc_id = run.get("document_id")
        if doc_id is None or doc_id in latest:
            continue
        latest[doc_id] = run
    return latest


def derive_phase(doc: dict, tag_names: dict[int, str], run: dict | None) -> str:
    """One of: done, ocr, title, queued, failed, idle."""
    names = {tag_names.get(t, "") for t in doc.get("tags", [])}
    if DONE_TAG in names:
        return "done"
    if TRIGGER_TAG not in names:
        return "idle"
    if run is None:
        return "queued"
    status = str(run.get("status", "")).lower()
    if status == "in_progress":
        return "ocr"
    if status == "failed":
        return "failed"
    # Run completed, but the completion tag has not been applied yet, so the
    # title call is still in flight.
    return "title"


def _mean(values: deque[float]) -> float | None:
    return sum(values) / len(values) if values else None


# A running phase never reads 100%: without a page signal the progress bar is a
# time guess, and pinning it at full while the model is still working is the bug
# this replaces. Overruns are reported through `over_by` instead.
PROGRESS_CAP = 0.95


def _page_estimate(elapsed, pages_done, total_pages, per_page_mean):
    """(progress, remaining) from real page counters, or (None, None).

    Uses the document's own pace (elapsed / pages done) so a dense or sparse
    page corrects the estimate as it lands; falls back to the archive-wide
    per-page average before the first page finishes.
    """
    if not pages_done or not total_pages or pages_done > total_pages:
        if total_pages and not pages_done and per_page_mean:
            # Nothing OCRed yet, but the total is known: a page-count estimate
            # is still better than nothing.
            return 0.0, max(0.0, per_page_mean * total_pages - (elapsed or 0.0))
        return None, None

    progress = pages_done / total_pages
    rate = elapsed / pages_done if elapsed else per_page_mean
    if rate is None:
        return progress, None
    return progress, max(0.0, rate * (total_pages - pages_done))


def _time_estimate(elapsed, eta):
    """(progress, remaining, over_by) from elapsed vs a learned average."""
    if elapsed is None or not eta:
        return None, None, None
    if elapsed > eta:
        return PROGRESS_CAP, 0.0, elapsed - eta
    return min(PROGRESS_CAP, elapsed / eta), eta - elapsed, None


def _estimate(phase, elapsed, pages_done, total_pages, per_page_mean, eta):
    """Progress, remaining seconds and overrun for one pipeline entry."""
    if phase == "queued":
        # Nothing has started, so the estimate is the whole run.
        return (0.0 if eta else None), eta, None
    if phase == "ocr":
        # Pages are only a live signal *during* OCR. A finished run records
        # `pages_done == total_pages`, so applying this to the title phase would
        # read 100% for the whole title call — the bug this replaces.
        progress, remaining = _page_estimate(
            elapsed, pages_done, total_pages, per_page_mean
        )
        if progress is not None:
            return progress, remaining, None
        return _time_estimate(elapsed, eta)
    if phase == "title":
        return _time_estimate(elapsed, eta)
    return None, None, None


def compute(
    docs: list[dict],
    tag_names: dict[int, str],
    runs: list[dict],
    now: datetime | None = None,
    live_jobs: dict[str, dict] | None = None,
) -> dict:
    """Pure phase derivation. Returns one entry per document in the pipeline.

    `live_jobs` maps a paperless-gpt job id to its live job payload (which
    carries `pages_done`/`total_pages` while the run is in flight); it is what
    turns progress into a page count instead of a time guess.
    """
    now = now or datetime.now(timezone.utc)
    latest = latest_runs_by_document(runs)
    live_jobs = live_jobs or {}

    ocr_eta = _mean(_ocr_seconds)
    title_eta = _mean(_title_seconds)
    per_page_mean = _mean(_ocr_seconds_per_page)

    entries = []
    for doc in docs:
        run = latest.get(doc["id"])
        phase = derive_phase(doc, tag_names, run)
        if phase == "idle":
            continue

        elapsed = None
        started = None
        if phase == "ocr" and run:
            started = run.get("started_at")
            elapsed = _seconds_since(started, now)
        elif phase == "title" and run:
            # The title call begins when OCR finishes.
            started = run.get("finished_at")
            elapsed = _seconds_since(started, now)

        eta = None
        if phase == "ocr":
            eta = ocr_eta
        elif phase == "title":
            eta = title_eta
        elif phase == "queued":
            eta = (ocr_eta or 0) + (title_eta or 0) or None

        live = live_jobs.get(str((run or {}).get("job_id") or "")) or {}
        pages_done = live.get("pages_done") or (run or {}).get("pages_done") or 0
        total_pages = live.get("total_pages") or (run or {}).get("total_pages") or 0

        progress, remaining, over_by = _estimate(
            phase, elapsed, pages_done, total_pages, per_page_mean, eta
        )

        entries.append(
            {
                "id": doc["id"],
                "title": doc.get("title") or f"Document {doc['id']}",
                "phase": phase,
                "started_at": started,
                "elapsed": elapsed,
                "eta": eta,
                "run_status": (run or {}).get("status"),
                "pages_done": pages_done,
                "total_pages": total_pages,
                "progress": progress,
                "remaining": remaining,
                "over_by": over_by,
            }
        )

    order = {"ocr": 0, "title": 1, "queued": 2, "failed": 3, "done": 4}
    entries.sort(key=lambda e: (order[e["phase"]], e["id"]))

    return {
        "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "error": None,
        "counts": _counts(entries),
        "averages": {
            "ocr_seconds": ocr_eta,
            "title_seconds": title_eta,
            "ocr_per_page_seconds": per_page_mean,
            "ocr_samples": len(_ocr_seconds),
            "title_samples": len(_title_seconds),
            "page_samples": len(_ocr_seconds_per_page),
        },
        "documents": entries,
    }


def _counts(entries: list[dict]) -> dict:
    counts = {"ocr": 0, "title": 0, "queued": 0, "failed": 0, "done": 0}
    for entry in entries:
        counts[entry["phase"]] = counts.get(entry["phase"], 0) + 1
    return counts


def _observe(docs: list[dict], tag_names: dict[int, str], runs: list[dict], now: datetime) -> None:
    """Update the running averages, counting each run/document at most once.

    A 5s refresh loop would otherwise weight the averages by polling frequency:
    the same historical run would be re-appended on every pass.
    """
    # OCR: start->finish comes straight from the run record.
    for run in runs:
        key = str(run.get("job_id") or f"{run.get('document_id')}:{run.get('started_at')}")
        if key in _counted_runs:
            continue
        started = _parse(run.get("started_at"))
        finished = _parse(run.get("finished_at"))
        if started and finished and finished >= started:
            seconds = (finished - started).total_seconds()
            _ocr_seconds.append(seconds)
            _counted_runs.add(key)
            # A per-page rate lets a fresh document be estimated before its
            # first page finishes. Only runs that recorded a page total can
            # contribute one.
            total_pages = run.get("total_pages") or 0
            if total_pages > 0:
                _ocr_seconds_per_page.append(seconds / total_pages)

    # Title: not recorded by paperless-gpt. Approximate it as OCR finish ->
    # document `modified`, which paperless-ngx bumps when it applies the title.
    # Only for documents that are actually finished, so an in-flight title is
    # not mistaken for a very slow one.
    finished_ids = {
        d["id"] for d in docs if DONE_TAG in {tag_names.get(t, "") for t in d.get("tags", [])}
    }
    for run in runs:
        doc_id = run.get("document_id")
        if doc_id not in finished_ids or doc_id in _counted_titles:
            continue
        finished = _parse(run.get("finished_at"))
        if finished is None:
            continue
        doc = next((d for d in docs if d["id"] == doc_id), None)
        modified = _parse((doc or {}).get("modified"))
        if modified is None or modified < finished:
            continue
        seconds = (modified - finished).total_seconds()
        # Guard against a document edited long after processing.
        if seconds <= MAX_TITLE_SECONDS:
            _title_seconds.append(seconds)
            _counted_titles.add(doc_id)


def stored_filename(doc: dict) -> str | None:
    """The processed file's real name, without the date the API prefixes.

    paperless-ngx's `archived_file_name` is a *display* name, not the name on
    disk: the serializer builds it from `str(document)`, and `Document.__str__`
    starts with `created.isoformat()`. Stored files are clean
    (`College marksheet - X.pdf`) while the API reports
    `2026-11-30 College marksheet - X.pdf`.

    The display name also loses the collision counter: a document stored as
    `..._01.pdf` is reported as `....pdf`. That suffix cannot be recovered here
    (the API exposes no `archive_filename`), so a duplicate keeps the plain
    name and is at least indistinguishable from its twin rather than wrong.
    """
    name = doc.get("archived_file_name")
    if not name:
        return None
    created = str(doc.get("created") or "")
    if created and name.startswith(f"{created} "):
        return name[len(created) + 1 :]
    return name


def persist_runs(
    conn,
    docs: list[dict],
    tag_names: dict[int, str],
    runs: list[dict],
    vision: dict | None,
) -> None:
    """Write durable OCR/title history. Best-effort; never raises.

    The model is a snapshot of keypool's `last_ocr` (or `last_title`) taken
    here, because keypool knows the model but not the document, and
    paperless-gpt knows the document but only the configured model. The API key
    index comes from the same snapshot so each run records which gemini.api key
    a project actually consumed. Both assume the single-threaded OCR worker.

    Only successful runs get a model: a failed run may never have reached the
    model, so recording one would be a guess.
    """
    vision = vision or {}
    ocr_model = vision.get("last_ocr")
    title_model = vision.get("last_title")
    ocr_key = vision.get("last_ocr_key")
    title_key = vision.get("last_title_key")

    finished_ids = {
        d["id"]
        for d in docs
        if DONE_TAG in {tag_names.get(t, "") for t in d.get("tags", [])}
    }
    # A document can have several runs (retries). Only the newest one produced
    # the title, so only it may carry the title phase — otherwise every earlier
    # failed attempt would be credited with the same, inflated duration.
    latest_job = {
        doc_id: run.get("job_id")
        for doc_id, run in latest_runs_by_document(runs).items()
    }
    docs_by_id = {d["id"]: d for d in docs}

    for run in runs:
        doc_id = run.get("document_id")
        job_id = run.get("job_id")
        finished = _parse(run.get("finished_at"))
        if not job_id or doc_id is None or finished is None:
            continue

        started = _parse(run.get("started_at"))
        seconds = None
        if started is not None and finished >= started:
            seconds = (finished - started).total_seconds()

        status = str(run.get("status", "")).lower()
        succeeded = status != "failed"
        source = docs_by_id.get(doc_id) or {}
        db.upsert_run(
            conn,
            {
                "job_id": str(job_id),
                "paperless_doc_id": doc_id,
                "status": run.get("status"),
                "llm_model": ocr_model if succeeded else None,
                "api_key": ocr_key if succeeded else None,
                "source_file": source.get("original_file_name"),
                "processed_file": stored_filename(source),
                "ocr_started_at": started,
                "ocr_finished_at": finished,
                "ocr_seconds": seconds,
            },
        )

        # Title duration: same approximation as _observe, so the durable record
        # and the live averages cannot drift apart. Written as its own
        # `run_type='title'` row so the history shows the title as a distinct
        # run rather than columns bolted onto the OCR row.
        if doc_id not in finished_ids or latest_job.get(doc_id) != job_id:
            continue
        doc = next((d for d in docs if d["id"] == doc_id), None)
        modified = _parse((doc or {}).get("modified"))
        if modified is None or modified < finished:
            continue
        title_seconds = (modified - finished).total_seconds()
        if title_seconds > MAX_TITLE_SECONDS:
            continue
        db.upsert_title_run(
            conn,
            {
                "job_id": f"{job_id}:title",
                "paperless_doc_id": doc_id,
                "status": run.get("status"),
                # The title call is served by LLM_MODEL, not the OCR model, so
                # keypool reports it separately from last_ocr.
                "llm_model": title_model,
                "api_key": title_key,
                "source_file": source.get("original_file_name"),
                "processed_file": stored_filename(source),
                "title_finished_at": modified,
                "title_seconds": title_seconds,
            },
        )


def fetch_vision_model() -> dict | None:
    """Which model (and key) keypool actually used, per phase.

    keypool owns the model fallback chain, so this is the only place that knows
    when the primary model was too busy and a fallback served the request, and
    which gemini.api key served it. paperless-gpt's own page always shows the
    configured model.

    `vision` carries `last_ocr` (the OCR model) and `last_title` (the title
    model) separately, plus `last_ocr_key` / `last_title_key`. The summary pill
    still reads `last_used`, so it is pointed at `last_ocr` here.

    Reports `last_ocr`, never `last_used`, for that pill. OCR and title are both
    generateContent, and paperless-gpt runs the title a second after the OCR,
    so `last_used` holds whichever ran last — normally the title model. The page
    labels this pill "OCR model", so using `last_used` showed
    "gemini-3.5-flash-lite (fallback)" while OCR had been served by 3.6-flash.

    Best-effort: returns None when keypool is unreachable, so the page degrades
    to not showing the pill rather than failing.
    """
    try:
        resp = requests.get(f"{KEYPOOL_BASE_URL}/health", timeout=10)
        resp.raise_for_status()
        vision = resp.json().get("vision")
    except (requests.RequestException, ValueError) as exc:
        log.warning("cannot read keypool vision state: %s", exc)
        return None
    if not isinstance(vision, dict):
        return vision
    if "last_ocr" in vision:
        vision["last_used"] = vision["last_ocr"]
    return vision


def _fetch_live_jobs(runs: list[dict]) -> dict[str, dict]:
    """Live job payloads for the runs that are actually in flight.

    Only `in_progress` runs are polled: finished ones are already pruned from
    paperless-gpt's in-memory store (the call would 404 every poll), and the
    OCR worker is single-threaded, so this is normally one extra request.
    """
    live: dict[str, dict] = {}
    for run in runs:
        if str(run.get("status", "")).lower() != "in_progress":
            continue
        job_id = run.get("job_id")
        if not job_id:
            continue
        job = fetch_live_job(str(job_id))
        if job:
            live[str(job_id)] = job
    return live


def status() -> dict:
    """Everything the page needs. Never raises; reports errors in-band."""
    now = datetime.now(timezone.utc)
    try:
        docs = fetch_documents()
        tag_names = fetch_tag_names()
        runs = fetch_runs()
        vision = fetch_vision_model()
        _observe(docs, tag_names, runs, now)
        live_jobs = _fetch_live_jobs(runs)
        result = compute(docs, tag_names, runs, now=now, live_jobs=live_jobs)
        result["vision"] = vision
        record_history(docs, tag_names, runs, vision)
        _state.update(checked_at=result["checked_at"], error=None)
        return result
    except Exception as exc:  # noqa: BLE001 - the page must always render
        log.exception("pipeline status failed")
        _state.update(
            checked_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), error=str(exc)
        )
        return {
            "checked_at": _state["checked_at"],
            "error": str(exc),
            "counts": {},
            "averages": {},
            "documents": [],
            "vision": None,
        }


def reset() -> None:
    """Clear observed averages (tests, and a manual reset)."""
    _ocr_seconds.clear()
    _title_seconds.clear()
    _ocr_seconds_per_page.clear()
    _counted_runs.clear()
    _counted_titles.clear()
    _state.update(checked_at=None, error=None)

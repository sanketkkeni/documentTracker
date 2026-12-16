# Backend Reference

First-party backend code lives in two FastAPI services plus the ingest scripts.

```
paperless/
├── keypool/          # Gemini key rotation proxy (:8091, internal)
├── semantic-search/  # Indexer + search API + pipeline watcher (:8090)
└── scripts/          # orientation repair + dedupe patch (loaded into webserver)
cloud/scripts/
├── setup-workflow.py # creates native paperless-ngx workflow + tags
└── delete-user.py    # explicit reassign-or-purge user deletion
```

---

## keypool (`paperless/keypool/app.py`)

Gemini API key-rotation proxy. Owns the list of API keys, rotates on quota exhaustion, and performs OCR model fallback. Callers are `paperless-gpt` (generation) and `semantic-search` (embeddings).

### Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | open | keys count, per-bucket state, `vision` snapshot |
| any | `/{path:path}` | `KEYPOOL_TOKEN` | Proxy to `UPSTREAM_BASE` (Gemini API) |

Caller token is read from `x-goog-api-key` header or `?key=`, compared with `hmac.compare_digest`. Empty `KEYPOOL_TOKEN` disables the check (tests / bare local).

### Buckets

Quota is tracked per **`"<line>:<model>"`** (e.g. `generation:gemini-3.8-flash`, `embedding:gemini-embedding-2`), because Google meters free-tier quota per model per day, not per key alone.

| State | Meaning |
|---|---|
| `current_index` | next usable key index (skips exhausted) |
| `mark_exhausted` | per-day quota → parked until midnight `America/Los_Angeles` |
| `skip` | per-minute limit / bad key / 503 → bypass for this request only |
| `_reset_if_new_day` | clears exhausted + resets index at Pacific midnight |

### Request flow

```
proxy(path):
  1. token_ok(presented)                         → 401
  2. keys = pool.keys() (re-read on mtime change) → 503 if empty
  3. line = classify(path)  (embedding vs generation)
     model = model_from_path(path)
  4. chain = model_list.chain(model) if generation else [model]
       — only the primary model expands into the fallback chain
  5. for each model in chain:
       bucket = f"{line}:{model}"
       while untried key:
         call upstream with key substituted (header + ?key)
         503            → sleep 1s, retry once, then skip key
         400/401/403/429 → rotate:
              429 PerDay / retryDelay hours → mark_exhausted
              429 PerMinute / seconds      → skip
              others                       → skip
         200 empty candidate                → break out of key loop → next model
         success → record model/key, return response
  6. all failed → last upstream response, or 503 {"error": ...}
```

### Empty-200 detection

`empty_candidate(resp)` only fires on `200` + JSON content-type + top-level `candidates` key. A candidate with no content parts (or empty `parts` list) is treated as a model failure: logs, **skips remaining keys** (emptiness is a property of model+page), and moves to the next model. Embedding responses (no `candidates` key) and error bodies are never misread.

### OCR model chain

`ModelList` reads `gemini-ocr-models.api` (tracked, no secrets; mtime-reloaded):

```
gemini-3.8-flash        # primary
gemini-3.7-flash
gemini-3.6-flash
gemini-3.5-flash
gemini-3.5-flash-lite
```

`chain(requested)`: if `requested == models[0]` return the full list; otherwise `[requested]`. This keeps title generation (`gemini-3.5-flash-lite`) and embeddings out of the OCR chain.

### Tracking / health

| Field | Set when |
|---|---|
| `_last_used[line]` | any successful request |
| `_last_vision` / `_last_vision_key` | successful request for the **primary** OCR model only |
| `_last_title` / `_last_title_key` | successful generation request for a non-primary model |
| `_last_key[line]` | last key index (1-based) that served the line |

`/health` returns `{status, keys, buckets: {bucket: {current, exhausted}}, vision: {primary, fallback, last_used, last_ocr, last_title, last_ocr_key, last_title_key}}`. `pipeline.fetch_vision_model()` copies `last_ocr` over `last_used` before the page sees it, so the "OCR model" pill never shows the title model.

### State

In-memory only. A restart retries key #1 once, gets 429, re-parks it — expected.

---

## semantic-search (`paperless/semantic-search/`)

### `app.py` endpoints

| Endpoint | Auth | Description |
|---|---|---|
| `GET /` | session when enabled | Search page (`static/index.html`) |
| `GET /health` | open | Indexer state only |
| `GET /search?q=&limit=20` | session when enabled | Embed query, cosine search filtered to allowed docs |
| `POST /reindex?full=false` | session + **superuser** when enabled | Trigger index pass |
| `GET /pipeline` | session when enabled | Pipeline watcher page |
| `GET /pipeline/status` | session when enabled | Live phases/counts/averages; filtered |
| `GET /pipeline/runs?limit=50` | session when enabled | Recorded history; filtered |

### Session auth helpers

- `session_cookie(header)` — extracts **only** `sessionid=...` from the Cookie header.
- `session_is_valid(header)` — `GET {PAPERLESS_BASE_URL}/api/profile/` with that cookie; 200 = valid.
- `fetch_profile(header)` — JSON profile or `None` (validity/role check).
- `fetch_allowed_doc_ids(cookie)` — pages `/api/documents/?fields=id&page_size=100` **as that user**; returns ids paperless allows them to open; any error returns `set()` (fail closed).
- `allowed_doc_ids(request)` — `None` when `REQUIRE_SESSION_AUTH` is off (no filter); otherwise cached `frozenset` (TTL 60 s, cache cleared above 64 entries).

Middleware `require_paperless_session` rejects missing/invalid sessions with a 401 login page and stores the cookie header on `request.state.session_cookie`.

### `indexer.py`

Background thread started at app startup; one pass every `SEMANTIC_INDEX_INTERVAL` (default 300 s).

1. `make_embedder()`; `db.connect()`; `init_schema` once per process (`_schema_ready`).
2. `fetch_documents()` — pages `/api/documents/?fields=id,title,content,modified` (100/page).
3. Skip unchanged (`documents.modified` map).
4. `chunk_text("{title}\n\n{content}", CHUNK_SIZE, CHUNK_OVERLAP)` (1000 / 100).
5. Embed each chunk (`embedder.embed`), replace chunks, upsert document row.
6. Prune documents no longer returned by paperless (deleted/trashed).
7. `index_all(force=True)` re-embeds everything.

Concurrency: non-blocking `_lock`; overlapping calls log "already running, skipping". Failures are caught and surfaced in `_last_run["error"]`; the loop keeps running.

### `pipeline.py`

Reconstructs live phases from tags + paperless-gpt runs:

| Condition | Phase |
|---|---|
| tag `ocr-title-done` | `done` |
| no `ocr-title` tag | `idle` (excluded) |
| `ocr-title` + no run | `queued` |
| latest run `in_progress` | `ocr` |
| latest run `failed` | `failed` |
| latest run `completed` without `ocr-title-done` | **`title`** |

- `_page_estimate` / `_time_estimate` produce `progress`, `remaining`, `over_by`. Running phases cap at `PROGRESS_CAP = 0.95`; OCR uses live `pages_done`/`total_pages` from `GET /api/jobs/ocr/{job_id}`; title is time-estimated only.
- Rolling averages (10 samples, in-memory, de-duplicated by job id) for OCR seconds, OCR seconds/page, and title seconds (derived from `modified − ocr_finished`, ≤ 3600 s).
- `persist_runs()` writes OCR and title rows to `pipeline_runs` (see `02-data-model.md`); model/key snapshots come from keypool `/health` (`last_ocr`, `last_title`, `last_ocr_key`, `last_title_key`).
- `status()` never raises — errors are returned in-band.
- `stored_filename()` strips the date prefix the API adds to `archived_file_name`.

### `embedders.py`

| Provider | Endpoint | Notes |
|---|---|---|
| `gemini` (default) | `GEMINI_BASE + /v1beta/models/{model}:embedContent` | one text per call, `output_dimensionality`, key via `?key=` |
| `openai` | `api.openai.com/v1/embeddings` | batched 32, sorted by index |
| `voyage` | `api.voyageai.com/v1/embeddings` | batched 32 |

Selected by `EMBEDDING_PROVIDER`. `EMBEDDING_BASE_URL` points Gemini at keypool. Dimension mismatch raises a clear error.

---

## Ingest scripts (`paperless/scripts/`)

### `orientation.py`

Shared EXIF orientation repair used by `fix-orientation.py` and `sitecustomize.py`.

- Only JPEGs with an EXIF orientation tag are considered.
- **Invalid tag** (not 1–8, e.g. Android `0`): always rewritten. Rotation from Tesseract OSD (`tesseract path - --psm 0`, reads `Rotate:` not Orientation in degrees); map `0→1, 90→6, 180→3, 270→8`. Confidence floor `PAPERLESS_ORIENTATION_MIN_CONFIDENCE` (default 1.5).
- **Valid tag**: `2/4/5/7` (mirroring) never touched; `1/3/6/8` overridden only if OSD strongly disagrees (rotation differs and confidence ≥ `PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE`, default 5.0).
- Lossless rewrite: `Image.save(..., quality="keep", subsampling="keep", exif=...)` — pixels untouched.
- Every failure (OSD off, missing tesseract, timeout, low confidence) falls back to tag `1` when invalid, or leaves the file alone; deterministic for identical bytes so dedupe hashes agree.
- Env: `PAPERLESS_ORIENTATION_OSD`, `PAPERLESS_ORIENTATION_TIMEOUT`, both confidence thresholds.

### `fix-orientation.py`

Executed as `PAPERLESS_PRE_CONSUME_SCRIPT` with `DOCUMENT_WORKING_PATH`. Calls `repair_in_place`, logs details, always exits 0 (never fail a consume over metadata).

### `sitecustomize.py`

Auto-imported via `PYTHONPATH=/custom`; enabled by `PAPERLESS_DEDUPE_IGNORE_TRASH=true`. Patches `ConsumerPreflightPlugin.pre_check_duplicate` after `django.setup()`:

- `_candidate_checksums(original)` → raw SHA-256 plus a repaired scratch copy's checksum when `decide_repair()` says repair applies (never modifies the original).
- Matches `Document.global_objects` on `checksum` or `archive_checksum` for any candidate.
- If only **trashed** documents match, warns and consumes normally (trash ignored).
- Otherwise mirrors upstream: log duplicate; if `CONSUMER_DELETE_DUPLICATES`, delete input, report `DOCUMENT_ALREADY_EXISTS`, raise `ConsumeFileDuplicateError`.
- Patch failure (API rename) logs a **warning** instead of failing silently; `_ignore_trash=True` marks the patched method.

---

## Cloud helper scripts

### `setup-workflow.py`

Creates tags `ocr-title`, `ocr-title-done` and the native workflow *Auto OCR + Title* (trigger type 2 Document Added, sources `[1,2,4]`, assignment action adds `ocr-title`). Validates the created trigger/action shape and exits non-zero on mismatch. Idempotent (checks existing workflow by name).

### `delete-user.py`

Inspect-only by default; requires `--yes` to act; `--reassign-to <user>` or `--purge` (mutually exclusive); `--delete-labels` with `--purge` (otherwise labels are released to `owner=None`); superusers need `--allow-superuser`. `--purge` covers documents + stored files (`hard_delete()`), notes, share links, share bundles, then deletes the user.

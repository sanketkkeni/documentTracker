# OCR & Title Pipeline

## Why Gemini instead of Tesseract

Tesseract is weak on handwriting and mixed Devanagari/English — a handwritten Marathi land record comes out as noise. So **Tesseract is disabled** (`PAPERLESS_OCR_MODE=off`) and all OCR goes to a **vision LLM** (Gemini), which also writes the result back into the document's `content` field.

> `PAPERLESS_OCR_MODE` accepts only `auto | force | off | redo`. `skip` / `none` are rejected/ignored.

## Configuration

### `webserver` (paperless-ngx)

| Variable | Value | Meaning |
|---|---|---|
| `PAPERLESS_OCR_MODE` | `off` | Tesseract disabled |
| `PAPERLESS_OCR_LANGUAGE` | `eng+hin+mar` | Language hints |
| `PAPERLESS_FILENAME_FORMAT` | `{title}` | Re-applied on title save |
| `PAPERLESS_PRE_CONSUME_SCRIPT` | `fix-orientation.py` | EXIF repair before parse |
| `PAPERLESS_CONSUMER_DELETE_DUPLICATES` | `true` | Reject re-uploads |
| `PAPERLESS_DEDUPE_IGNORE_TRASH` | `true` | Trashed docs ignored by dedupe |
| `PAPERLESS_CONSUMER_POLLING` | `60` | Consume folder poll |

### `paperless-gpt`

| Variable | Value | Meaning |
|---|---|---|
| `LLM_MODEL` | `gemini-3.5-flash-lite` | Title/tags (text-only, own quota bucket) |
| `VISION_LLM_MODEL` | `gemini-3.8-flash` | OCR primary (keypool falls back) |
| `OCR_PROVIDER` | `llm` | LLM vision OCR |
| `OCR_PROCESS_MODE` | `image` | Render pages to JPEG first (better for handwriting) |
| `OCR_LIMIT_PAGES` | `0` | No page cap |
| `GOOGLE_GEMINI_BASE_URL` | `http://keypool:8091` | All generation through keypool |

`GOOGLEAI_THINKING_BUDGET` / `GOOGLEAI_THINKING_LEVEL` are intentionally **unset** — paperless-gpt only maps the deprecated integer `thinkingBudget`, which can cause HTTP 400 on Gemini 3.x; `THINKING_LEVEL` does not exist.

## Flow

```mermaid
flowchart LR
    A["File in consume/ or upload"] --> B["fix-orientation.py\n(Tesseract OSD -> EXIF tag)"]
    B --> C["paperless-ngx consume\nsitecustomize dedupe"]
    C --> D["Native workflow 'Auto OCR + Title'\nadds tag ocr-title"]
    D --> E["paperless-gpt workflow ocr-title"]
    E --> F["keypool :8091\nkey rotation + model chain"]
    F --> G["Gemini vision OCR\n-> content (native + English translation)"]
    G --> H["Gemini title\n-> 'Document name - Person name'"]
    H --> I["PATCH content + title\nswap tag ocr-title-done"]
    I --> J["paperless-ngx renames file\n{title}"]
```

1. **Consume** — paperless-ngx polls `consume/` (60 s) or receives UI/API upload.
   - `fix-orientation.py` (pre-consume) repairs the EXIF tag on the working copy.
   - `sitecustomize.py` runs the duplicate check (raw + repaired checksum; trashed docs ignored).
   - Tesseract does not run → the document has no text yet.
2. **Tag** — native workflow *Auto OCR + Title* (stored in paperless-ngx's DB) adds tag `ocr-title` to every new document.
3. **paperless-gpt** (`ocr-title` AI workflow, polls ~10 s):
   - downloads the file, renders pages to JPEG;
   - Gemini vision OCR → content + "English translation";
   - Gemini title → `Document name - Person name`;
   - PATCHes content + title, swaps `ocr-title` → `ocr-title-done`.
4. **Rename** — paperless-ngx applies `PAPERLESS_FILENAME_FORMAT` (`{title}`).
5. **Index** — `semantic-search` polls every 5 min and re-embeds if `modified` changed.

## Prompts

Editable files under `paperless/prompts/`.

| File | Role |
|---|---|
| `workflows/ocr-title/workflow.json` | Trigger tag `ocr-title`, completion `ocr-title-done`, `enable_ocr: true`, `generate_titles: true`, all other steps off |
| `workflows/ocr-title/title_prompt.tmpl` | Requests `Document name - Person name`; person only if clearly identifiable; no dates/account numbers/filenames |
| `ocr_prompt.tmpl` | Transcribe all text in original language + append "English translation" |
| `title_prompt.tmpl` | Generic title prompt (non-workflow) |

`enable_ocr: true` guarantees OCR runs **before** the title, so titles come from clean Gemini text.

## Tags

| Tag | Meaning |
|---|---|
| `ocr-title` | Main queue (OCR + AI title), added automatically to every new doc |
| `ocr-title-done` | OCR + title finished |
| `paperless-gpt-ocr-auto` | Legacy OCR-only queue (no title); not used for new docs |
| `paperless-gpt` | Manual metadata review queue |
| `paperless-gpt-auto` | Automatic metadata queue |
| `paperless-gpt-auto-complete` | Auto metadata complete |
| `paperless-gpt-failed` | Gave up after retries |

Both `ocr-title` and `ocr-title-done` are created by paperless-gpt at startup (from the workflow file). To reprocess an existing document, add the `ocr-title` tag — do not re-upload.

## Keypool interaction

- OCR requests go to `VISION_LLM_MODEL` (primary). keypool tries the full `gemini-ocr-models.api` chain if the primary fails on every key (503 or daily quota) or returns an empty 200.
- Title requests use `LLM_MODEL` as-is (not expanded into the OCR chain) and report as `vision.last_title`.
- `vision.last_ocr` / `last_ocr_key` and `last_title` / `last_title_key` are recorded per run in `pipeline_runs`.

## Orientation repair (EXIF)

Handled by `paperless/scripts/orientation.py` via `fix-orientation.py` as the pre-consume hook. Two cases:

| Case | Rule | Default threshold |
|---|---|---|
| Invalid tag (not 1–8, e.g. `0`) | OSD decides; a tag must be written or img2pdf fails | `PAPERLESS_ORIENTATION_MIN_CONFIDENCE` = 1.5 |
| Valid rotation tag (`1/3/6/8`) | EXIF wins unless OSD strongly disagrees (stale tag) | `PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE` = 5.0 |

- Tesseract OSD `--psm 0` reads raw pixels; the **`Rotate:`** value maps to EXIF (`0→1, 90→6, 180→3, 270→8`).
- Mirroring tags `2/4/5/7` are never second-guessed.
- Rewrite is lossless (`quality="keep"`, pixels untouched) on the working copy only.
- Every failure mode falls back to tag `1` / no change; OSD is deterministic so dedupe hashes agree.
- Escape hatches: `PAPERLESS_ORIENTATION_OSD=false`, timeout and confidence env vars.

## Duplicate detection

`paperless/scripts/sitecustomize.py` (auto-loaded via `PYTHONPATH=/custom`) owns the dedupe check because hashes must account for the orientation repair:

- Computes candidate checksums: raw file + (if `decide_repair()` applies) a repaired scratch copy's hash. Never modifies the original.
- Matches paperless-ngx documents on `checksum` or `archive_checksum`.
- **Trashed documents are ignored** — only live matches count as duplicates. If only trashed matches exist, it warns and consumes.
- With `CONSUMER_DELETE_DUPLICATES=true`, a live duplicate is rejected: input deleted, `DOCUMENT_ALREADY_EXISTS` reported, `ConsumeFileDuplicateError` raised.
- If paperless-ngx renames the target class/method on upgrade, the patch no-ops and logs a warning (check for `sitecustomize: could not patch...`).

## Retries and failure handling

- paperless-gpt `OCR_MAX_RETRIES` (default 3): after repeated failures, removes the OCR tag and applies `paperless-gpt-failed`.
- Transient 429/5xx are retried inside the OCR call; keypool handles 429 rotation and 503/model fallback.
- Failure counters are in memory; restart resets.
- If the tag swap fails (paperless briefly unreachable), `ocr-title` stays and the doc is reprocessed on the next poll (a second paid OCR pass may happen).
- keypool caps a single upstream call at `UPSTREAM_TIMEOUT=900` s; expect 2–5 min per page on `gemini-3.8-flash`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| New doc has no text | Tesseract is off; Gemini hasn't finished | Wait; check `ocr-title` tag + paperless-gpt logs |
| Upload fails `Invalid rotation (0)` | EXIF Orientation `0` rejected by img2pdf | Pre-consume hook should repair; verify `PAPERLESS_PRE_CONSUME_SCRIPT` |
| OCR never runs | `ocr-title` tag missing | Check Settings → Workflows → *Auto OCR + Title* is enabled |
| Title unchanged, tag stuck | paperless unreachable during update | Retried automatically; re-add tag if needed |
| Filename didn't change | Format only applies on save | `document_renamer` |
| `paperless.W003` warning | Invalid `PAPERLESS_OCR_MODE` | Use `auto/force/off/redo` |
| `429 ... limit: 20` | Free-tier daily quota | keypool rotates; add keys to `gemini.api` |
| `503 ... high demand` | Google capacity | Transient; keypool/model fallback |
| `a candidate with no content` | Empty 200 from model | keypool tries next model; if all empty, page unreadable |
| Job hangs forever | Slow call blocks single worker | Restart paperless-gpt; keypool timeout 900s |
| Page stored sideways | Stale valid EXIF tag | OSD override (check logs); re-archive existing docs |
| Search returns nothing | Indexer hasn't run / empty content | Wait 5 min or reindex; check `/health` |

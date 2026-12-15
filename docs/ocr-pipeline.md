# OCR pipeline (paperless-gpt + Gemini)

## Why it exists

paperless-ngx can run **Tesseract** on ingest, but Tesseract is weak on
handwriting and Devanagari mixed with English — a handwritten Marathi land
record comes out as noise like `Ta पत्रक (aaa aay ... OLDER ... फेरफार ess`.

So **Tesseract is disabled** and all OCR goes to a **vision LLM** (Gemini),
which also writes the result back into the document's `content` field.

## Configuration

From `paperless/docker-compose.yml`.

`webserver`:

| Variable | Value | Meaning |
|---|---|---|
| `PAPERLESS_OCR_MODE` | `off` | **Disables Tesseract.** Valid values are `auto`, `force`, `off`, `redo` — `off` is the only one that stops OCR while still consuming documents |
| `PAPERLESS_FILENAME_FORMAT` | `{created_year}/{title}` | Where files are stored; re-applied whenever the title changes |

`paperless-gpt`:

| Variable | Value | Meaning |
|---|---|---|
| `PAPERLESS_BASE_URL` | `http://webserver:8000` | Internal address of paperless-ngx |
| `PAPERLESS_API_TOKEN` | from `.env` | API token |
| `LLM_PROVIDER` | `googleai` | Metadata/title/tag LLM |
| `LLM_MODEL` | `gemini-3.5-flash-lite` | Metadata model (titles, tags, correspondents). Text-only, and its own quota bucket |
| `GOOGLEAI_API_KEY` | from `.env` | Google API key (note the spelling: `GOOGLEAI_`, not `GOOGLE_`) |
| `OCR_PROVIDER` | `llm` | Use LLM vision OCR |
| `VISION_LLM_PROVIDER` | `googleai` | Vision backend |
| `VISION_LLM_MODEL` | `gemini-3.8-flash` | Primary vision model. keypool falls back through `paperless/gemini-ocr-models.api` when it is busy or out of quota — see [keypool.md](./keypool.md) |
| `OCR_PROCESS_MODE` | `image` | Render pages to JPEG first |
| `OCR_LIMIT_PAGES` | `0` | No page cap |

### Why `image` mode, not `whole_pdf`

`whole_pdf` sends the entire PDF in one request (fewer API calls), but
page-by-page high-DPI JPEG rendering produces better OCR for handwritten
multilingual scans. Gemini supports both; accuracy wins here.

### Thinking config — deliberately unset

paperless-gpt only reads **`GOOGLEAI_THINKING_BUDGET`** (an integer), which maps
to the deprecated `thinkingConfig.thinkingBudget`. Gemini 3‑series models expect
`thinkingLevel` (low/medium/high), and paperless-gpt has no variable for that.

Therefore:

- `GOOGLEAI_THINKING_LEVEL` — **does not exist**, silently ignored.
- `GOOGLEAI_THINKING_BUDGET=0` — sends the deprecated field and can cause
  `400 INVALID_ARGUMENT` on Gemini 3.x.

Leave both unset. The model default is best for handwriting anyway.

## The OCR prompt

`paperless/prompts/ocr_prompt.tmpl` is editable and is reloaded on container
start (edit the file, then restart paperless-gpt). Current content instructs the
model to:

1. Transcribe **all** text, preserving the **original language** and layout.
2. Append a section titled **"English translation"** with a full translation.

That second instruction is what makes Hindi/Marathi documents findable in English
keyword search inside paperless-ngx — both the native script and the English
translation end up in `content`.

The `{{.Content}}` block is optional and injects any text paperless-ngx already
has for the document as a hint ("use as reference, rely primarily on the image").
With Tesseract off, that is empty for scans and holds the embedded text for
born-digital PDFs.

## How OCR is triggered

OCR + title generation run as **one paperless-gpt AI workflow** called
`ocr-title`. It is **fully automatic** — you do not tag anything.

```
new document → paperless-ngx workflow "Auto OCR + Title"
             → adds tag `ocr-title`
             → paperless-gpt workflow `ocr-title`:
                  1. Gemini OCR → content (native script + English translation)
                  2. Gemini title → "Document name - Person name"
                  3. PATCH title + content
                  4. swap `ocr-title` → `ocr-title-done`
```

### The native paperless-ngx workflow

Stored in paperless-ngx's database (Settings → Workflows), named
**Auto OCR + Title**:

| Field | Value |
|---|---|
| Trigger | `Document Added`, sources: Consume Folder, API Upload, Mail Fetch, Web UI |
| Action | Assignment → add tag `ocr-title` |

It has no filters, so **every** new document is tagged.

### The paperless-gpt workflow

Stored as files in `prompts/workflows/ocr-title/`:

- `workflow.json` — trigger tag `ocr-title`, completion tag `ocr-title-done`,
  `enable_ocr: true`, `generate_titles: true`, every other step off.
- `title_prompt.tmpl` — produces `Document name - Person name`.

`enable_ocr: true` is what guarantees **OCR runs before the title**, so the title
is derived from clean Gemini text, not Tesseract noise.

To process an existing document through the same flow, just add the
`ocr-title` tag to it manually — paperless-gpt picks it up on the next poll.

> The old `paperless-gpt-ocr-auto` tag still works as a standalone OCR queue
> (OCR only, no title). It is no longer used for new documents.

## Titles and filenames

The title prompt asks for:

```
Document name - Person name        e.g.  PAN card - Person Name
```

The person is included only when clearly identifiable; otherwise just the
document name. Dates, account numbers and original filenames are excluded.

Because `PAPERLESS_FILENAME_FORMAT` is `{created_year}/{title}`, the archive file
is renamed automatically when the title is saved:

```
originals/2018/Example Document - Person Name.pdf
```

To rename files that already exist (after changing the format), run:

```powershell
docker compose -f paperless/docker-compose.yml exec webserver document_renamer
```

## What happens during a run

1. Worker fetches documents tagged `ocr-title` (25 at a time).
2. For each: downloads the file, renders pages to JPEG (capped by
   `IMAGE_MAX_PIXEL_DIMENSION`, `IMAGE_MAX_TOTAL_PIXELS`, `IMAGE_MAX_FILE_BYTES`).
3. Calls Gemini per page with the rendered image + `ocr_prompt.tmpl`.
4. Strips code fences / reasoning prefixes from the reply.
5. Joins page texts and `PATCH`es `content`.
6. Runs the title prompt over the fresh content and `PATCH`es `title`.
7. Swaps `ocr-title` → `ocr-title-done`, so the document leaves the queue.

A single page takes roughly 2–5 minutes with `gemini-3.8-flash` (thinking is
left at model default). Runs are recorded in `paperless/db/` (SQLite) and visible
in the Activity tab at `http://localhost:8080/ocr?tab=activity`.

## Tags

| Tag | Meaning |
|---|---|
| **`ocr-title`** | **Main queue.** OCR + AI title. Added automatically to every new document |
| **`ocr-title-done`** | OCR + title finished |
| `paperless-gpt-ocr-auto` | Legacy OCR-only queue (no title); no longer used for new documents |
| `paperless-gpt` | Manual metadata review queue (`MANUAL_TAG`) |
| `paperless-gpt-auto` | Automatic metadata queue (`AUTO_TAG`) |
| `paperless-gpt-auto-complete` | Auto metadata done (`AUTO_TAG_COMPLETE`) |
| `paperless-gpt-failed` | Gave up after retries (`FAIL_TAG`) |

`paperless-gpt-failed` and the completion tags are created automatically at
startup. **`ocr-title` and `ocr-title-done` are created automatically too**,
because paperless-gpt reads the workflow file on startup and ensures its tags
exist. If paperless-gpt started while paperless-ngx was still booting you will
see `Failed to ensure workflow tag "ocr-title" exists` in the log — restart
paperless-gpt once paperless-ngx is healthy.

## Retries and failure handling

- `OCR_MAX_RETRIES` (default 3): after this many failures the OCR tag is removed
  and `paperless-gpt-failed` applied, so a document isn't re-billed forever.
- Transient errors (HTTP 429/5xx) are retried inside the OCR call with
  exponential backoff (`VISION_LLM_MAX_RETRIES`, `VISION_LLM_BACKOFF_MAX_WAIT`).
- Failures are counted **in memory**; a restart resets the counter.
- If the tag swap fails (e.g. paperless-ngx briefly unreachable), the
  `ocr-title` tag stays and the document is **reprocessed on the next poll** —
  you may pay for a second OCR pass.

## Troubleshooting

**"New document has no text at all."**
Tesseract is off by design; text only appears after the `ocr-title` workflow
finishes. Check the tag is present and watch
`docker compose -f paperless/docker-compose.yml logs -f paperless-gpt` for
`Processing document for workflow "ocr-title"`.

**"Title never changed / tag stuck on `ocr-title`."**
Usually paperless-ngx was unreachable during the update (look for
`connection refused` in the log). The document is retried automatically. If it
is not, remove and re-add the `ocr-title` tag.

**"Everything ran but the filename didn't change."**
The format is only re-applied on save. Run
`docker compose -f paperless/docker-compose.yml exec webserver document_renamer`.

**`a candidate with no content` — a page fails OCR repeatedly.**
The model answered `200 OK` with no text. keypool now treats that as a model
failure and tries the next model in the chain (without rotating keys, since the
emptiness is a property of the model/page pair). If **every** model returns
empty, the page is genuinely unreadable — check it by hand rather than
re-uploading.

This is distinct from the two capacity errors: `503` means the model is busy and
rotating to another key or model helps immediately, whereas an empty `200` means
that model produced nothing for this specific page.

**Tesseract still producing text.**
`PAPERLESS_OCR_MODE` must be one of `auto`, `force`, `off`, `redo` — anything
else (`skip`, `none`) is rejected or ignored. Confirm with
`docker compose -f paperless/docker-compose.yml exec webserver printenv PAPERLESS_OCR_MODE`
and check for a `paperless.W003` warning in the webserver log.

**A page was stored sideways (`img2pdf.ExifOrientationError` first, then this).**
Two separate failures share this code, and the second one is the subtle one.

*Invalid tag.* The phone wrote an EXIF Orientation of `0`, outside the valid 1–8
range. paperless-ngx wraps images into PDF/A with `img2pdf`, which rejects it
outright, so the failure happens *before* OCR — you see it in the paperless-ngx
UI as a failed document, not in paperless-gpt.

*Valid but stale tag.* The marriage certificate arrived with Orientation `1`
("already upright") while its pixels were a 4096×3072 landscape photo needing a
270° rotation. Nothing in the metadata is broken, so honouring EXIF stores the
page sideways — silently, with no error anywhere. **A valid tag is not proof the
page is upright.**

Both are handled by `paperless/scripts/orientation.py`, applied by
`fix-orientation.py` as `PAPERLESS_PRE_CONSUME_SCRIPT` before paperless-ngx
parses the file.

**The correct angle is detected, not assumed.** Pixels alone answer neither
question, so Tesseract OSD is asked. It reads the *raw* pixels (ignoring EXIF)
and reports the clockwise correction:

```
tesseract page.jpg - --psm 0
  Orientation in degrees: 90
  Rotate: 270                  <- the correction to apply
  Orientation confidence: 17.07
```

The **`Rotate:`** value is used (not `Orientation in degrees`, which is its
opposite) and mapped straight onto an EXIF tag, so no pixels are re-encoded:

| OSD `Rotate:` | EXIF tag | Effect |
|---|---|---|
| 0 | 1 | upright |
| 90 | 6 | rotate 90° clockwise |
| 180 | 3 | 180° |
| 270 | 8 | rotate 270° clockwise (90° counter-clockwise) |

**The two cases use different confidence floors**, because the cost of a wrong
answer differs:

| Case | Rule | Default threshold |
|---|---|---|
| Invalid tag | OSD decides. Any confident reading beats a value img2pdf refuses. | `PAPERLESS_ORIENTATION_MIN_CONFIDENCE` = `1.5` |
| Valid tag | EXIF wins **unless** OSD disagrees strongly. A stale tag is the bug; a noisy guess must not rotate a correct page. | `PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE` = `5.0` |

Tags `2`, `4`, `5`, `7` also mirror, which OSD cannot express, so they are never
second-guessed.

Measured across the 9 live documents: 8 were left alone, and the one stale tag
was corrected. OSD costs ~0.9 s per image.

**Fallbacks all preserve the old behaviour:** OSD disabled, tesseract missing,
no `osd.traineddata`, non-zero exit, timeout, unparsable output, or confidence
below the threshold all leave the file as-is (tag `1` when the tag was invalid).
A detection failure can only be neutral, never worse.

Escape hatches: `PAPERLESS_ORIENTATION_OSD=false` disables detection entirely;
the two confidence variables above tune the thresholds.

Because the repair happens before storage, the **stored** checksum is the hash of
the *repaired* file, while a re-upload is hashed raw. `sitecustomize.py` closes
that gap by testing two candidate checksums — the raw file and a repaired
scratch copy — so a re-uploaded photo is still recognised. It asks
`decide_repair()`, so a stale-but-valid tag gets the second hash too. It
deliberately does **not** rewrite the original: the consume worker cannot write
to the consume folder, and failing to do so used to make the whole duplicate
check skip. OSD is deterministic for identical bytes, which is what keeps those
two hashes in agreement.

The repair rewrites the tag on the working copy only (originals are untouched),
losslessly — the JPEG data is preserved, so there is no re-encode and no quality
loss. Files that need no change are not rewritten at all.

**Documents already stored sideways need a re-archive**, not a re-upload — the
fix applies at consume time. For doc 50 that meant
`document_archiver --document 50 --overwrite` after correcting the stored
original's tag.

To check an image's tag:

```powershell
docker compose -f paperless/docker-compose.yml exec -T webserver python3 -c `
  "from PIL import Image; print(Image.open('/path/to/img.jpg').getexif().get(274))"
```

Valid = 1–8. `0` is what breaks. Android cameras are a common source of this.

**429 RESOURCE_EXHAUSTED / "free tier ... limit: 20".**
Daily quota exhausted for the current key. `keypool` rotates to the next key
automatically — see [keypool.md](./keypool.md). If every key is out, add another
to `paperless/gemini.api` or enable billing.
Each new document costs **two** generate calls (OCR + title), plus one per
extra page.

**503 UNAVAILABLE / "experiencing high demand".**
Google-side capacity. Transient; retries handle it. If persistent, switch
`VISION_LLM_MODEL` to a less-busy Gemini model.

**Job hangs with no error.**
The Google client in paperless-gpt has no per-request timeout, and the OCR worker
is single-threaded — one stalled call blocks the whole queue. Restart the
container to clear it. Expect 2–5 minutes per page even when healthy.

**Checking which key the container actually uses.**
`.env` changes require the container to be *recreated*, not merely restarted:
`docker compose -f paperless/docker-compose.yml up -d --force-recreate paperless-gpt`

**Google API key formats.** Both `AIza...` (legacy) and `AQ.Ab...` (new, mid-2026
onward) are valid. An `AQ.` key is not a mistake.

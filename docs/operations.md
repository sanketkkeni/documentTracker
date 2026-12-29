# Operations

Practical commands and the day-to-day workflow. Run everything from the repo root
(`C:\_src\documentTracker`).

All commands here are **PowerShell** and have been run against the live stack.
Two notes:

- `.env` is read at container **creation** — after editing it use
  `up -d --force-recreate <service>`, not `restart`.
- `paperless/gemini.api` is different: it is re-read on change, so adding a key
  needs no restart at all.

## Start / stop

```powershell
# start everything
docker compose -f paperless/docker-compose.yml up -d

# stop (keeps data)
docker compose -f paperless/docker-compose.yml down

# stop everything AND delete volumes (DESTROYS the archive)
docker compose -f paperless/docker-compose.yml down -v

# status
docker compose -f paperless/docker-compose.yml ps

# validate compose before applying changes
docker compose -f paperless/docker-compose.yml config
```

## Ingesting a new document

Everything is automatic — you just add the file.

1. Drop the file (image or PDF) into `paperless/consume/`, or upload it via the
   web UI / API / mail.
2. paperless-ngx consumes it (polling 60s). **Tesseract does not run.**
3. The native workflow *Auto OCR + Title* adds the tag **`ocr-title`**.
4. paperless-gpt picks it up (polls ~10s) and runs Gemini OCR, then generates a
   title like `PAN card - Person Name`.
5. The tag becomes `ocr-title-done` and paperless-ngx renames the file using
   `PAPERLESS_FILENAME_FORMAT` (`{title}`), so it lands directly in
   `C:\paperless-ngx\processed\`.
6. Semantic search indexes it within 5 minutes.

Watch it happen:

```powershell
docker compose -f paperless/docker-compose.yml logs -f paperless-gpt
```

Expect ~2–5 minutes per page. Progress is also at
http://localhost:8080/ocr?tab=activity.

**To reprocess an existing document**, just add the `ocr-title` tag to it in
paperless-ngx — it rejoins the same queue.

**To rename existing files** after changing the filename format:

```powershell
docker compose -f paperless/docker-compose.yml exec webserver document_renamer
```

## Restarting after config changes

`.env` is read at container **creation**, so a plain `restart` is often not
enough:

```powershell
# after editing .env (picks up new env values)
docker compose -f paperless/docker-compose.yml up -d --force-recreate paperless-gpt

# after editing files inside paperless/semantic-search/ (code or Dockerfile)
docker compose -f paperless/docker-compose.yml up -d --build semantic-search

# after editing paperless/keypool/app.py (code or Dockerfile)
docker compose -f paperless/docker-compose.yml up -d --build keypool

# after editing prompts/ocr_prompt.tmpl (templates load at startup)
docker compose -f paperless/docker-compose.yml restart paperless-gpt

# adding/removing a key in paperless/gemini.api - NO restart needed, it is read live
```

## Logs

```powershell
# OCR + metadata worker, API calls, errors
docker compose -f paperless/docker-compose.yml logs -f paperless-gpt

# indexer + search requests
docker compose -f paperless/docker-compose.yml logs -f semantic-search

# paperless-ngx itself (consumption, Tesseract, tasks)
docker compose -f paperless/docker-compose.yml logs -f webserver

# last N lines only
docker compose -f paperless/docker-compose.yml logs --tail 100 paperless-gpt

# key rotation: which key was parked, which served the request
docker compose -f paperless/docker-compose.yml logs -f keypool
```

## Duplicate uploads

Enabled: re-uploading a file that is **already in the archive** is rejected —
the file is removed from `consume/` and no OCR runs, so no cost.

```
Not consuming foo.jpg: It is a duplicate of HP Gas Consumer Details (#29)
```

How it works:

| Setting | Effect |
|---|---|
| `PAPERLESS_CONSUMER_DELETE_DUPLICATES: "true"` | Reject + delete instead of silently double-ingesting |
| `PAPERLESS_DEDUPE_IGNORE_TRASH: "true"` | Documents in the **trash do not count** as duplicates |

**Trash is excluded deliberately.** Upstream matches against
`Document.global_objects`, which includes soft-deleted documents — so after
deleting a document you could not re-add its source file until the trash was
emptied (default 30 days). `paperless/scripts/sitecustomize.py` narrows that
check to live documents.

> **This is a code patch, not a supported setting.** paperless-ngx has no env
> var for it. `sitecustomize.py` is auto-imported by Python and wraps
> `ConsumerPreflightPlugin.pre_check_duplicate`; live-document matches still
> delegate to the upstream method unchanged. If a paperless-ngx upgrade renames
> that class/method the patch silently no-ops (dedupe still works, trash is just
> counted again) — verify after upgrading:
>
> ```powershell
> docker compose -f paperless/docker-compose.yml exec -T webserver sh -c `
>   'cd /usr/src/paperless/src && echo "from documents.consumer import ConsumerPreflightPlugin as C; print(getattr(C.pre_check_duplicate, \"_ignore_trash\", False))" | python3 manage.py shell'
> ```
>
> `True` means active.

**Consequences worth knowing:**

- Re-uploading a source file to *redo* OCR is now blocked for live documents.
  Re-tag the existing document instead (add `ocr-title`) — that reprocesses in
  place without duplicating.
- If you genuinely want the file again, remove the old document from the trash
  first, or upload a byte-different copy.
- Dedup uses SHA-256 of the original bytes. A re-encoded or edited copy is a
  different file and will ingest normally.

## Reparse vs re-ingest

| Want | Do |
|---|---|
| Regenerate OCR + title | Add the `ocr-title` tag to the document — reprocesses in place |
| Re-index for search | `POST /reindex` (or wait 5 min) |
| Fix a wrong file | Delete document, empty it from trash, then re-upload |

## Rotating Gemini API keys

Keys live in `paperless/gemini.api`, one per line, one Google project each.
The `keypool` service handles rotation automatically — **edit the file and it
takes effect on the next request**, no restart:

```powershell
# add a key
Add-Content paperless/gemini.api "AQ.Ab...yournewkey"

# current state: which key is live, which are out of quota
docker compose -f paperless/docker-compose.yml exec keypool python -c `
  "import urllib.request;print(urllib.request.urlopen('http://localhost:8091/health').read().decode())"
```

A key that reports **per-day** quota exhaustion (`PerDay` / hours-long retry) is
parked for that model until midnight Pacific; a **per-minute** limit only skips
it for the current request. Full detail in [keypool.md](./keypool.md).

Two models share the generation line deliberately — OCR on `gemini-3.8-flash`,
titles on `gemini-3.5-flash-lite` — so each has its own daily quota bucket.

## Changing the OCR model fallback order

`paperless/gemini-ocr-models.api` is the ordered list OCR tries, primary first:

```powershell
# see the current order
Get-Content paperless/gemini-ocr-models.api

# put a different model first (also live — no restart)
Set-Content paperless/gemini-ocr-models.api @'
gemini-3.6-flash
gemini-3.8-flash
gemini-3.5-flash
'@

# which model is actually serving right now
docker compose -f paperless/docker-compose.yml exec keypool python -c `
  "import urllib.request;print(urllib.request.urlopen('http://localhost:8091/health').read().decode())"
```

Compare `vision.last_used` against `vision.primary` in that output; if they
differ, the primary was too busy and a fallback served the request. keypool's
logs say the same thing explicitly — look for
`... failed on all N key(s); falling back to ...`.

This file holds no secrets and is tracked in git. `VISION_LLM_MODEL` in
`docker-compose.yml` stays on the primary; keypool rewrites the model per
request, so paperless-gpt never needs to know.

**`http://localhost:8080/ocr?tab=activity` cannot show this.** It reports the
configured `VISION_LLM_MODEL` because the fallback happens inside keypool and
the response carries no model name. Use keypool's logs or
`http://localhost:8090/pipeline` instead.

### Check every key actually works

Confirms each key is valid (a dead key costs a wasted rotation on every request):

```powershell
docker compose -f paperless/docker-compose.yml exec -T keypool python -c @'
import json, urllib.request, urllib.error
keys = [l.strip() for l in open('/secrets/gemini.api') if l.strip() and not l.startswith('#')]
for i, k in enumerate(keys, 1):
    body = json.dumps({'content': {'parts': [{'text': 'hi'}]}, 'output_dimensionality': 1536}).encode()
    req = urllib.request.Request(
        'https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent?key=' + k,
        data=body, headers={'Content-Type': 'application/json'}, method='POST')
    try:
        print(f'key #{i}: OK {urllib.request.urlopen(req, timeout=60).status}')
    except urllib.error.HTTPError as e:
        print(f'key #{i}: HTTP {e.code}')
    except Exception as e:
        print(f'key #{i}: ERR {type(e).__name__}')
'@
```

Note this uses embeddings, which are a **separate quota bucket** from
generate-content — a `200` here proves the key is valid, not that its OCR quota
is unused.

## Inspecting documents and OCR runs

`$t` is the API token, `$docId` the document to inspect. Change `$docId` as needed.

```powershell
$t = (Get-Content paperless/.env | Where-Object { $_ -like 'PAPERLESS_API_TOKEN=*' }) -replace '^PAPERLESS_API_TOKEN=',''
$h = @{ Authorization = "Token $t" }
$docId = 29

# list documents (find an id)
(Invoke-RestMethod -Uri 'http://localhost:8000/api/documents/?page_size=100&fields=id,title' -Headers $h).results |
  Select-Object id, title

# one document as paperless-ngx sees it
$d = Invoke-RestMethod -Uri "http://localhost:8000/api/documents/$docId/" -Headers $h
"title  : $($d.title)"
"tags   : $(($d.tags -join ','))"
"content: $($d.content.Length) chars"

# tag ids (ocr-title is 4, ocr-title-done is 5 - but look them up, ids can differ)
(Invoke-RestMethod -Uri 'http://localhost:8000/api/tags/?page_size=200' -Headers $h).results |
  Select-Object id, name
```

Reprocess an existing document by adding the `ocr-title` tag:

```powershell
$body = @{ tags = @($d.tags + 4) } | ConvertTo-Json
Invoke-RestMethod -Uri "http://localhost:8000/api/documents/$docId/" -Method Patch `
  -Headers $h -ContentType 'application/json' -Body $body
```

paperless-gpt OCR run history (also visible at http://localhost:8080/ocr?tab=activity):

```powershell
Invoke-RestMethod -Uri 'http://localhost:8080/api/ocr/runs?limit=5' | `
  Select-Object -ExpandProperty runs | Select-Object id, document_id, status, trigger, pages_done, finished_at

# paperless-gpt's own view of the ocr-title workflow
Invoke-RestMethod -Uri 'http://localhost:8080/api/workflows'

# which documents are waiting for it
Invoke-RestMethod -Uri 'http://localhost:8080/api/workflows/ocr-title/documents'
```

## Counting LLM calls used

Each new document costs at least **two** Gemini generate calls: one OCR page on
`gemini-3.8-flash` and one title on `gemini-3.5-flash-lite`. Each indexed chunk
is one embedding call. These are separate quota buckets, so a busy OCR day does
not block titles or embeddings.

```powershell
docker compose -f paperless/docker-compose.yml logs paperless-gpt |
  Select-String "Suggested title for document" | Measure-Object | Select-Object Count
```

Per-bucket quota is visible in keypool's `/health` (`buckets` → `exhausted`) and
in Google's console:

- https://ai.dev/rate-limit
- Google Cloud Console → APIs & Services → Quotas → "Generative Language API"

Free tier for generate-content is ~20 requests/day **per project, per model**;
adding a key from a different project adds another 20, and using a different
model adds a further 20. Enabling billing removes the cap.

## Backup

What actually matters:

| Item | Why |
|---|---|
| paperless-ngx DB (`pgdata` volume) + `media` volume | The archive itself |
| `paperless/prompts/`, `paperless/config/` | Your customizations |
| `paperless/.env` | Config (not in git) |
| `paperless/gemini.api` | Your Gemini API keys (not in git) |

```powershell
# dump the paperless-ngx database
docker compose -f paperless/docker-compose.yml exec db `
  pg_dump -U paperless paperless > backup-paperless.sql

# export documents from paperless-ngx (its built-in exporter)
# http://localhost:8000 → Settings → Export
```

The **vector index is disposable** — it can always be rebuilt with
`POST /reindex?full=true`. No need to back up `vectordata`.

## Verifying semantic search works

```powershell
# Index status without HTTP auth (the /health and /search routes need the
# paperless session cookie; sign in at :8000 first, then open http://localhost:8090)
docker compose -f paperless/docker-compose.yml exec -T semantic-search `
  python -c "import indexer; print(indexer.status())"
```

A document containing `PERMANENT ACCOUNT NUMBER` should rank first for the PAN
query.

### Reindexing

```powershell
# incremental - only documents whose `modified` changed (runs every 5 min anyway)
docker compose -f paperless/docker-compose.yml exec -T semantic-search `
  python -c "import indexer; print(indexer.index_all())"

# full - re-embed everything. Needed after changing EMBEDDING_MODEL or EMBEDDING_DIM
docker compose -f paperless/docker-compose.yml exec -T semantic-search `
  python -c "import indexer; print(indexer.index_all(force=True))"
```

`POST /reindex` over HTTP also works, but only with a superuser session cookie.

Inspect the vector store directly:

```powershell
docker compose -f paperless/docker-compose.yml exec vectordb `
  psql -U semantic -d semantic -c "select count(*) from chunks;"

docker compose -f paperless/docker-compose.yml exec vectordb `
  psql -U semantic -d semantic -c "select paperless_doc_id, title from documents order by paperless_doc_id;"
```

## Tests

Both Python services are **uv** projects (each with its own `pyproject.toml` +
`uv.lock`). `paperless/scripts/` is a third one, because the orientation repair
it contains has logic worth testing — it caused a duplicate-detection regression
once. There is no repo-root project.

```powershell
cd paperless/keypool
uv run pytest

cd ..\semantic-search
uv run pytest

cd ..\scripts
uv run pytest
```

Coverage prints automatically (configured in `addopts`), so `uv run pytest` is
enough. Current state:

| Service | Tests | Coverage |
|---|---|---|
| `keypool` | 84 | **100%** |
| `semantic-search` | 124 | **100%** |
| `scripts` | 27 | **100%** |

Tests are pure unit tests — no Postgres, no Gemini, no network. The database and
HTTP clients are stubbed, so they run in ~2 seconds and cost nothing.

Useful variants:

```powershell
uv run pytest -q                 # quiet
uv run pytest -k quota           # only matching tests
uv run pytest --no-cov           # skip coverage for a fast loop
uv run pytest --cov-report=html  # writes htmlcov/index.html
```

### Adding or changing dependencies

Edit the `dependencies` (or `dev` group) in that service's `pyproject.toml`, then:

```powershell
cd paperless/keypool
uv lock        # update uv.lock
uv sync        # install into .venv
```

Commit `uv.lock` — the Dockerfile builds with `uv sync --frozen`, so a stale
lock fails the image build on purpose.

### Why separate projects, not one workspace

Each service's Docker build context is its own directory, so a lock file only
visible at the repo root would not reach the image. Independent projects keep
each build self-contained.

`paperless/scripts/` holds the pre-consume hook and the duplicate-check patch.
`sitecustomize.py` is mounted to `/custom` and auto-imported via `PYTHONPATH`;
`orientation.py` is shared by both so the repair cannot drift between them.

## Watching the pipeline

http://localhost:8090/pipeline — live view of every document in the OCR/title
pipeline, refreshed every 5 seconds.

| Column | Meaning |
|---|---|
| Phase | `Queued`, `OCR`, `Title`, `Done`, `Failed` |
| Elapsed | Time in the current phase (with `done/total` pages during OCR) |
| Est. remaining | Pages left × the document's own pace; time estimate otherwise |
| Progress | Pages done ÷ total pages during OCR; a time estimate otherwise |

Progress uses **real page counters** while OCR is running. paperless-gpt's
`/api/ocr/runs` only writes `pages_done`/`total_pages` when a run *ends*, but its
in-memory job store reports them live at `GET /api/jobs/ocr/{job_id}`, and the
worker bumps `pages_done` after every OCRed page. So the page shows e.g.
`2/4p · 50%` and a remaining time that actually shrinks.

Two deliberate behaviours, both fixing the old "100% / 0s while still running"
display:

- A running phase never reads 100%. Without a page signal the bar is a time
  guess, so it is capped at 95%; a phase past its learned average shows
  `over +Xs` (amber bar) rather than a misleading `0s` remainder.
- Title phase is time-estimated only. A finished OCR run records
  `pages_done == total_pages`, so a page ratio would read 100% for the entire
  title call — the exact bug being fixed.

Why it exists: paperless-gpt's own activity page (http://localhost:8080/ocr?tab=activity)
marks a run **completed the moment OCR ends**, then generates the title with no
record at all. During that gap the page looks idle while the worker is blocked —
measured gaps were 1m34s, 5m21s and 11m37s on real documents. This page
reconstructs both phases from paperless-ngx tags plus paperless-gpt's
`/api/ocr/runs`, so the hidden phase is visible.

Raw JSON: `GET http://localhost:8090/pipeline/status` (needs the paperless session
cookie, same as the page).

How the averages are learned:

- **OCR** — `started_at` → `finished_at` from each run record.
- **OCR per page** — the same duration ÷ the run's `total_pages`, used to
  estimate a document before its first page finishes.
- **Title** — paperless-gpt does not record it, so it is derived as OCR finish
  → the document's `modified` timestamp, which paperless-ngx bumps when it
  applies the new title. Edits more than an hour later are ignored.

All are rolling 10-sample averages, held in memory and de-duplicated, so the
5-second refresh does not weight them by polling frequency. They reset when the
container restarts and are empty until a few documents have passed through.

The **Recent runs** table below the live view records each OCR and title phase
as a separate row (`pipeline_runs.run_type`), including which model and which
`gemini.api` key (`Key`, 1-based) served each phase, and how long it took.

## Common problems

| Symptom | Cause | Fix |
|---|---|---|
| New doc has no text | Tesseract is off; Gemini hasn't run yet | Wait, or check the `ocr-title` tag and paperless-gpt logs |
| Upload fails, `Invalid rotation (0)`, no document created | Phone wrote EXIF Orientation `0`; img2pdf rejects it | Handled by the pre-consume hook. If it persists, check `PAPERLESS_PRE_CONSUME_SCRIPT` is set and the script is executable |
| OCR never runs | `ocr-title` tag missing (native workflow disabled or not matching) | Check Settings → Workflows → *Auto OCR + Title* is enabled |
| Title unchanged, tag stuck on `ocr-title` | paperless-ngx unreachable during update | Retried automatically; otherwise re-add the tag |
| Filename didn't change | Format only applies on save | `docker compose ... exec webserver document_renamer` |
| `paperless.W003` in webserver log | `PAPERLESS_OCR_MODE` value invalid | Use `auto`, `force`, `off` or `redo` — not `skip`/`none` |
| `429 ... limit: 20` | Google free-tier daily quota | keypool rotates automatically; add more keys to `gemini.api` |
| `503 ... high demand` | Google capacity | Transient; retries handle it |
| OCR job hangs forever | Single worker blocked by a slow call | Restart paperless-gpt. 2–5 min/page is normal; keypool caps a single call at 900s |
| Semantic search returns nothing | Indexer hasn't run, or docs have empty `content` | `POST /reindex`, then check `/health` |
| `column cannot have more than 2000 dimensions` | `EMBEDDING_DIM` > 2000 | Set `EMBEDDING_DIM` ≤ 2000 (1536 recommended) |
| `connection to server at "vectordb" ... refused` | Postgres still initializing on first boot | Retried automatically; if persistent, check `vectordb` logs |
| Results stop matching after model change | Old vectors from a different model | `POST /reindex?full=true` |

## Security posture

- `paperless-ngx` (8000) has its own login.
- `semantic-search` (8090) requires the paperless session cookie
  (`REQUIRE_SESSION_AUTH=true`), filters results to the caller's permitted
  documents, and only a superuser may `POST /reindex`.
- `paperless-gpt` (8080) has no auth of its own but is bound to `127.0.0.1`.
- Do not expose 8090 to the internet without a reverse proxy that terminates
  HTTPS and forwards the session cookie.

## Two-way sync (local <-> cloud)

`paperless/sync/` keeps the local and cloud paperless-ngx instances in sync
over their REST APIs. See [`paperless/sync/README.md`](../paperless/sync/README.md).

```powershell
cd paperless\sync
python sync.py --dry-run      # show the plan (no changes)
python sync.py                # both directions + settings cloud -> local
python sync.py --push         # local -> cloud only (local is the source)
python sync.py --pull         # cloud -> local only (cloud is the source)
python sync.py --delete       # propagate deletions (soft delete to trash)
```

- Documents are matched by SHA-256 of their original file (`checksum`);
  labels are created by name; owners are mapped by username and auto-created on
  the target **inactive** without a password (an admin must activate and set a
  password); `--delete` tombstones prevent resurrection.
- No re-OCR: the target's native workflows are disabled during the import and
  the OCR content is patched back from the source.
- State lives in `paperless/sync-state.json` (gitignored); config in
  `paperless/sync/.env` (gitignored, copy `.env.example`).
- The cloud instance is the golden source: it was exported with
  `document_exporter` and seeded into a freshly wiped local instance with
  `document_importer` (see the sync README for the exact steps).

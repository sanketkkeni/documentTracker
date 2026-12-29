# AGENTS.md

Orientation for AI coding assistants working in this repository. Read this before
opening files. Deeper detail lives in [`docs/`](./docs/).

## What this project is

A **self-hosted personal document archive** for scans (mostly photos of paper)
and PDFs in **English, Hindi and Marathi**, including **handwritten** material.
The owner wants to find documents by meaning, e.g. searching "PAN card number"
should surface a document that says "Permanent Account Number".

It is **not an application codebase**. It is infrastructure: a Docker Compose
stack wiring together three third-party tools plus one small custom Python
service written for this repo.

## The stack

Defined entirely in `paperless/docker-compose.yml` (project name `paperless`).

| Service | Role |
|---|---|
| `webserver` (paperless-ngx) | The archive. Owns documents, serves UI/API on **:8000**. **Tesseract is disabled** (`PAPERLESS_OCR_MODE=off`) |
| `db` (postgres:16) | paperless-ngx's database |
| `broker` (redis:7) | paperless-ngx task queue |
| `keypool` | **Custom code in this repo**. Gemini API key rotation proxy (:8091, internal only) |
| `paperless-gpt` | Gemini OCR + AI titles via workflow `ocr-title`, UI on **:8080** |
| `vectordb` (pgvector/pgvector:pg16) | Vector store |
| `semantic-search` | **Custom code in this repo**. Indexer + search API + search page on **:8090** |

Only three directories contain first-party code/config:

- `paperless/semantic-search/` — Python/FastAPI vector search service, plus the
  pipeline watcher page at `/pipeline` (see below)
- `paperless/keypool/` — Python/FastAPI Gemini key-rotation proxy
- `paperless/prompts/`, `paperless/config/`, `paperless/docker-compose.yml`,
  `paperless/.env`, `paperless/gemini.api` — configuration

Both Python services are **uv** projects (own `pyproject.toml` + `uv.lock`);
their Dockerfiles use `uv sync --frozen --no-dev`. Tests are **pytest + coverage**
at 100% each — run `uv run pytest` inside the service directory. Do not add a
root workspace; each build context is a single service directory.

`New folder/` is the owner's **personal source document images**. It is
gitignored. Never modify, move, delete or index it.

## How the pieces connect

```
file → paperless/consume/ → paperless-ngx (Tesseract OFF, no text for scans)
       → native workflow "Auto OCR + Title" adds tag `ocr-title`
       → paperless-gpt workflow: Gemini OCR → content (+ English translation)
                                 then Gemini title → "Doc name - Person name"
       → tag becomes `ocr-title-done`
       → paperless-ngx applies filename format → file renamed
       → semantic-search indexer (every 5 min) → pgvector
       → http://localhost:8090 (natural-language search)
```

Four things that surprise people:

1. **Tesseract is deliberately off.** A newly consumed scan has *no* text until
   the Gemini workflow finishes. Do not "fix" this.
2. **Tagging is automatic.** A native paperless-ngx workflow (in its DB, named
   *Auto OCR + Title*) adds `ocr-title` to every new document. No manual tagging.
3. **OCR runs before the title** (`enable_ocr: true`), so titles come from clean
   Gemini text. `ocr-title` is a paperless-gpt **AI workflow**, not the older
   OCR-only `paperless-gpt-ocr-auto` tag.
4. **Renaming is paperless-ngx's job**, not paperless-gpt's. It re-applies
   `PAPERLESS_FILENAME_FORMAT` whenever a title is saved.

## Key facts / decisions already made (do not "fix" these)

- **`PAPERLESS_OCR_MODE: off`** is intentional — no Tesseract garbage. Valid
  values are only `auto|force|off|redo`; `skip` and `none` are rejected.
- **`PAPERLESS_FILENAME_FORMAT: "{created_year}/{title}"`** — the person name is
  part of the title, so there is no `{correspondent}` segment (that produced a
  `none/` folder). Renaming is paperless-ngx's job.
- **`OCR_PROCESS_MODE: image`** is intentional. Page-by-page high-DPI JPEG beats
  `whole_pdf` for handwriting.
- **No `GOOGLEAI_THINKING_BUDGET` or `GOOGLEAI_THINKING_LEVEL`.** paperless-gpt
  only supports the deprecated integer `thinkingBudget`; `GOOGLEAI_THINKING_LEVEL`
  does not exist and is silently ignored. Setting budget to 0 risks HTTP 400 on
  Gemini 3.x. Leave unset.
- **`EMBEDDING_DIM=1536`**, not 3072. pgvector's HNSW index hard-fails above 2000
  dimensions. Gemini's `output_dimensionality` truncates to fit.
- **Postgres data uses named Docker volumes**, never Windows bind mounts
  (WSL2 corruption). `data`, `media`, `pgdata`, `redisdata`, `vectordata`.
- **Companion search page, not merged into paperless-ngx search.** The owner
  chose a separate UI at :8090 over reverse-proxying paperless-ngx.
- **`.env` values require container *recreation*** (`up -d --force-recreate`),
  not `restart`. This bites repeatedly. **Exception:** `gemini.api` is read live
  (mtime-checked), so adding a key needs no restart.
- **Secrets belong in `paperless/.env` and `paperless/gemini.api`** (both
  gitignored). Never hardcode keys in `docker-compose.yml`.
- **Do not recreate `webserver` while a workflow is mid-run.** The update step
  fails with `connection refused` and the document is reprocessed (a second paid
  OCR pass). Wait for the queue to drain.
- **Android photos carry EXIF Orientation `0`, which `img2pdf` rejects.** That
  fails the whole consume before OCR runs (no document, no `ocr-title` tag).
  The repair lives in `paperless/scripts/orientation.py`; `fix-orientation.py`
  runs it as `PAPERLESS_PRE_CONSUME_SCRIPT` (before parsing).
- **The repair must *detect* the angle, not assume upright.** An invalid tag
  means the metadata is corrupt, so writing `1` stores a sideways scan sideways.
  `orientation.py` shells out to **Tesseract OSD** (`--psm 0`) and maps its
  `Rotate:` value to EXIF (`0→1, 90→6, 180→3, 270→8`). Every failure mode falls
  back to tag `1`, i.e. the old behaviour. OSD must stay **deterministic** for
  identical bytes or the two dedupe candidate hashes diverge.
- **A *valid* EXIF tag can still be stale — do not trust it.** The marriage
  certificate arrived as Orientation `1` ("upright") with 4096×3072 landscape
  pixels needing 270°; honouring EXIF stored it sideways with no error anywhere.
  So OSD also second-guesses valid rotation tags (`1/3/6/8`, never the mirrored
  `2/4/5/7`, which OSD cannot express) and overrides EXIF only on a *strong*
  disagreement — `PAPERLESS_ORIENTATION_MIN_VALID_CONFIDENCE`, default `5.0`,
  above the invalid-tag floor of `1.5`. Measured over the live set: it corrected
  the one stale tag and left the other eight alone; a handwritten slip scoring
  `1.65` was correctly ignored. `decide_repair()` is the single entry point both
  callers use — do not reintroduce an "invalid tag only" gate.
- **Documents already stored sideways need a re-archive, not a re-upload.** The
  fix runs at consume time. Correct the stored original's tag, then
  `document_archiver --document <id> --overwrite --processes 1` to regenerate
  the PDF. Two traps: the archiver's default fork pool dies with `Apps aren't
  loaded yet` (`--processes 1` avoids it), and rewriting the original changes
  its bytes, so **re-save `Document.checksum`** from the new file afterwards —
  otherwise the stored hash no longer matches and a future re-upload slips past
  dedupe. `archive_checksum` is updated by the archiver itself.
- **Stored checksums are of the *repaired* file, so dedupe must hash the repair
  too.** paperless-ngx stores the checksum of the working copy it parsed, which
  `fix-orientation.py` has already repaired — but a re-upload is hashed raw. Left
  alone, a phone photo never matches and every re-upload becomes a duplicate
  document (this happened: docs 34 and 40 were the same source file).
  `sitecustomize.py` therefore checks **two** candidate hashes: the raw file and
  a repaired scratch copy, gated on `decide_repair()` so stale-but-valid tags are
  covered too. It must never repair the original in place — the consume worker
  has no write permission there, and silently failing to do so makes the whole
  check skip.
- **Duplicate uploads are rejected, but trashed documents don't count.**
  `PAPERLESS_CONSUMER_DELETE_DUPLICATES=true` makes a re-uploaded file fail fast
  instead of double-ingesting (and double-paying for OCR). Upstream matches
  against `Document.global_objects`, which *includes* trashed documents, so this
  repo narrows it to live documents via `paperless/scripts/sitecustomize.py`
  (auto-imported through `PYTHONPATH=/custom`, gated on
  `PAPERLESS_DEDUPE_IGNORE_TRASH`). That is a monkeypatch, not a setting — it
  targets `ConsumerPreflightPlugin.pre_check_duplicate` and no-ops harmlessly if
  an upgrade renames it. To *reprocess* an existing document, add the
  `ocr-title` tag; do not re-upload the file.

## The OCR + title workflow

Two files in `paperless/prompts/workflows/ocr-title/`:

| File | Role |
|---|---|
| `workflow.json` | Trigger `ocr-title`, completion `ocr-title-done`, `enable_ocr: true`, `generate_titles: true`, all other steps off |
| `title_prompt.tmpl` | Requests `Document name - Person name`; person omitted if not identifiable |

paperless-gpt re-reads these every poll cycle (no restart needed) and creates the
tags in paperless-ngx on startup. The **native** paperless-ngx workflow that adds
`ocr-title` to new documents lives in its database, not in this repo — recreate
it via `POST /api/workflows/` if the DB is rebuilt.

## Gemini traffic goes through keypool

**Never call Gemini directly from first-party code.** Both callers are pointed at
`keypool` so one daily quota exhaustion doesn't stop the pipeline:

| Caller | Env var | Line |
|---|---|---|
| `paperless-gpt` | `GOOGLE_GEMINI_BASE_URL=http://keypool:8091` | generation (OCR + title) |
| `semantic-search` | `EMBEDDING_BASE_URL=http://keypool:8091` | embedding |

`keypool` replaces the key on every request and rotates transparently. It tracks
**buckets of `line:model`** (e.g. `generation:gemini-3.8-flash`), because
Google's free-tier quota is per **model** per day, not per key — an exhausted
OCR model doesn't block the title model or embeddings. A `429` is classified by
`quotaId`/`retryDelay`: **per-day** parks the key for that model until midnight
Pacific; **per-minute** just skips it for the current request.

`LLM_MODEL` (title/tags, text-only) is **`gemini-3.5-flash-lite`** while
`VISION_LLM_MODEL` (OCR, image) is **`gemini-3.8-flash`**, deliberately split so
each has its own daily quota bucket and a busy OCR day can't stall titles.

**keypool also falls back across models.** `paperless/gemini-ocr-models.api` is an
ordered list (`3.8-flash → 3.7-flash → 3.6-flash → 3.5-flash → 3.5-flash-lite`);
when the primary fails on *every* key — `503` "model experiencing high demand",
or out of daily quota — keypool retries the same request on the next model by
rewriting the model segment of the path. `VISION_LLM_MODEL` therefore stays on
the primary and paperless-gpt never learns a substitution happened.

Two rules that must not be "simplified": **only the primary expands into a
chain** (otherwise a busy OCR model would start serving title calls), and
**model switching happens after key rotation is exhausted**, not instead of it.
Any model that serves a request is recorded in `vision.last_ocr` on `/health`,
and every log line names the model (`..., fallback` marks a substitution).

**`last_used` is not the OCR model — read `last_ocr`.** OCR and title are both
`generateContent` on the `generation` line, and the title runs about a second
after the OCR, so `last_used` ends up holding the *title* model. The pipeline
page labels its pill "OCR model", so it reads `last_ocr`; using `last_used`
there showed "gemini-3.5-flash-lite (fallback)" while OCR had in fact been
served by `3.6-flash`. Only a request for the primary model sets `last_ocr`,
which is what keeps the title model out of it.

**`last_title`, `last_ocr_key` and `last_title_key` complete the picture.** A
generation request for a model that is *not* the primary sets `last_title`
instead of `last_used`, and the key that served each phase is recorded
(`last_ocr_key` / `last_title_key`, 1-based `gemini.api` line). The pipeline
history writes all four per run, so each OCR and title row shows the model and
key that actually served it.

**An empty `200` is also a fallback trigger, and it must skip keys.** Google can
answer `200 OK` with a candidate carrying no content; paperless-gpt then fails
the page with `a candidate with no content`. `empty_candidate()` detects it and
**breaks out of the key loop to the next model** — deliberately not rotating
keys, because the emptiness is a property of (model, page), so other keys would
repeat the same expensive OCR call for the same nothing. Measured on doc 51:
`3.6-flash` answered empty while `3.5-flash` transcribed it fully. It only fires
on `200` + JSON + a top-level `candidates` key, so embeddings (no candidates
key) and error bodies are never misread.

paperless-gpt's own activity page (`:8080/ocr?tab=activity`) **cannot** show the
real model — it reports the configured `VISION_LLM_MODEL` because it never sees
the response's model. Use keypool's logs or `:8090/pipeline` for the truth.

Keys live in `paperless/gemini.api` (one per line, one project each). Quota is
**per project, not per key** — multiple keys in one project share a quota. The
file is re-read on mtime change, so adding a key needs no restart.

`GOOGLEAI_API_KEY` / `EMBEDDING_API_KEY` stay in `.env` because the callers
validate they are non-empty — and they are repurposed as the keypool **shared
token**: keypool checks the value against `KEYPOOL_TOKEN` (401 on mismatch) and
then substitutes a real key from `gemini.api`. Set all three to the same value.
`/health` stays open (the pipeline page reads it); the proxy routes do not.

State is in memory: a keypool restart retries key #1 once, gets a 429, and
rotates again. That is expected.

## The custom service (`paperless/semantic-search/`)

| File | Responsibility |
|---|---|
| `app.py` | FastAPI: `GET /`, `GET /health`, `GET /search`, `POST /reindex`, `GET /pipeline`, `GET /pipeline/status`, `GET /pipeline/runs` |
| `indexer.py` | Background poll of paperless-ngx, chunk + embed, write to pgvector |
| `pipeline.py` | Live OCR/title phase tracking for the watcher page; writes durable run history |
| `db.py` | Schema (auto-rebuilds on dim change), upserts, cosine search, run history |
| `embedders.py` | Provider abstraction: `Gemini` / `OpenAI` / `Voyage`, selected by env |
| `static/index.html` | Single-page search UI, no framework, no build step |
| `static/pipeline.html` | Pipeline watcher UI, no framework, no build step |

**The static pages use RELATIVE URLs on purpose.** `fetch('search?q=')` and
`href="pipeline"`, not `/search` and `/pipeline`. In the cloud the UI is served
under `/semantic/` (Caddy `handle_path`), and absolute paths would hit
paperless-ngx instead. Relative paths work at both `/` and `/semantic/`.

**Session auth.** Both compose files set `REQUIRE_SESSION_AUTH=true`: every
request must carry paperless's `sessionid` cookie (validated by calling
`GET {PAPERLESS_BASE_URL}/api/profile/`), and a missing/invalid session gets a 400
login page — well, a 401 one. Results are filtered to the caller's permitted
documents (`allowed_doc_ids`), and `POST /reindex` additionally requires a
superuser. That gives the search UI single sign-on with paperless because it is
served from the same hostname. Tests and bare local runs leave the flag off.

**The pipeline page exists because paperless-gpt's activity page hides the title
phase.** An OCR run is marked `completed` when OCR ends, then the title call runs
unrecorded — measured gaps of 1m34s to 11m37s where the worker was busy but the
page looked idle. `pipeline.py` reconstructs both phases: a document with the
`ocr-title` tag whose latest run is `completed` is in the **title** phase. Title
duration is approximated as OCR finish → document `modified`, since nothing
records it. Averages are rolling, de-duplicated, in memory. Do not "simplify"
this by trusting the run status alone — it cannot see the title phase.

**Progress uses real page counters, never `elapsed / average`.** `/api/ocr/runs`
only writes `pages_done`/`total_pages` when a run *ends*, but paperless-gpt's
in-memory job store reports them live at `GET /api/jobs/ocr/{job_id}`, and the
worker bumps `pages_done` after every OCRed page. `status()` polls that endpoint
for `in_progress` runs only (finished jobs are pruned → 404) and `compute()`
turns the counters into `progress` and `remaining` using the document's own pace,
falling back to a rolling `_ocr_seconds_per_page`. Two rules that must not be
reverted: **a running phase is capped at 95%** (a time guess must never read
100%), and **only the OCR phase uses page counters** — a finished run records
`pages_done == total_pages`, so applying a page ratio to the title phase reads
100% for the whole title call. Overruns surface as `over_by` (`over +Xs`, amber
bar), never as a false `0s` remainder.

**Run history is durable in `pipeline_runs`.** `pipeline.record_history()` (called
from `status()`) records each run once, keyed by paperless-gpt's `job_id`, and
writes the title phase as its **own row** (`run_type='title'`, job id
`"{ocr_job_id}:title"`, `db.upsert_title_run()`) when the document reaches
`ocr-title-done` — not as columns on the OCR row. `run_type` (`'ocr'` | `'title'`)
defaults to `'ocr'` so rows predating it are still correct. `llm_model`
(formerly `ocr_model`; `init_schema()` renames it in place) is a snapshot of
keypool's `last_ocr` on OCR rows or `last_title` on title rows, taken at that
moment — keypool knows the model but not the document, paperless-gpt knows the
document but only the configured model — so it assumes the single-threaded OCR
worker. `api_key` is the 1-based `gemini.api` line that served the run, from the
same snapshot (`last_ocr_key` / `last_title_key`). Failed runs get `NULL` for
both, not a guess. The OCR insert is
`ON CONFLICT DO UPDATE` that touches **only**
the two file-name columns, so a restart cannot overwrite a good `llm_model`
snapshot with a stale one. History accrues while `/pipeline` is
open (5 s poll); there is no background poller by design.

`source_file` / `processed_file` store paperless-ngx's `original_file_name` and
the processed name with the API's date prefix stripped — **names, not absolute
paths**; the API exposes no full path. `archived_file_name` is a *display* name:
`get_public_filename()` builds it from `str(document)`, which starts with
`created.isoformat()`, so it reads `2026-11-30 Title.pdf` while the file on disk
is `Title.pdf`. `pipeline.stored_filename()` strips that. It also drops the
collision counter (`_01`) because the API exposes no `archive_filename`.

Those two columns *are* refreshed on conflict (`COALESCE(EXCLUDED..., existing)`),
because the processed name changes when paperless-ngx applies the title, after
the row exists. `ocr_model` must never be refreshed that way.

Only the document's **newest** run may carry the title phase: retries create
several rows, and crediting each of them produced duplicates with inflated
durations (doc 50 had 9 titled rows up to 3253s before this was fixed).

Provider switching is **env-only** (`EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`,
`EMBEDDING_DIM`, `EMBEDDING_API_KEY`) followed by a full reindex. Adding a new
vendor means one class in `embedders.py` plus one branch in `make_embedder()`.

## Environment (Windows mini PC, Docker Desktop / WSL2)

- Shell commands in docs are **PowerShell**.
- Use `-UseBasicParsing` with `Invoke-WebRequest` (IE engine error otherwise).
- Compose invocation: `docker compose -f paperless/docker-compose.yml <cmd>`.
- Do not `sleep` in a loop to wait on services; check logs or poll `/health`.

## External dependencies and their failure modes

- **Gemini (Google AI)** — used for OCR (generation) and embeddings. Quotas are
  **separate per API line**. Free tier is 20 generate requests/day; embeddings
  have their own bucket. See `429` in logs.
  - `429 RESOURCE_EXHAUSTED` → quota. `503 UNAVAILABLE` → transient capacity.
- **API key formats**: both `AIza...` (legacy) and `AQ.Ab...` (new from mid-2026)
  are valid. An `AQ.` key is not a bug.
- **paperless-gpt has no per-request timeout** for Google calls, and the OCR
  worker is single-threaded — one stalled call blocks the queue. Restart clears it.

## Conventions

- Keep changes tightly scoped; do not touch unrelated services, volumes or
  settings.
- Validate compose changes with
  `docker compose -f paperless/docker-compose.yml config` before applying.
- Prefer explicit, readable Python over cleverness; this is a small ops service.
- Documentation lives in `docs/` — update the relevant doc when behaviour
  changes.
- **Record gotchas as you go.** Whenever you fix a non-obvious problem — a bug, a
  deployment surprise, a PowerShell/OCI/Docker/quirk — add it to `gotchas/` in
  the *same* change, not later. Append a section to the relevant themed file, or
  create a new kebab-case file and add one row to `gotchas/README.md`. One
  problem per section: symptom first, then cause, then fix. Never one big file.
  Rule of thumb: if diagnosing it cost more than a few minutes, it belongs here.

## Cloud deployment (`cloud/`) — START HERE for Oracle work

Two independent deployments share this repo: the **local** Windows stack
(`paperless/`) and the **cloud** stack (`cloud/`). They never overlap;
`paperless/docker-compose.yml` is local-only and must not be modified for cloud.

### Hard rules

- **Always Free only.** Never size an A1 instance above **2 OCPU / 12 GB**, and
  never let boot + block volumes exceed **200 GB combined**. The 4 OCPU / 24 GB
  figure is the 30-day trial and bills afterwards. `Assert-AlwaysFreeShape` and
  `Assert-BlockVolumeBudget` in `OciCommon.psm1` enforce this — call them before
  any create. If a change could cost money, **stop and flag it to the user**.
- **Billing model (since 2026-12-28):** the tenancy is **Pay-As-You-Go** and the
  archive runs **on demand** on `VM.Standard.E5.Flex` (1 OCPU / 6 GB, measured
  **$0.042/hour**). It stops itself 5 min after the last web request
  (`wake-idle-stop.timer` on the VM) and wakes on visit via the OCI Function in
  `cloud/functions/wake-helper/` (auto-start + loading page, then 302; every
  request is token-gated by `WAKE_TOKEN`). Never
  leave it running 24/7. Measured costs and the budget guard: `docs/costs.md`.
- **Scripts must be idempotent.** Every numbered script does get-or-create by
  display name. Re-running the whole sequence must be a no-op.
- **SSH is restricted to `$SshSourceCidr`** for port 22 only; 80/443 stay
  `0.0.0.0/0`. Re-run `1-create-network.ps1` after the admin IP changes.
- **Images are pinned by repo digest**, not `:latest` (local paperless-ngx 3.1.3,
  cloud 3.6.0, paperless-gpt v0.31.0). Do not reintroduce `:latest`.
- **`.ps1` files must be ASCII-only; `.sh` files must be LF.** PowerShell 5.1
  reads BOM-less UTF-8 as ANSI and an em-dash breaks parsing; CRLF breaks bash.
  See `gotchas/powershell.md`.
- **Use `Invoke-Oci`**, never `& oci` directly — it separates stderr from stdout
  and judges success by exit code.

### Layout

```
cloud/
├── functions/wake-helper/      # OCI Function + API Gateway: wake URL, auto-start, loading page
├── lockout/                    # custom Django app: locks a user after 5 failed logins
├── scripts/
│   ├── 00-config.example.ps1   # committed template; copy to 00-config.ps1
│   ├── 00-config.ps1           # real OCIDs/names (gitignored)
│   ├── oci-auth.ps1            # DPAPI passphrase + Invoke-Oci
│   ├── OciCommon.psm1          # pure helpers + cost guards (unit-tested)
│   ├── 1-create-network.ps1    # compartment, VCN, IGW, route, sec list, subnet
│   ├── wake-idle-stop.py       # stops the instance after 5 min without web traffic
│   ├── install-idle-stop.sh    # installs the idle-stop systemd timer on the VM
│   ├── instance-on.ps1 / instance-off.ps1
│   ├── 9-inventory.ps1         # regenerates cloud/resources.md
│   ├── rotate-oci-key-passphrase.ps1
│   └── tests/
│       ├── OciCommon.Tests.ps1
│       └── run-tests.ps1
└── resources.md                # generated OCID inventory (gitignored)
```

### Non-negotiable upkeep

1. **New gotcha fixed?** Add it to `gotchas/` — an existing themed file, or
   a new one plus a row in its `README.md` table. Never one big file.
2. **New reusable logic?** Put it in `OciCommon.psm1` and add a Pester test.
3. **Run the tests before finishing:**
   ```powershell
   cd cloud/scripts/tests; .\run-tests.ps1
   ```
4. **Resources changed?** Re-run `cloud/scripts/9-inventory.ps1`.

### Credentials

- Admin API key: `~/.oci/config` (DEFAULT) + DPAPI passphrase store.
- Full-admin by design (`manage all-resources IN TENANCY`) — see
  `docs/oci-key-rotation.md` for rotation, which changes the passphrase without
  changing the key pair.

## Where to look next

- `tech-docs/README.md` — full technical documentation set: architecture
  (mermaid + `architecture.drawio` / `data-flow.drawio`), infra, data model,
  backend, frontend, OCR pipeline, cloud, security, build/deploy
- `docs/README.md` — overview and quick start
- `docs/architecture.md` — services, ports, data flow, storage
- `docs/ocr-pipeline.md` — OCR config, prompt, tags, retries, troubleshooting
- `docs/semantic-search.md` — the custom service in detail
- `docs/operations.md` — commands, ingest workflow, backup, common problems
- `gotchas/` — problems already solved, one file per domain; read before debugging
- `docs/always-free.md` — Always Free limits the deployment must not exceed
- `docs/costs.md` — measured ongoing costs, sleep/wake cost model, budget guard
- `paperless/sync/README.md` — two-way local <-> cloud sync tool (documents, labels, owners, settings, deletes)
- `cloud/functions/wake-helper/README.md` — wake URL / OCI Function deploy
- `docs/oci-key-rotation.md` — rotating the OCI API key

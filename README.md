# documentTracker

A **self-hosted personal document archive** for scans and PDFs in **English, Hindi and Marathi**, including handwritten material. Drop a file in and it comes out **OCR'd, auto-titled, renamed, indexed and searchable by meaning** — a query for `PAN card number` finds a document that says `Permanent Account Number`.

Built with Docker Compose, [paperless-ngx](https://github.com/paperless-ngx/paperless-ngx), [paperless-gpt](https://github.com/icereed/paperless-gpt), PostgreSQL/pgvector, and two small custom Python services (`keypool`, `semantic-search`).

**Live (cloud)**: https://kenidocs.duckdns.org

---

## What Can You Do With It?

Think of it as a **private, searchable family archive**. Scan or photograph paperwork — certificates, bills, land records, ID cards, school marksheets — drop the files in, and they become:

- transcribed in their original language **plus an English translation**,
- titled automatically (`PAN card - Person name`) and renamed on disk,
- findable from **natural-language search** (synonyms, acronyms, cross-language).

Documents are visible to the right people: each user has their own account, documents are ownership-scoped, and the search page reuses the Paperless login. Documents added on either instance can be kept in sync with the other (see [Two-way sync](#two-way-sync-local--cloud)).

---

## Features

- **Automatic ingestion** — drop files into `paperless/consume/` or upload via the Paperless UI / API / mail ([docs/operations.md](./docs/operations.md))
- **Gemini vision OCR** — handwritten + Devanagari/English; Tesseract is deliberately disabled ([docs/ocr-pipeline.md](./docs/ocr-pipeline.md))
- **AI titles + English translation** — one `ocr-title` workflow: OCR then `Document name - Person name` ([tech-docs/05-ocr-pipeline.md](./tech-docs/05-ocr-pipeline.md))
- **Filename normalisation** — `{title}` format applied automatically on title save
- **EXIF orientation repair** — detects the correct angle with Tesseract OSD (invalid *and* stale tags), lossless ([tech-docs/05-ocr-pipeline.md](./tech-docs/05-ocr-pipeline.md))
- **Duplicate detection** — re-uploads rejected; trashed documents no longer block re-uploads ([docs/operations.md](./docs/operations.md))
- **Key rotation + model fallback** — `keypool` rotates Gemini API keys per `project/model` and falls back across OCR models ([docs/keypool.md](./docs/keypool.md))
- **Semantic search** — pgvector cosine similarity over 1536-d embeddings, with per-user document filtering ([docs/semantic-search.md](./docs/semantic-search.md))
- **Pipeline watcher** — live OCR/title phases, progress from real page counters, durable run history with model + key used ([docs/semantic-search.md](./docs/semantic-search.md))
- **Cloud deployment (on demand)** — Oracle Cloud Pay-As-You-Go VM that sleeps when idle and wakes via a serverless OCI Function; Caddy HTTPS, budget alerts, idempotent OCI scripts; typical cost ~$0.02-0.03/month ([docs/costs.md](./docs/costs.md), [cloud/README.md](./cloud/README.md), [cloud/functions/wake-helper/README.md](./cloud/functions/wake-helper/README.md))
- **Multi-user security** — session-cookie auth, ownership scoping, superuser-only reindex, explicit user deletion (reassign or purge) ([tech-docs/07-security.md](./tech-docs/07-security.md))
- **Login lockout (cloud)** — after 5 failed logins an account is deactivated until an admin unlocks it (`manage.py unlock_user` or Django admin at `/admin/auth/user/`) ([cloud/lockout/README.md](./cloud/lockout/README.md), [gotchas/paperless-auth.md](./gotchas/paperless-auth.md))
- **Two-way sync** — `paperless/sync/` keeps local and cloud in step (checksum-matched documents, labels, owners, delete propagation, no re-OCR; cloud is the golden source) ([paperless/sync/README.md](./paperless/sync/README.md))

---

## Architecture

```
                       ┌──────────────────────────────┐
  Browser / phone ────▶│ paperless-ngx :8000          │──▶ postgres:16
                       │ (archive · login · users)    │──▶ redis:7
                       └──────────────┬───────────────┘
                                      │ REST API (token)
              ┌───────────────────────┴──────────────────────┐
              ▼                                              ▼
     paperless-gpt v0.31.0                         semantic-search :8090
     (OCR + AI title workflow)                     (indexer · /search · /pipeline)
              │                                              │
              └──────────▶ keypool :8091 ◀───────────────────┘
                          (key rotation + model fallback)
                                      │
                                      ▼
                       Google Gemini API (OCR · title · embeddings)

  Cloud only: Caddy :443 ──▶ /            → webserver :8000
                            └─ /semantic/* → semantic-search :8090
```

📖 **Technical documentation**: see [`tech-docs/README.md`](./tech-docs/README.md) for the detailed mermaid architecture diagram, and [`tech-docs/architecture.drawio`](./tech-docs/architecture.drawio) / [`tech-docs/data-flow.drawio`](./tech-docs/data-flow.drawio) for the editable diagrams. Component breakdowns are in `tech-docs/01-infrastructure.md` through `tech-docs/08-build-deploy.md`.

| Layer | Technology |
|---|---|
| **Archive** | paperless-ngx (digest-pinned: local 3.1.3 / cloud 3.6.0) |
| **OCR + titles** | paperless-gpt v0.31.0 + Gemini (`gemini-3.8-flash` OCR, `gemini-3.5-flash-lite` title) |
| **Gemini gateway** | keypool (FastAPI, internal `:8091`) — key rotation + model fallback |
| **Semantic search** | semantic-search (FastAPI `:8090`) — indexer, search API, pipeline page |
| **Vector store** | pgvector/pgvector:pg16 (HNSW cosine, 1536 dims) |
| **Metadata DB** | postgres:16 |
| **Queue** | redis:7 |
| **Reverse proxy** | Caddy (cloud) — Let's Encrypt HTTPS, HSTS, `/semantic/*` |
| **Cloud** | Oracle Cloud `us-chicago-1`, PAYG on-demand VM (`VM.Standard.E5.Flex`, sleep/wake) |
| **Local runtime** | Docker Desktop (WSL2) on Windows |

---

## Project Structure

```
documentTracker/
├── README.md                     # This file
├── AGENTS.md                     # Orientation for AI coding assistants
├── code-review.md                # Security & robustness review findings
├── tech-docs/                    # In-depth technical documentation
│   ├── README.md                 # Architecture overview (mermaid)
│   ├── architecture.drawio       # Full system diagram
│   ├── data-flow.drawio          # Ingestion → OCR → search flow
│   ├── 01-infrastructure.md      # Compose services, images, ports, env, OCI
│   ├── 02-data-model.md          # paperless DB, pgvector schema, storage
│   ├── 03-backend.md             # keypool, semantic-search, ingest scripts
│   ├── 04-frontend.md            # Search page + pipeline page
│   ├── 05-ocr-pipeline.md        # Workflow, prompts, tags, orientation, dedupe
│   ├── 06-cloud-deployment.md    # Oracle Cloud, Caddy, OCI scripts, sleep/wake, lockout
│   ├── 07-security.md            # Auth, permissions, secrets, exposure
│   └── 08-build-deploy.md        # Deploy, tests, operations
├── docs/                         # Per-subsystem reference docs (costs, operations, …)
├── gotchas/                      # Problems hit, one file per domain
├── todo/                         # Parked plans (index in todo/README.md)
├── plan/                         # Deployment / roadmap notes
├── paperless/                    # Local stack (Windows Docker Desktop)
│   ├── docker-compose.yml        # 7 services
│   ├── .env.example              # All env vars (placeholders only)
│   ├── gemini-ocr-models.api     # OCR fallback model order (no secrets)
│   ├── config/settings.json      # paperless-gpt UI settings
│   ├── consume/  export/         # Bind mounts (.gitkeep)
│   ├── prompts/                  # OCR + title prompt templates, workflow
│   ├── scripts/                  # orientation.py, fix-orientation.py, sitecustomize.py
│   ├── keypool/                  # Gemini key-rotation proxy (uv project)
│   ├── semantic-search/          # Indexer + search API + static pages (uv project)
│   └── sync/                     # Two-way local <-> cloud sync (README + tests)
└── cloud/                        # Oracle Cloud deployment
    ├── docker-compose.cloud.yml  # Cloud variant (127.0.0.1 + Caddy)
    ├── .env.cloud.example
    ├── lockout/                  # Custom Django app: 5 failed logins -> deactivate
    ├── functions/wake-helper/    # OCI Function + API Gateway wake page
    ├── prefect/                  # Parked A1 capacity poller (Prefect)
    ├── README.md
    └── scripts/                  # OCI provisioning, deploy, HTTPS, inventory, teardown, idle-stop, on/off
```

---

## Prerequisites

| Tool | Needed for |
|---|---|
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) (WSL2 backend) | Running the local stack |
| PowerShell 5.1+ | All commands and cloud scripts |
| [`uv`](https://docs.astral.sh/uv/) | Running the Python tests / dev |
| Gemini API key(s) | OCR, title, embeddings (free tier: one key per Google project) |
| Oracle Cloud account + OCI CLI | Cloud deployment only (`cloud/scripts/`) |

---

## Quick Start (local)

```powershell
# 1. Environment — copy the template and fill in generated secrets
Copy-Item paperless\.env.example paperless\.env
#    generate values for every REPLACE_WITH_* (SECRET_KEY, DB/vector passwords,
#    admin password, KEYPOOL_TOKEN). Set GOOGLEAI_API_KEY and EMBEDDING_API_KEY
#    equal to KEYPOOL_TOKEN.

# 2. Gemini keys — one per Google project per line
Set-Content paperless\gemini.api "AQ.Ab...your-key"

# 3. Start
docker compose -f paperless/docker-compose.yml up -d

# 4. Create the API token, then recreate the services that use it
docker compose -f paperless/docker-compose.yml exec webserver python manage.py drf_create_token admin
#    paste it into paperless\.env as PAPERLESS_API_TOKEN, then:
docker compose -f paperless/docker-compose.yml up -d --force-recreate paperless-gpt semantic-search
```

Then create the native paperless-ngx workflow **Auto OCR + Title** (Settings → Workflows): trigger *Document Added* → assign tag `ocr-title`. On the cloud VM, `cloud/scripts/setup-workflow.py` creates it for you.

| URL | Service |
|---|---|
| http://localhost:8000 | paperless-ngx archive |
| http://localhost:8090 | semantic search (sign in at :8000 first) |
| http://localhost:8090/pipeline | OCR/title pipeline watcher |
| http://localhost:8080 | paperless-gpt activity (`127.0.0.1` only) |

Drop a file into `paperless/consume/` (or upload) and watch it go through the pipeline.

---

## Cloud Deployment

The `cloud/` directory deploys the same stack to an Oracle Cloud VM (`us-chicago-1`), running on demand (sleep / wake), with Caddy HTTPS and session single sign-on. See [`cloud/README.md`](./cloud/README.md), [`tech-docs/06-cloud-deployment.md`](./tech-docs/06-cloud-deployment.md) and [`docs/costs.md`](./docs/costs.md).

```powershell
cd cloud\scripts
Copy-Item 00-config.example.ps1 00-config.ps1   # fill in real OCIDs / SSH CIDR
. .\oci-auth.ps1; Initialize-OciAuth
.\1-create-network.ps1
.\2-create-instance.ps1
.\9-inventory.ps1
```

Then copy the stack + `.env.cloud` + `gemini.api` to `/opt/paperless` on the VM and run `5-install-docker.sh`, `6-deploy-stack.sh core`, create the API token, `6-deploy-stack.sh full`, `setup-workflow.py`, and `7-setup-https.sh <domain>`.

### Sleep & wake (cost saving)

The cloud VM is **on demand**: it stops itself after **5 minutes without web traffic** (systemd timer calling the OCI API) and wakes when anyone opens the **wake URL** - a tiny OCI Function behind API Gateway that starts the instance, shows an auto-refreshing loading page until Paperless answers, then redirects to the site. If the VM is already running, the same URL redirects straight to Paperless.

- A **reserved public IP** stays attached through stop/start, so `kenidocs.duckdns.org` is constant.
- Typical usage (2-3 short sessions a month): **~$0.02-0.03/month** at the measured $0.042/hour running rate - see [`docs/costs.md`](./docs/costs.md).
- The wake URL, reserved IP and OCIDs live in the gitignored `cloud/scripts/00-config.ps1` (the wake page is unauthenticated, so it is not in tracked files).
- Details: [`cloud/functions/wake-helper/README.md`](./cloud/functions/wake-helper/README.md), [`cloud/scripts/wake-idle-stop.py`](./cloud/scripts/wake-idle-stop.py), [`cloud/scripts/install-idle-stop.sh`](./cloud/scripts/install-idle-stop.sh).
- Quick status check: `cloud\scripts\instance-status.ps1` (prints the OCI lifecycle state + the site's HTTP status; add `-Watch` to poll). Or without OCI auth: `curl.exe -s -o NUL -w "%{http_code}" --max-time 5 https://kenidocs.duckdns.org/accounts/login/` (200 = up, 502 = booting, timeout/000 = stopped). The wake URL returns `302` when running/ready and `200` while stopped/booting (visiting it starts a stopped VM, so it is not a passive check).

### Two-way sync (local <-> cloud)

`paperless/sync/` keeps the local and cloud instances in sync over the REST
APIs: documents matched by the SHA-256 checksum of the original file, shared
labels (tags, correspondents, document types, storage paths, custom fields),
owners mapped by username (missing ones auto-created inactive, no password;
admin activates them), opt-in
delete propagation (`--delete`, soft delete to trash), no re-OCR, and cloud ->
local settings (config + workflow enabled/order; cloud is the golden source).

```powershell
cd paperless\sync
Copy-Item .env.example .env        # once: fill in LOCAL_TOKEN / CLOUD_TOKEN
python sync.py --dry-run           # show the plan, change nothing
python sync.py                     # both directions (+ settings cloud -> local)
python sync.py --push              # local -> cloud only (local is the source)
python sync.py --pull              # cloud -> local only (cloud is the source)
python sync.py --delete            # also propagate deletions to the other side's trash
```

The tool wakes the cloud VM automatically if it is asleep (its API calls also
keep the idle timer reset). State is `paperless/sync-state.json` (gitignored).
Details and the golden-seed procedure: [`paperless/sync/README.md`](./paperless/sync/README.md);
operations summary in [`docs/operations.md`](./docs/operations.md).

---

## Tests

| Project | Command | Coverage |
|---|---|---|
| `paperless/keypool` | `cd paperless/keypool; uv run pytest` | 100% |
| `paperless/semantic-search` | `cd paperless/semantic-search; uv run pytest` | 100% |
| `paperless/scripts` | `cd paperless/scripts; uv run pytest` | 100% |
| `paperless/sync` | `cd paperless\sync; python -m pytest` | unit tests (plan/diff) |
| `cloud/scripts` (Pester) | `cd cloud\scripts\tests; .\run-tests.ps1` | 53 tests |

Tests are unit tests — no Postgres, Gemini or network required.

---

## Documentation

| Where | What |
|---|---|
| [`tech-docs/`](./tech-docs/README.md) | **Start here** — architecture (mermaid + drawio), infra, data model, backend, frontend, OCR pipeline, cloud, security, build/deploy |
| [`docs/`](./docs/README.md) | Detailed per-subsystem reference (keypool, semantic search, OCR, operations, key rotation, Always Free, costs) |
| [`cloud/README.md`](./cloud/README.md) | OCI deployment, cost status, sleep/wake, login lockout, scripts, teardown |
| [`cloud/functions/wake-helper/README.md`](./cloud/functions/wake-helper/README.md) | Wake URL / OCI Function deploy runbook |
| [`cloud/lockout/README.md`](./cloud/lockout/README.md) | Login lockout: 5 failed logins -> permanent lock until admin unlocks |
| [`paperless/sync/README.md`](./paperless/sync/README.md) | Two-way local <-> cloud sync tool + golden-seed procedure |
| [`todo/`](./todo/README.md) | Parked plans (new-device login alert, …) |
| [`gotchas/`](./gotchas/README.md) | Real problems encountered and fixed, grouped by domain |
| [`code-review.md`](./code-review.md) | Security/robustness review with statuses |
| [`AGENTS.md`](./AGENTS.md) | Conventions and key decisions for contributors / AI assistants |

## Security

- **No secrets in the repo** — `.env`, `.env.cloud`, `gemini.api`, `cloud/scripts/00-config.ps1`, `cloud/resources.md` are gitignored; examples contain `REPLACE_WITH_…` placeholders.
- **Semantic search** requires the Paperless session cookie (`REQUIRE_SESSION_AUTH=true`), filters results to the caller's permitted documents (fail closed), and restricts `/reindex` to superusers.
- **Cloud** publishes only Caddy (80/443); every other port is bound to `127.0.0.1`; SSH is restricted to `$SshSourceCidr`; Caddy sets HSTS and security headers.
- **keypool** requires `KEYPOOL_TOKEN` on proxy routes; it is internal-only.
- **Images** are pinned by repo digest; **OCI** scripts enforce Always Free limits before creating resources.

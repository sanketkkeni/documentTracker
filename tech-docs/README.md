# documentTracker — Technical Architecture

## Overview

Self-hosted **personal document archive** for scans and PDFs in **English, Hindi and Marathi**, including handwritten material. Documents are OCR'd by Gemini, auto-titled, renamed, indexed into a vector store, and searched by **meaning** — a query for `PAN card number` finds a document that says `Permanent Account Number`.

The repo contains **two deployments of the same stack**:

| Deployment | Location | Key difference |
|---|---|---|
| **Local** | `paperless/` on Windows + Docker Desktop (WSL2) | Loopback-only (`localhost`), binds `C:/paperless-ngx/processed`, paperless-ngx 3.1.3 |
| **Cloud** | `cloud/` on an Oracle Cloud Always Free VM (`/opt/paperless`) | HTTPS via Caddy, all ports bound `127.0.0.1`, paperless-ngx 3.6.0 |

**Live URL**: https://kenidocs.duckdns.org (cloud; Paperless UI + `/semantic/` share one login)

---

## System Architecture

```mermaid
flowchart TB
    subgraph Users["Users"]
        Browser["Browser / Paperless Mobile"]
    end

    subgraph Local["Local — Windows + Docker Desktop (paperless/docker-compose.yml)"]
        L_Web["webserver (paperless-ngx 3.1.3)\n:8000 · Tesseract OFF"]
        L_DB[("db (postgres:16)")]
        L_Broker[("broker (redis:7)")]
        L_GPT["paperless-gpt v0.31.0\n127.0.0.1:8080"]
        L_Keypool["keypool :8091\nkey rotation + model fallback"]
        L_Vector[("vectordb (pgvector:pg16)\n127.0.0.1:15432")]
        L_Search["semantic-search :8090\nindexer + /search + /pipeline"]
    end

    subgraph Cloud["Oracle Cloud — Always Free A1 (/opt/paperless)"]
        Caddy["Caddy :443\nHTTPS · HSTS · /semantic/*"]
        C_Web["webserver (paperless-ngx 3.6.0)\n127.0.0.1:8000 · Tesseract OFF"]
        C_Keypool["keypool :8091\nkey rotation + model fallback"]
        C_Stack["db (postgres:16) · broker (redis:7)\npaperless-gpt v0.31.0\nvectordb (pgvector:pg16)"]
        C_Search["semantic-search :8090\n127.0.0.1 only"]
    end

    Gemini["Google Gemini API\ngenerativelanguage.googleapis.com"]

    Browser -->|"HTTP :8000"| L_Web
    Browser -->|"HTTP :8090"| L_Search
    Browser -->|"HTTPS / and /semantic/*"| Caddy
    Caddy -->|"/"| C_Web
    Caddy -->|"handle_path /semantic/*"| C_Search

    L_Web --> L_DB
    L_Web --> L_Broker
    L_GPT -->|"REST API"| L_Web
    L_GPT --> L_Keypool
    L_Search -->|"/api/documents"| L_Web
    L_Search --> L_Vector
    L_Search --> L_Keypool

    C_Web --> C_Stack
    C_Search -->|"/api/documents"| C_Web
    C_Search --> C_Stack
    C_Search --> C_Keypool

    L_Keypool --> Gemini
    C_Keypool --> Gemini
```

A complete, editable diagram is in `tech-docs/architecture.drawio`; the ingestion/search step-by-step flow is in `tech-docs/data-flow.drawio`.

---

## Component Overview

| Layer | Technology | Purpose |
|---|---|---|
| Archive | **paperless-ngx** (digest-pinned) | Documents, tags, users/permissions, UI + REST API on `:8000` |
| OCR + titles | **paperless-gpt v0.31.0** + Gemini | AI workflow `ocr-title`: vision OCR → content, then AI title |
| Gemini gateway | **keypool** (custom FastAPI, internal `:8091`) | Rotates API keys per `line:model` bucket + OCR model fallback |
| Semantic search | **semantic-search** (custom FastAPI, `:8090`) | Indexer + vector search + pipeline watcher page |
| Vector store | **pgvector/pgvector:pg16** (`vectordb`) | Chunks, embeddings (1536-d), run history |
| Metadata DB | **postgres:16** (`db`) | paperless-ngx database |
| Queue | **redis:7** (`broker`) | paperless-ngx task queue |
| Ingest scripts | `paperless/scripts/` | EXIF orientation repair + trash-aware duplicate detection |
| Reverse proxy | **Caddy** (cloud only) | HTTPS / Let's Encrypt, `/semantic/*` routing, security headers |
| Cloud infra | Oracle Cloud Always Free (`cloud/scripts/`) | VM, VCN, security list, deploy + inventory scripts |
| Local runtime | Docker Desktop (WSL2) | Named volumes for Postgres (never Windows bind mounts) |

---

## Core Flows

### Ingest → OCR → Title → Search

```
file dropped in paperless/consume/ (or upload via UI/API)
  → paperless-ngx consume
      1. pre-consume hook fix-orientation.py repairs EXIF tag via Tesseract OSD
      2. dedupe via sitecustomize.py (raw + repaired checksum, trash ignored)
      3. Tesseract OFF (PAPERLESS_OCR_MODE=off) → document has no text yet
  → native workflow "Auto OCR + Title" (in paperless-ngx DB) adds tag ocr-title
  → paperless-gpt AI workflow ocr-title (polls ~10s):
      1. render pages to JPEG (OCR_PROCESS_MODE=image)
      2. Gemini vision OCR (VISION_LLM_MODEL via keypool) → content + English translation
      3. Gemini title (LLM_MODEL via keypool) → "Document name - Person name"
      4. PATCH content + title, swap tag ocr-title → ocr-title-done
  → paperless-ngx applies PAPERLESS_FILENAME_FORMAT "{title}" and renames the file
  → semantic-search indexer (every 5 min): chunk + embed changed docs → pgvector
  → /semantic/ search page → top matches with links back to paperless-ngx
```

### Semantic search (per-user)

```
GET /search?q=PAN card number  (sessionid cookie required)
  → fetch_allowed_doc_ids(cookie)  — pages /api/documents/?fields=id as that user
  → embed query (Gemini, 1536d) via keypool
  → pgvector cosine search, filtered: WHERE paperless_doc_id = ANY(allowed)
  → best chunk per document → top N results
```

### Pipeline watcher

`semantic-search` reconstructs phases from paperless-ngx tags plus paperless-gpt's run data: a document with `ocr-title` whose latest run is `completed` is in the **title** phase. Live page counters come from `GET /api/jobs/ocr/{job_id}`. History is persisted to `pipeline_runs` (OCR and title as separate rows) when `/pipeline` is open.

---

## Key Technical Decisions

| Decision | Rationale |
|---|---|
| `PAPERLESS_OCR_MODE=off` | Tesseract is weak on handwriting/Devanagari; all OCR goes to Gemini. `skip`/`none` are invalid |
| OCR + title as **one** AI workflow (`ocr-title`) | `enable_ocr: true` guarantees titles derive from clean Gemini text, not Tesseract noise |
| All Gemini traffic through **keypool** | Free-tier quota is per **project, per model, per day**; keypool rotates keys per `line:model` bucket and paperless-gpt never learns a substitution happened |
| OCR fallback chain in `gemini-ocr-models.api` | Busy/out-of-quota model degrades to the next model; only the **primary** expands into a chain (title/embedding requests stay on their model) |
| Empty `200` triggers model fallback | A no-content candidate is a property of (model, page); skip remaining keys and move to the next model |
| `EMBEDDING_DIM=1536` | pgvector's HNSW index hard-fails above 2000 dims; Gemini truncates via `output_dimensionality` |
| Session auth + `allowed_doc_ids` filter | Search page reuses paperless's `sessionid` cookie (same hostname). Filtering asks paperless which docs the user may open — **fail closed** |
| Separate companion search page | Keeps paperless-ngx untouched; relative URLs work at `/` and under `/semantic/` |
| Named Docker volumes for Postgres | Windows/WSL2 bind mounts corrupt Postgres permissions; named volumes avoid it |
| Images pinned by repo digest | Avoids surprise upgrades (`:latest` removed) — local paperless-ngx 3.1.3, cloud 3.6.0, paperless-gpt v0.31.0 |
| EXIF repair before consume | Android writes Orientation `0`, which `img2pdf` rejects; OSD detects the correct tag (including stale valid tags). Dedupe hashes both raw and repaired copies |
| Always Free cost guards | `Assert-AlwaysFreeShape` / `Assert-BlockVolumeBudget` throw before creating billable resources |

---

## File Reference

| Document | What it covers |
|---|---|
| [`tech-docs/README.md`](./README.md) | This architecture overview |
| [`tech-docs/architecture.drawio`](./architecture.drawio) | Full system diagram (local + cloud + Gemini) |
| [`tech-docs/data-flow.drawio`](./data-flow.drawio) | Ingestion, OCR, indexing and search flow |
| [`tech-docs/01-infrastructure.md`](./01-infrastructure.md) | Compose services, images, volumes, ports, env, OCI resources |
| [`tech-docs/02-data-model.md`](./02-data-model.md) | paperless-ngx schema, pgvector tables, run history, storage layout |
| [`tech-docs/03-backend.md`](./03-backend.md) | keypool, semantic-search, scripts (orientation, sitecustomize, delete-user, workflow) |
| [`tech-docs/04-frontend.md`](./04-frontend.md) | Search page + pipeline page (static HTML/JS) |
| [`tech-docs/05-ocr-pipeline.md`](./05-ocr-pipeline.md) | OCR/title workflow, prompts, tags, retries, orientation repair |
| [`tech-docs/06-cloud-deployment.md`](./06-cloud-deployment.md) | Oracle Cloud stack, Caddy, OCI scripts, Always Free limits |
| [`tech-docs/07-security.md`](./07-security.md) | Auth model, permissions, secrets, network exposure, review findings |
| [`tech-docs/08-build-deploy.md`](./08-build-deploy.md) | Local/cloud deploy, tests, common operations |

Legacy/detailed notes remain in [`docs/`](../docs/) (per-subsystem reference) and [`gotchas/`](../gotchas/) (problems actually hit, by domain).

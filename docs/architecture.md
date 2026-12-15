# Architecture

## Services

All defined in `paperless/docker-compose.yml`; the project name is `paperless`,
so containers are named `paperless-<service>-1`.

| Service | Image | Port | Persistent data | Role |
|---|---|---|---|---|
| `webserver` | `ghcr.io/paperless-ngx/paperless-ngx:latest` | 8000 | `data`, `media` volumes + binds | The archive: stores documents, serves the UI/API. **Tesseract OCR is disabled** (`PAPERLESS_OCR_MODE=off`) |
| `db` | `postgres:16` | internal | `pgdata` volume | paperless-ngx's own database |
| `broker` | `redis:7` | internal | `redisdata` volume | Task queue for paperless-ngx |
| `keypool` | built from `./keypool` | internal (:8091) | `./gemini.api` bind (ro) | Gemini key pool: rotates API keys on daily-quota exhaustion |
| `paperless-gpt` | `icereed/paperless-gpt:latest` | 8080 | `./prompts`, `./config`, `./db` binds | Gemini OCR + AI titles (workflow `ocr-title`) |
| `vectordb` | `pgvector/pgvector:pg16` | internal | `vectordata` volume | Vector store for semantic search |
| `semantic-search` | built from `./semantic-search` | 8090 | none (stateless) | Indexer + search API + companion UI |

`semantic-search` depends on `webserver` and `vectordb`. Both Gemini callers
(`paperless-gpt`, `semantic-search`) route through `keypool`.

## Data flow

### Ingestion → OCR → title → search

```
  file dropped into paperless/consume/ (or uploaded via web UI / API / mail)
             |
             v
   paperless-ngx consumes it
   Tesseract OCR is OFF (PAPERLESS_OCR_MODE=off) — no garbage text
   born-digital PDFs keep their embedded text
             |
             |  native paperless-ngx workflow "Auto OCR + Title"
             |  trigger: Document Added → action: add tag `ocr-title`
             v
   paperless-gpt AI workflow `ocr-title` (polls every ~10s)
             |
             |  1. render pages to JPEG (image mode)
             |  2. Gemini (VISION_LLM_MODEL=gemini-3.8-flash)
             |     → transcription in original script
             |     → + "English translation" section
             |  3. Gemini title prompt (workflows/ocr-title/title_prompt.tmpl)
             |     → "Document name - Person name"
             |  4. PATCH title + content; swap `ocr-title` → `ocr-title-done`
             v
   paperless-ngx applies PAPERLESS_FILENAME_FORMAT
   → file renamed: 2018/Example Document - Person Name.pdf
             |
             |  semantic-search indexer polls every 5 min,
             |  re-embeds documents whose `modified` changed
             |  (and prunes documents deleted from paperless-ngx)
             v
   pgvector: chunks + embeddings
             |
             v
   http://localhost:8090  → natural-language search
```

Key points:

1. **Tesseract is off.** All OCR goes to Gemini. A scan has no text until the
   `ocr-title` workflow completes.
2. **The tag is automatic.** A native paperless-ngx workflow adds `ocr-title` to
   every new document, so no manual tagging is needed.
3. **OCR runs before the title** (`enable_ocr: true` in the workflow), so the
   title is derived from clean Gemini text rather than Tesseract noise.
4. **The rename is paperless-ngx's doing**, not paperless-gpt's — the filename
   format is re-applied whenever the title is saved.
5. **All Gemini traffic goes through `keypool`.** Both `paperless-gpt` and
   `semantic-search` are pointed at it via `GOOGLE_GEMINI_BASE_URL` and
   `EMBEDDING_BASE_URL`. It swaps in a working API key per request and rotates
   to the next key when one is out of daily quota, so neither service ever sees
   a `429` and neither needs restarting. See
   [keypool.md](./keypool.md).

```
paperless-gpt    (generation: OCR + title) ─┐
                                            ├─> keypool ─> generativelanguage.googleapis.com
semantic-search  (embeddings)             ─┘
```

`semantic-search` depends on `webserver` and `vectordb`. Everything else keeps
its original wiring.

## Data flow

### Ingestion → OCR → search

```
  file dropped into paperless/consume/
             |
             v
   paperless-ngx consumes it
   (Tesseract OCR → weak text; this is the "before" state)
             |
             |  user (or a workflow) applies tag:
             |  paperless-gpt-ocr-auto
             v
   paperless-gpt background worker (polls every ~10s)
             |
             |  render pages to JPEG (image mode)
             v
   Gemini (VISION_LLM_MODEL=gemini-3.8-flash)
    → native transcription in original script
    → + "English translation" section
             |
             |  PATCH /api/documents/{id}/  {content: ...}
             v
   paperless-ngx content field updated (searchable)
             |
             |  semantic-search indexer polls every 5 min,
             |  re-embeds documents whose `modified` changed
             v
   pgvector: chunks + embeddings
             |
             v
   http://localhost:8090  → natural-language search
```

Key point: **paperless-ngx's own Tesseract OCR is not replaced.** It still runs
on ingest and produces the initial (often poor) text. paperless-gpt *overwrites*
the `content` field when Gemini OCR runs. Because Gemini appends an English
translation, the stored text is searchable in both the original script and
English.

### Query flow

```
browser (localhost:8090)
   → GET /search?q=PAN card number
   → embed query (Gemini Embedding 2, 1536 dims)
   → pgvector: ORDER BY embedding <=> $query LIMIT 90
   → best chunk per document, top 20 returned
   → each result links to http://localhost:8000/documents/{id}/details
```

## Storage layout

| Data | Where | Notes |
|---|---|---|
| Document originals + archive PDFs | `media` Docker volume | Managed by paperless-ngx |
| paperless-ngx DB | `pgdata` Docker volume | |
| Searchable archive copies | `C:/paperless-ngx/processed` (bind) | Windows-visible view of archived documents |
| New input files | `paperless/consume/` (bind) | gitignored except `.gitkeep` |
| paperless-ngx exports | `paperless/export/` (bind) | |
| LLM prompt templates | `paperless/prompts/` (bind) | Editable, survive restarts |
| paperless-gpt settings | `paperless/config/settings.json` (bind) | |
| paperless-gpt history | `paperless/db/*.db` (bind) | SQLite |
| Vector index | `vectordata` Docker volume | Rebuildable from paperless-ngx at any time |

Postgres data directories use **named volumes**, not Windows bind mounts —
bind-mounting a Postgres data dir on WSL2/Docker Desktop corrupts permissions.

## Configuration

All configuration lives in `paperless/.env` (gitignored — never commit it).
See each subsystem doc for the variables it consumes:

- OCR: [ocr-pipeline.md](./ocr-pipeline.md)
- Search: [semantic-search.md](./semantic-search.md)

Never hardcode keys in `docker-compose.yml`; compose already interpolates them
from `.env`.

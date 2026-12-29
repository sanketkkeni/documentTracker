# Document Tracker — Documentation

Self-hosted document archive for **scanned images and PDFs in English, Hindi and
Marathi** (including handwritten material), with:

1. **LLM-powered OCR** — Gemini reads the scan, transcribes it in the original
   script, and appends an English translation. Tesseract is disabled.
2. **Automatic AI titles** — every new document gets a title like
   `PAN card - Person Name`, and the file is renamed to match.
3. **Semantic search** — find documents by *meaning*, not exact words. `PAN card
   number` finds a document that says `Permanent Account Number`.

Ingestion is fully automatic: drop a file in and it comes out OCR'd, titled,
renamed and searchable. Everything runs locally in Docker on a Windows mini PC.
Documents never leave the machine except as images sent to the Google Gemini API
for OCR/embedding.

## Contents

| Doc | What it covers |
|---|---|
| [../tech-docs/README.md](../tech-docs/README.md) | **Technical documentation set**: architecture (mermaid + drawio), infra, data model, backend, frontend, OCR pipeline, cloud, security, build/deploy |
| [architecture.md](./architecture.md) | Services, ports, data flow, storage layout |
| [ocr-pipeline.md](./ocr-pipeline.md) | How OCR works, prompts, tags, retries, troubleshooting |
| [semantic-search.md](./semantic-search.md) | The vector search service: design, config, operations |
| [keypool.md](./keypool.md) | Gemini API key rotation across projects |
| [operations.md](./operations.md) | Common commands, ingestion workflow, backup, gotchas |
| [oci-key-rotation.md](./oci-key-rotation.md) | Rotating the OCI API key (passphrase vs key pair) |
| [always-free.md](./always-free.md) | Always Free limits for the cloud deployment |
| [costs.md](./costs.md) | Ongoing costs: measured E5 rate, sleep/wake, budget guard, what is free |
| [../paperless/sync/README.md](../paperless/sync/README.md) | Two-way local <-> cloud sync (documents, labels, owners, settings, deletions) |
| [../gotchas/](../gotchas/) | Non-obvious problems hit so far, split by domain |

## At a glance

| URL | Service | Purpose |
|---|---|---|
| http://localhost:8000 | paperless-ngx | The archive UI — browse, view, edit, download |
| http://localhost:8080 | paperless-gpt | OCR run history + AI metadata suggestions |
| **http://localhost:8090** | **semantic-search** | **Natural-language document search** |
| http://localhost:8090/pipeline | semantic-search | Live OCR/title phase + elapsed time per document |
| http://localhost:8080/ocr?tab=activity | paperless-gpt | Raw OCR runs (title phase is invisible here) |

## Project layout

```
documentTracker/
├── AGENTS.md                  # orientation for AI assistants
├── docs/                      # this documentation
├── New folder/                # source documents (gitignored, personal)
└── paperless/
    ├── docker-compose.yml     # all services
    ├── .env                   # secrets + config (gitignored)
    ├── gemini.api             # Gemini API keys, one per line (gitignored)
    ├── consume/               # drop new files here for paperless-ngx to ingest
    ├── export/                # paperless-ngx exports
    ├── prompts/               # editable LLM prompt templates + workflows
    ├── config/                # paperless-gpt UI settings (settings.json)
    ├── db/                    # paperless-gpt history/OCR run log (SQLite)
    ├── scripts/               # pre-consume hooks (EXIF orientation repair)
    ├── keypool/               # Gemini API key rotation proxy (Python/FastAPI)
    └── semantic-search/       # the vector search service (Python/FastAPI)
```

## Quick start

```powershell
# from the repo root
docker compose -f paperless/docker-compose.yml up -d
```

Then open http://localhost:8090 and search in plain language.
Watch ingestion progress at http://localhost:8090/pipeline.

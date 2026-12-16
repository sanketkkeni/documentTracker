# Data Model & Storage

Three datastores + filesystem layout.

## 1. paperless-ngx PostgreSQL (`pgdata` volume, service `db`)

The archive itself — owned by paperless-ngx, not custom code. The parts that matter here:

| Entity | Notes |
|---|---|
| **Document** | `title`, `content`, `created`, `modified`, `checksum`, `archive_checksum`, `owner`, `tags`, `created`/`year`, `original_file_name`, `archived_file_name`, `deleted_at` (soft delete). `owner` is `SET_NULL` — an ownerless document is visible to **everyone** |
| **Tag** | `ocr-title` (queue), `ocr-title-done` (completion), legacy `paperless-gpt-ocr-auto`, failure tag |
| **User** | one superuser + regular users. Document visibility = owner + guardian permissions; superusers see everything |
| **Workflow** | native *Auto OCR + Title* (in DB, not in repo) — trigger Document Added → assign tag `ocr-title` |
| **Note / ShareLink / ShareLinkBundle** | cleaned up by `delete-user.py --purge` |

Key behaviours:

- **Trash**: `Document.global_objects` includes soft-deleted rows (`deleted_at` set); `Document.objects` excludes them. Upstream dedupe used `global_objects`; `sitecustomize.py` narrows it to live documents.
- **Checksums**: `checksum` is the hash of the working copy stored; `archive_checksum` is updated by the archiver. Orientation repair means the stored checksum can differ from the raw upload — dedupe checks both.
- **Renaming**: `PAPERLESS_FILENAME_FORMAT` is re-applied whenever the title is saved.
- **Tagging**: the native workflow adds `ocr-title` to every new document; paperless-gpt swaps it for `ocr-title-done`.

## 2. pgvector PostgreSQL (`vectordata` volume, service `vectordb`)

Schema created and migrated by `paperless/semantic-search/db.py` `init_schema()` (runs once per process, raises if `EMBEDDING_DIM > 2000`).

### `chunks`

```sql
CREATE TABLE chunks (
  id bigserial PRIMARY KEY,
  paperless_doc_id integer NOT NULL,
  title text,
  chunk_index integer,
  chunk_text text,
  embedding vector(1536),
  indexed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chunks_doc_idx ON chunks (paperless_doc_id);
CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops);
```

- One row per ~1000-character chunk (10% overlap) of `"{title}\n\n{content}"`.
- Default `EMBEDDING_DIM = 1536` (HNSW cap is 2000). Changing dim causes `init_schema()` to `DROP TABLE chunks` and recreate.
- Search: `1 - (embedding <=> query)` cosine similarity; best chunk per document wins.

### `documents`

```sql
CREATE TABLE documents (
  paperless_doc_id integer PRIMARY KEY,
  title text,
  modified timestamptz,
  indexed_at timestamptz NOT NULL DEFAULT now()
);
```

Change detection key: `modified` (normalised to UTC via `normalize_modified()`; paperless returns offset ISO strings while psycopg2 returns aware datetimes).

### `pipeline_runs`

Durable OCR/title history written by `pipeline.status()` while `/pipeline` is open.

```sql
CREATE TABLE pipeline_runs (
  job_id text PRIMARY KEY,          -- paperless-gpt run id; "{id}:title" for title rows
  paperless_doc_id integer NOT NULL,
  status text,
  run_type text NOT NULL DEFAULT 'ocr',  -- 'ocr' | 'title'
  llm_model text,                   -- keypool last_ocr / last_title snapshot (NULL on failure)
  api_key integer,                  -- 1-based gemini.api line that served it
  source_file text,                 -- original_file_name
  processed_file text,              -- archived_file_name with API date prefix stripped
  ocr_started_at timestamptz,
  ocr_finished_at timestamptz,
  ocr_seconds double precision,
  title_finished_at timestamptz,
  title_seconds double precision,
  recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX pipeline_runs_doc_idx
  ON pipeline_runs (paperless_doc_id, ocr_finished_at DESC);
```

Rules:

- **OCR row** inserted on first sight of a finished run (`ON CONFLICT (job_id) DO UPDATE` refreshes only file-name columns — never `llm_model`/`api_key`).
- **Title row** inserted as its own row when the document reaches `ocr-title-done`; `job_id = "{ocr_job_id}:title"`.
- Legacy `ocr_model` column is renamed to `llm_model` on an existing table (guarded on `information_schema.columns`).
- `llm_model`/`api_key` are snapshots of keypool's `last_ocr`/`last_title` and `last_ocr_key`/`last_title_key` taken at the moment the run is first seen finished; failed runs get `NULL`.
- `title_seconds` = `document.modified − ocr_finished`, ignoring gaps > 3600 s (later edits). Only the document's newest run carries the title phase.

## 3. paperless-gpt SQLite (`paperless/db/` bind)

paperless-gpt's own OCR run log / activity history. Used by `semantic-search` via `GET http://paperless-gpt:8080/api/ocr/runs`. Not designed as a long-term store — durable history lives in `pipeline_runs`.

## Filesystem layout

| Path | Where | Contents |
|---|---|---|
| `media` volume | webserver | originals, archive PDFs, thumbnails |
| `C:/paperless-ngx/processed` | local bind | host-visible copy of archived PDFs |
| `paperless/consume/` | bind | inputs (gitignored except `.gitkeep`) |
| `paperless/export/` | bind | paperless-ngx exports |
| `paperless/prompts/` | bind | `ocr_prompt.tmpl`, `title_prompt.tmpl`, workflows |
| `paperless/config/settings.json` | bind | paperless-gpt UI settings |
| `paperless/db/` | bind | paperless-gpt SQLite |
| `paperless/.env` | gitignored | compose env |
| `paperless/gemini.api` | gitignored, ro | Gemini API keys (one per line) |
| `paperless/gemini-ocr-models.api` | tracked, ro | OCR fallback model order |
| `cloud/resources.md` | gitignored | generated OCID/IP inventory |
| `cloud/scripts/00-config.ps1` | gitignored | real tenancy/name config |
| `New folder/` | gitignored | owner's source document images — never modified or indexed by the repo |

## Access control data flow

```
User (sessionid cookie)
  → semantic-search middleware validates via /api/profile/
  → fetch_allowed_doc_ids(cookie) pages /api/documents/?fields=id as that user
  → db.search(..., allowed_docs=[...]) adds AND paperless_doc_id = ANY(%s)
  → /pipeline/status and /pipeline/runs filter by the same set
```

Allowed set is cached 60 s per cookie; errors return an empty set (**fail closed**).

## Deleting a user

`cloud/scripts/delete-user.py` makes the outcome explicit — default is inspect-only:

```bash
# inspect (no changes)
python delete-user.py --username member
# hand documents + labels to another user, then delete account
python delete-user.py --username member --reassign-to admin --yes
# delete documents + files, notes, share links, then account
python delete-user.py --username member --purge --yes
# also delete owned labels instead of releasing them to everyone
python delete-user.py --username member --purge --delete-labels --yes
```

Why this exists: deleting a user via the UI leaves their documents with `owner = NULL`, and ownerless documents are visible to **every** user. `--reassign-to` and `--purge` are mutually exclusive; superusers require `--allow-superuser`; `--yes` is required to act.

# Semantic search (custom service)

## Problem it solves

paperless-ngx search is **keyword/full-text** over `title`, `content`, `tags`,
`correspondent`, `notes`. It matches tokens, with some stemming — no synonyms,
no acronyms, no meaning.

So a document containing `PERMANENT ACCOUNT NUMBER` does **not** match the query
`PAN card number` (the only shared token is "number").

The `semantic-search` service fixes that by embedding documents and queries into
vectors and matching by **cosine similarity**, which captures meaning and works
across languages.

## Design

A separate FastAPI service, so paperless-ngx stays untouched:

```
paperless-ngx API ──(poll /api/documents/)──> indexer
                                                │ embed title+content
                                                v
                                          pgvector (vectordb)
                                                ^
                        query ──embed──> /search ┘
```

Surfaced as a **companion page** at http://localhost:8090 — a small search UI
that links results back into paperless-ngx. There is no chat interface; this is
retrieval only.

## Files

All under `paperless/semantic-search/`:

| File | Responsibility |
|---|---|
| `app.py` | FastAPI app: `/`, `/health`, `/search`, `/reindex` |
| `indexer.py` | Polls paperless-ngx, chunks + embeds, writes to pgvector |
| `db.py` | Schema, upserts, cosine-similarity query |
| `embedders.py` | Provider abstraction (Gemini / OpenAI / Voyage) |
| `static/index.html` | The companion search page |
| `Dockerfile`, `requirements.txt` | Build |

Services `vectordb` and `semantic-search` are added to
`paperless/docker-compose.yml`; `vectordata` is a new named volume.

## Configuration

In `paperless/.env`:

| Variable | Default | Meaning |
|---|---|---|
| `EMBEDDING_PROVIDER` | `gemini` | `gemini` \| `openai` \| `voyage` |
| `EMBEDDING_MODEL` | `gemini-embedding-2` | Model id |
| `EMBEDDING_DIM` | `1536` | Vector dimension — **must match the model** |
| `EMBEDDING_API_KEY` | — | Key for the chosen provider (replaced per request by `keypool`) |
| `EMBEDDING_BASE_URL` | `http://keypool:8091` | Gemini API base URL — routes through the key pool. Set in compose. |
| `SEMANTIC_SEARCH_PORT` | `8090` | Host port |
| `SEMANTIC_INDEX_INTERVAL` | `300` | Seconds between index passes |
| `SEMANTIC_CHUNK_SIZE` | `1000` | Characters per chunk |
| `PAPERLESS_PUBLIC_URL` | `http://localhost:8000` | Used to build result links |
| `VECTORDB_POSTGRES_USER/PASSWORD/DB` | — | Internal Postgres credentials |
| `PGVECTOR_DSN` | (derived) | Set in compose from the above |

### Why dimension is 1536, not 3072

pgvector's HNSW index **rejects vectors above 2000 dimensions**:

```
psycopg2.errors.ProgramLimitExceeded:
column cannot have more than 2000 dimensions for hnsw index
```

Gemini Embedding 2 natively returns 3072 dims, but accepts
`output_dimensionality` to truncate (and re-normalize). We request **1536**,
which:

- fits comfortably under the HNSW cap,
- matches `text-embedding-3-small`, so switching to OpenAI needs no schema change.

Change `EMBEDDING_DIM` freely — `init_schema()` detects a dimension change and
rebuilds the `chunks` table automatically, then reindex.

## Schema

```sql
CREATE EXTENSION IF NOT EXISTS vector;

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

CREATE TABLE documents (
  paperless_doc_id integer PRIMARY KEY,
  title text,
  modified timestamptz,
  indexed_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pipeline_runs (
  job_id text PRIMARY KEY,          -- paperless-gpt run id ("{id}:title" for title rows)
  paperless_doc_id integer NOT NULL,
  status text,
  run_type text NOT NULL DEFAULT 'ocr',  -- 'ocr' | 'title'
  llm_model text,                   -- model that served the run (NULL for failures)
  api_key integer,                  -- 1-based gemini.api line that served it
  source_file text,                 -- original_file_name
  processed_file text,              -- archived_file_name
  ocr_started_at timestamptz,
  ocr_finished_at timestamptz,
  ocr_seconds double precision,
  title_finished_at timestamptz,
  title_seconds double precision,
  recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX pipeline_runs_doc_idx ON pipeline_runs (paperless_doc_id, ocr_finished_at DESC);
```

> `ocr_model` was the column's old name; `init_schema()` renames it to
> `llm_model` on an existing table, guarded on `information_schema.columns`
> because `RENAME COLUMN` has no `IF EXISTS` form. Existing rows keep their
> model; only the name changes.

`documents.modified` is the change-detection key — a document is re-embedded only
when its `modified` timestamp differs from what's stored.

> Implementation note: paperless-ngx returns `modified` as an offset ISO string
> (`...+05:30`) while psycopg2 returns an aware `datetime`. `db.normalize_modified()`
> folds both into one UTC form; without that the comparison never matches and
> every document is re-embedded on each poll (visible as `indexed=N` where N is
> the whole archive).

## Run history (`pipeline_runs`)

Each OCR run is recorded once, and the title phase is recorded as its own row
when the document reaches `ocr-title-done`. This exists because the run data is
otherwise split across three lossy sources: paperless-gpt knows the document but
only the *configured* model, keypool knows the real model but not the document,
and both keep it only in memory or logs.

- `job_id` is paperless-gpt's run UUID, so re-reading the same runs after a
  restart inserts nothing new. The insert is `ON CONFLICT DO UPDATE` that
  touches **only** the two file-name columns: the `llm_model` / `api_key`
  snapshot must not be overwritten by a later, staler value.
- **`llm_model` is a snapshot of keypool's `last_ocr`** (OCR rows) or
  `last_title` (title rows), taken when the run is first seen finished. keypool
  knows the model but not the document; paperless-gpt knows the document but
  only the *configured* model. It is only recorded for successful runs — a
  failed run may never have reached the model, so writing one would be a guess.
  This assumes the OCR worker is single-threaded (it is).
- **`api_key` is a 1-based index into `gemini.api`** — which project the run
  actually consumed, taken from the same keypool snapshot (`last_ocr_key` /
  `last_title_key`). `NULL` for failed runs. It exists so a quota problem can be
  traced to a project without correlating container logs.
- `title_seconds` uses the same approximation as the live averages
  (`document.modified − ocr_finished`), so history and averages cannot drift.
- **`run_type` distinguishes the runs.** A finished OCR run inserts one row with
  `run_type='ocr'`; when the document reaches `ocr-title-done` its title phase is
  inserted as a *separate* row with `run_type='title'`, keyed
  `job_id = "{ocr_job_id}:title"`. Existing rows predate the column and default
  to `'ocr'`. The history table shows a Type badge per row, and orders by
  `COALESCE(title_finished_at, ocr_finished_at)` so title rows are not buried
  below every OCR row.
- **Only the document's newest run carries the title.** Retries create several
  rows per document; crediting the title to all of them produced duplicates with
  inflated durations (doc 50 once showed 9 titled rows, up to 3253s).
- `source_file` / `processed_file` are paperless-ngx's `original_file_name`
  (`IMG20261118123819.jpg`) and the processed name with the API's date prefix
  stripped (`College marksheet - ....pdf`). They are **names, not absolute
  paths** — the API exposes no full path and the media roots differ per
  container. Unlike `ocr_model`, these *are* refreshed on conflict, because
  paperless-ngx renames the processed file when it applies the new title, after
  the row first exists.

> **`archived_file_name` is a display name, not the file on disk.** The
> serializer builds it via `get_public_filename()` → `str(document)`, and
> `Document.__str__` starts with `created.isoformat()`, so the API reports
> `2026-11-30 College marksheet - ....pdf` while the stored file is
> `College marksheet - ....pdf`. `pipeline.stored_filename()` strips that
> prefix. It also cannot recover the collision counter (`_01`) — the API exposes
> no `archive_filename`, so a duplicate reports the plain name.

**Known limitation:** history is written from `pipeline.status()`, which is
driven by the `/pipeline` page's 5-second refresh. History therefore accrues
while that page is open, which matches how ingestion is actually watched. There
is no background poller by design.

## Indexing

On startup, then every `SEMANTIC_INDEX_INTERVAL` seconds:

1. Page through `/api/documents/?fields=id,title,content,modified` (100/page).
2. Skip documents whose `modified` is unchanged.
3. Build `"{title}\n\n{content}"`, split into ~1000-char chunks with 10% overlap.
4. Embed chunks (Gemini: one `embedContent` call per chunk).
5. Replace the document's chunks; upsert into `documents`.
6. Drop any indexed document that no longer exists in paperless-ngx (deleted or
   trashed since the last pass).
7. Log `Indexed N document(s); M total in store`.

Full scan each cycle is fine at this scale. A `modified__gt` filter or webhooks
would be the optimization if the archive grows large.

**Eventual consistency:** OCR writes `content` *before* the next index pass, so a
freshly OCR'd document becomes searchable within one interval (≤5 min).

## API

| Endpoint | Description |
|---|---|
| `GET /` | Companion search page |
| `GET /search?q=...&limit=20` | Embed query → cosine search → best chunk per doc (filtered to what the user may read) |
| `GET /health` | `{status, at, indexed, documents, error}` — indexer state |
| `POST /reindex` | Run an index pass now |
| `POST /reindex?full=true` | Re-embed **everything** (use after changing model/dim) |
| `GET /pipeline` | Pipeline watcher page (live phases + recent runs) |
| `GET /pipeline/status` | Live phase/counts/averages + current OCR model (filtered) |
| `GET /pipeline/runs?limit=50` | Recorded run history, newest first (filtered) |

Search response shape:

```json
{
  "query": "PAN card number",
  "count": 1,
  "results": [
    { "id": 25, "title": "20260710_133347", "score": 0.712,
      "snippet": "स्थाई लैखा संख्या /PERMANENT ACCOUNT NUMBER AGNPK3036F ...",
      "url": "http://localhost:8000/documents/25/details" }
  ]
}
```

## Per-user document permissions

Semantic search embeds **every** document, so the vector store itself has no
notion of ownership. When `REQUIRE_SESSION_AUTH=true` (both the local and cloud
compose files enable it) the service therefore asks paperless-ngx which documents
the session may read and restricts the query to those ids:

1. The auth middleware validates the `sessionid` cookie via `/api/profile/` and
   stashes the cookie on `request.state.session_cookie`.
2. `fetch_allowed_doc_ids()` pages `/api/documents/?fields=id` **with that
   cookie**, so it receives exactly the ids the user is permitted to open
   (owner + guardian permissions + superuser bypass).
3. `db.search(..., allowed_docs=[...])` adds `AND paperless_doc_id = ANY(%s)`, so
   a document the user cannot open can never surface a snippet.
4. `/pipeline/status` and `/pipeline/runs` drop entries/runs for ids outside the
   set, so titles and filenames do not leak either.

Rules that must not be "simplified":

- **Fail closed.** Any error fetching the id list returns an empty set, never the
  whole archive. A search during a paperless outage returns no results.
- **Filtering is opt-in by auth state.** With `REQUIRE_SESSION_AUTH` off (tests
  and bare local runs) `allowed_doc_ids()` returns `None` and `db.search` runs
  unfiltered. The shipped compose files both turn auth on.
- The allowed set is cached for 60 s per cookie. That is safe because the vector
  store is already up to `SEMANTIC_INDEX_INTERVAL` (300 s) stale and only
  contains indexed ids.

## Switching embedding providers

No code changes. Edit `.env`, then:

```powershell
docker compose -f paperless/docker-compose.yml up -d --build semantic-search
docker compose -f paperless/docker-compose.yml exec -T semantic-search `
  python -c "import indexer; print(indexer.index_all(force=True))"
```

(`/reindex` over HTTP needs a superuser session; the exec form above bypasses
HTTP and is what the operational commands use.)

Example values:

| Provider | `EMBEDDING_MODEL` | `EMBEDDING_DIM` |
|---|---|---|
| Gemini (default) | `gemini-embedding-2` | `1536` (or up to 2000) |
| OpenAI | `text-embedding-3-small` | `1536` |
| Voyage (multilingual) | `voyage-multilingual-2` | `1024` |

Provider implementations live in `embedders.py`; add a class + a branch in
`make_embedder()` to support another vendor.

**Reindex is mandatory after switching** — vectors from different models are not
comparable.

## Operations

```powershell
# logs (indexer + requests)
docker compose -f paperless/docker-compose.yml logs -f semantic-search

# index status (HTTP needs the paperless session cookie; exec does not)
docker compose -f paperless/docker-compose.yml exec -T semantic-search `
  python -c "import indexer; print(indexer.status())"

# force a full rebuild
docker compose -f paperless/docker-compose.yml exec -T semantic-search `
  python -c "import indexer; print(indexer.index_all(force=True))"

# inspect the store
docker compose -f paperless/docker-compose.yml exec vectordb `
  psql -U semantic -d semantic -c "select count(*) from chunks;"
```

## Known limits

- **Quota:** embedding calls have their own Gemini quota, separate from
  generate-content (OCR). They rotate through the same key pool
  ([keypool.md](./keypool.md)) but on an independent counter, so an out-of-quota
  OCR key still serves embeddings. A fresh index of a large archive makes one
  call per chunk, so a big backfill is the heaviest consumer.
- **Auth:** both compose files set `REQUIRE_SESSION_AUTH=true`. Requests need
  paperless's `sessionid` cookie (same hostname), results are filtered to the
  caller's permitted documents, and `POST /reindex` additionally requires a
  superuser. `paperless-gpt` (8080) is bound to `127.0.0.1`; do not publish 8090
  to the internet without a reverse proxy.
- **Not merged into paperless-ngx search:** semantic results appear only on the
  companion page. Merging them into the paperless-ngx search box would require a
  reverse proxy layered over its search API.
- **Chunk-level dedup:** results are one row per document (best chunk wins), so a
  long document surfaces once, with the most relevant snippet.

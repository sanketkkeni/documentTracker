# Infrastructure Reference

## Compose project

- **Project name**: `paperless`
- **Local file**: `paperless/docker-compose.yml`
- **Cloud file**: `cloud/docker-compose.cloud.yml` (deployed as `/opt/paperless/docker-compose.yml`)
- **Services**: 7 — `broker`, `db`, `webserver`, `keypool`, `paperless-gpt`, `vectordb`, `semantic-search`

### Services and ports

| Service | Image | Local ports | Cloud ports | Persistent data |
|---|---|---|---|---|
| `webserver` | `ghcr.io/paperless-ngx/paperless-ngx` — local **3.1.3** / cloud **3.6.0** | `8000:8000` | `127.0.0.1:8000:8000` | `data`, `media` volumes; `./export`, `./consume`, `./scripts:ro`; cloud `media` volume; local `C:/paperless-ngx/processed` bind |
| `db` | `postgres:16` | internal | internal | `pgdata` volume |
| `broker` | `redis:7` | internal | internal | `redisdata` volume |
| `keypool` | built from `./keypool` (Python 3.12-slim) | internal `:8091` | internal `:8091` | `./gemini.api` + `./gemini-ocr-models.api` (ro) |
| `paperless-gpt` | `icereed/paperless-gpt` — **v0.31.0** | `127.0.0.1:8080:8080` | `127.0.0.1:8080:8080` | `./prompts`, `./config`, `./db` |
| `vectordb` | `pgvector/pgvector:pg16` | `127.0.0.1:15432:5432` | `127.0.0.1:5432:5432` | `vectordata` volume |
| `semantic-search` | built from `./semantic-search` (Python 3.12-slim) | `${SEMANTIC_SEARCH_PORT}:8090` (`0.0.0.0`) | `127.0.0.1:${SEMANTIC_SEARCH_PORT}:8090` | none (stateless) |

### Pinned image digests

| Image | Tag | Repo digest |
|---|---|---|
| paperless-ngx (local) | 3.1.3 | `sha256:aa810a36942c63d4ee70d00eda7236cd3d6acfb7eb3f7987fb568ed14df8817a` |
| paperless-ngx (cloud) | 3.6.0 | `sha256:1b19c2776eac9188d3ce2dde9795ef97260c190ba8ad5abf77a3f8a74e2125d0` |
| paperless-gpt | v0.31.0 | `sha256:d668941a829552cc0eddbc7c22506b3480dfbf61bd0d6eae881ad9fcfe2de70c` |
| postgres / redis / pgvector | 16 / 7 / pg16 | tag-pinned (official library images) |

> Never reintroduce `:latest`. Bump a pin by updating the digest **and** the version comment.

### Volumes

| Volume | Used by | Contents |
|---|---|---|
| `data` | `webserver` | paperless-ngx config/state, index cache |
| `media` | `webserver` | originals + archive PDFs + thumbnails |
| `pgdata` | `db` | paperless-ngx PostgreSQL |
| `redisdata` | `broker` | Redis queue |
| `vectordata` | `vectordb` | pgvector database (rebuildable) |

Use **named volumes** for all Postgres data — Windows bind mounts corrupt permissions on WSL2.

### Local host binds

```
C:/paperless-ngx/processed  →  /usr/src/paperless/media/documents/archive   (readable copy of archived PDFs)
paperless/consume/          →  /usr/src/paperless/consume                    (input watch folder)
paperless/export/           →  /usr/src/paperless/export
paperless/scripts/          →  /usr/src/paperless/scripts:ro                 (pre-consume hook)
paperless/scripts/sitecustomize.py → /custom/sitecustomize.py:ro             (PYTHONPATH=/custom)
paperless/scripts/orientation.py   → /custom/orientation.py:ro
paperless/prompts/, config/, db/ → paperless-gpt bind mounts
paperless/gemini.api, gemini-ocr-models.api → keypool /secrets/:ro
```

## Environment variables

Secrets come from `.env` (gitignored). Templates: `paperless/.env.example`, `cloud/.env.cloud.example`. Values are placeholders (`REPLACE_WITH_…`) — never real credentials.

### webserver (paperless-ngx)

| Variable | Value | Meaning |
|---|---|---|
| `PAPERLESS_DBPASS` | `${PAPERLESS_DBPASS}` | DB role password |
| `PAPERLESS_SECRET_KEY` | `${PAPERLESS_SECRET_KEY}` | Session/credential encryption |
| `PAPERLESS_OCR_MODE` | `off` | **Tesseract disabled** |
| `PAPERLESS_OCR_LANGUAGE` | `eng+hin+mar` | OCR languages |
| `PAPERLESS_FILENAME_FORMAT` | `{title}` | Re-applied on title change |
| `PAPERLESS_CONSUMER_POLLING` | `60` | Consume folder poll seconds |
| `PAPERLESS_PRE_CONSUME_SCRIPT` | `/usr/src/paperless/scripts/fix-orientation.py` | EXIF repair hook |
| `PAPERLESS_CONSUMER_DELETE_DUPLICATES` | `true` | Reject re-uploads instead of double-ingesting |
| `PAPERLESS_DEDUPE_IGNORE_TRASH` | `true` | Enables `sitecustomize.py` patch (trashed docs don't count) |
| `PAPERLESS_ADMIN_USER/PASSWORD/MAIL` | from `.env` | First-start admin only |
| `PYTHONPATH` | `/custom` | Loads `sitecustomize.py` |
| `PAPERLESS_URL`, `PAPERLESS_CSRF_TRUSTED_ORIGINS`, `PAPERLESS_ALLOWED_HOSTS` | cloud only | Public URL + internal hostnames (`webserver,localhost,127.0.0.1,${PAPERLESS_PUBLIC_HOST}`) |

### paperless-gpt

| Variable | Value | Meaning |
|---|---|---|
| `PAPERLESS_BASE_URL` | `http://webserver:8000` | Internal API |
| `PAPERLESS_API_TOKEN` | from `.env` | DRF token |
| `LLM_PROVIDER` / `LLM_MODEL` | `googleai` / `gemini-3.5-flash-lite` | Title/tag model (own quota bucket) |
| `GOOGLEAI_API_KEY` | from `.env` | Also serves as keypool shared token |
| `GOOGLE_GEMINI_BASE_URL` | `http://keypool:8091` | All generation calls go through keypool |
| `OCR_PROVIDER` / `VISION_LLM_PROVIDER` | `llm` / `googleai` | Vision OCR |
| `VISION_LLM_MODEL` | `gemini-3.8-flash` | Primary OCR model (keypool handles fallback) |
| `OCR_PROCESS_MODE` | `image` | Page-by-page JPEG rendering |
| `OCR_LIMIT_PAGES` | `0` | No cap |
| `LLM_LANGUAGE` | `English` | Title language |

### keypool

| Variable | Value | Meaning |
|---|---|---|
| `UPSTREAM_BASE` | `https://generativelanguage.googleapis.com` | Upstream API |
| `KEYS_FILE` | `/secrets/gemini.api` | Key list (one per line, mtime-reloaded) |
| `VISION_MODELS_FILE` | `/secrets/gemini-ocr-models.api` | OCR fallback chain |
| `UPSTREAM_TIMEOUT` | `900` | Per-request timeout (seconds) |
| `KEYPOOL_TOKEN` | `${KEYPOOL_TOKEN}` | Shared caller token; empty disables check |

### vectordb

| Variable | Value |
|---|---|
| `POSTGRES_USER` | `${VECTORDB_POSTGRES_USER}` |
| `POSTGRES_PASSWORD` | `${VECTORDB_POSTGRES_PASSWORD}` |
| `POSTGRES_DB` | `${VECTORDB_POSTGRES_DB}` |

### semantic-search

| Variable | Value | Meaning |
|---|---|---|
| `PAPERLESS_BASE_URL` | `http://webserver:8000` | API + auth validation |
| `PAPERLESS_API_TOKEN` | from `.env` | Indexer token |
| `PGVECTOR_DSN` | built from vector credentials | Postgres DSN |
| `EMBEDDING_PROVIDER` | `gemini` | `gemini` \| `openai` \| `voyage` |
| `EMBEDDING_MODEL` | `gemini-embedding-2` | Embedding model |
| `EMBEDDING_DIM` | `1536` | ≤ 2000 (HNSW limit) |
| `EMBEDDING_API_KEY` | from `.env` | Also keypool shared token |
| `EMBEDDING_BASE_URL` | `http://keypool:8091` | Gemini embeddings via keypool |
| `SEMANTIC_INDEX_INTERVAL` | `300` | Seconds between index passes |
| `SEMANTIC_CHUNK_SIZE` | `1000` | Chars per chunk (10% overlap) |
| `PAPERLESS_PUBLIC_URL` | `${PAPERLESS_PUBLIC_URL}` | Result link prefix |
| `PAPERLESS_GPT_BASE_URL` | `http://paperless-gpt:8080` | Pipeline run data |
| `KEYPOOL_BASE_URL` | `http://keypool:8091` | Pipeline page model info |
| `REQUIRE_SESSION_AUTH` | `true` | Session cookie gate + per-doc filtering |

## Oracle Cloud resources (`cloud/`)

| Resource | Value |
|---|---|
| Region | `us-chicago-1` (home region) |
| Compartment | `paperless` |
| VCN | `paperless-vcn` `10.0.0.0/16` |
| Subnet | `paperless-subnet` `10.0.1.0/24` |
| Internet gateway | `paperless-igw` |
| Security list | `paperless-sl` — ingress TCP 22 from `$SshSourceCidr`, TCP 80/443 from `0.0.0.0/0`; egress all |
| Instance | `paperless`, `VM.Standard.A1.Flex` (Always Free), Ubuntu 24.04 aarch64 |
| Boot volume | 50 GB |
| Public IP | recorded only in gitignored `cloud/resources.md` / `cloud/scripts/00-config.ps1` |
| DNS / TLS | DuckDNS (`kenidocs.duckdns.org`) + Caddy automatic Let's Encrypt |

**Always Free limits** the scripts enforce before creating: A1 ≤ 2 OCPU / 12 GB; block + boot storage ≤ 200 GB; 2 VCNs; 10 TB/month egress. See `docs/always-free.md` and `gotchas/cost.md`.

## Caddy (cloud)

`cloud/scripts/7-setup-https.sh` writes the complete `/etc/caddy/Caddyfile`:

```
$DOMAIN {
    encode zstd gzip
    redir /semantic /semantic/ 308
    handle_path /semantic/* {
        reverse_proxy 127.0.0.1:8090
    }
    reverse_proxy 127.0.0.1:8000
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "strict-origin-when-cross-origin"
        X-Frame-Options "SAMEORIGIN"
        -Server
    }
}
```

Both apps are served from the **same hostname**, which is why the paperless `sessionid` cookie works for `/semantic/`.

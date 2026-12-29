# Security Reference

## Authentication & authorization

### paperless-ngx

- Own login (session cookie `sessionid`) and DRF API token for service calls.
- Document visibility = owner + guardian permissions; **superusers see everything**.
- **Only documents are permissioned** — tags, correspondents, document types, and storage paths are global vocabulary.
- **Ownerless (`owner = NULL`) documents are visible to every user.** This is why deleting a user must reassign or purge their documents (`cloud/scripts/delete-user.py`); `owner` uses `SET_NULL`, not `CASCADE`.

### semantic-search

`REQUIRE_SESSION_AUTH=true` in **both** compose files. Every request passes through middleware that:

1. Extracts only the `sessionid` cookie value (`session_cookie()`), never forwarding other cookies.
2. Validates it by calling `GET {PAPERLESS_BASE_URL}/api/profile/` — paperless itself decides validity.
3. Stores the cookie header on `request.state.session_cookie`; rejects with a 401 login page otherwise.

**Per-document filtering (H2 fix):** handler-only auth is not document authorization. For every data request:

- `fetch_allowed_doc_ids(cookie)` pages `/api/documents/?fields=id&page_size=100` **as that user** — paperless applies ownership/guardian rules.
- `db.search(..., allowed_docs=[...])` adds `AND paperless_doc_id = ANY(%s)`.
- `/pipeline/status` and `/pipeline/runs` drop entries/documents outside the set and recount.
- **Fail closed**: any error fetching the id list returns an empty set; a search during a paperless outage returns no results.
- Allowed set cached 60 s per cookie (vector index is itself up to 300 s stale).
- `POST /reindex` additionally requires `profile["is_superuser"]` (403 otherwise).
- `/search` short-circuits to zero results (and skips the embedding call) when nothing is permitted.

When `REQUIRE_SESSION_AUTH` is off (tests / bare local runs), `allowed_doc_ids()` returns `None` and no filtering happens — the shipped compose files turn auth on.

### keypool

- `KEYPOOL_TOKEN` shared token: callers present it via the existing `x-goog-api-key` header or `?key=`; checked with `hmac.compare_digest`; mismatch → 401.
- Empty `KEYPOOL_TOKEN` disables the check (tests). Production compose sets it.
- `/health` is open (pipeline page reads it) and exposes only counts, bucket indexes, and model names — no key values.
- Container publishes **no host port**; reachable only on the compose network.

## Secrets management

| Secret | Stored in | Tracked? |
|---|---|---|
| `PAPERLESS_SECRET_KEY`, `PAPERLESS_DBPASS`, `VECTORDB_POSTGRES_PASSWORD`, `PAPERLESS_ADMIN_PASSWORD`, `PAPERLESS_API_TOKEN`, `KEYPOOL_TOKEN`, `GOOGLEAI_API_KEY`, `EMBEDDING_API_KEY` | `paperless/.env`, `cloud/.env.cloud` | No (gitignored); examples contain `REPLACE_WITH_…` only |
| Gemini API keys | `paperless/gemini.api` | No (gitignored; read-only bind into keypool) |
| OCI tenancy/config | `cloud/scripts/00-config.ps1` | No (gitignored); `00-config.example.ps1` uses placeholder tenancy OCID |
| OCI resources + public IP | `cloud/resources.md` | No (gitignored, generated) |
| OCI API key passphrase | `~/.oci/passphrase.dpapi` (DPAPI, ACL user-only) | Outside repo |
| OCI private key | `~/.oci/*.pem` | Outside repo (`.gitignore` also excludes `cloud/**/*.pem`, `*.key`) |

- `.gitignore` excludes runtime data (`media/`, `data/`, `db/`, `consume/*`, `export/*`), `.env` files, `gemini.api`, `*.log`, and `New folder/`.
- `.gitattributes` forces `*.sh` LF (bash on VM breaks on CRLF).
- `PAPERLESS_DBPASS` / `PAPERLESS_SECRET_KEY` are interpolated in compose — no literals in YAML.
- `PAPERLESS_ADMIN_*` only apply on first DB init; rotating DB password requires `ALTER ROLE` inside the running DB first, then recreate (see `gotchas/postgres.md`).

## Network exposure

| Surface | Local | Cloud |
|---|---|---|
| paperless-ngx `:8000` | `127.0.0.1` only — plain HTTP (localhost) | `127.0.0.1` only, behind Caddy HTTPS |
| semantic-search `:8090` | `127.0.0.1` only, session auth required | `127.0.0.1` only, behind Caddy `/semantic/*` |
| paperless-gpt `:8080` | `127.0.0.1` | `127.0.0.1` |
| vectordb | `127.0.0.1:15432` | `127.0.0.1:5432` |
| keypool | internal only | internal only |
| SSH 22 | n/a | security list restricts to `$SshSourceCidr` |
| 80/443 | n/a | public (ACME + HTTPS) |

- Caddy sets HSTS, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `X-Frame-Options: SAMEORIGIN`, removes `Server`.
- Both compose files bind every published service to `127.0.0.1`; local access is `http://localhost:8000` / `:8090` only (LAN devices cannot reach them). If LAN access is ever needed, put a TLS reverse proxy in front rather than re-exposing plain HTTP.

## Input handling

- **XSS**: both static pages escape every dynamic value (`esc()` for `& < > " '`). Result URLs are constructed server-side from an integer id, not user input.
- **SQL injection**: pgvector queries are parameterized; the only f-string in `db.search()` interpolates a fixed `WHERE` literal.
- **Command injection**: `orientation.py` uses `subprocess.run([...])` (no shell); path comes from `DOCUMENT_WORKING_PATH`.
- **SSRF**: `fetch_allowed_doc_ids` follows only paperless's own `next` pagination URLs; upstream base URLs are environment variables.
- **Path traversal**: no user-supplied filesystem paths are served; `FileResponse` targets fixed static files.
- **Dedupe patch**: never modifies the input file; hashes a temp copy for the repaired candidate.

## Container & supply chain

- Images pinned by **repo digest** (paperless-ngx local 3.1.3 / cloud 3.6.0, paperless-gpt v0.31.0); official `postgres:16`, `redis:7`, `pgvector/pgvector:pg16`.
- `paperless/scripts` mounted read-only; `sitecustomize.py` and `orientation.py` mounted individually.
- `paperless/semantic-search` and `keypool` Dockerfiles use `python:3.12-slim` + `uv sync --frozen --no-dev` (locked dependencies).
- `keypool` and `semantic-search` run as root in their containers (no `USER` directive) — internal-only, noted as low-risk hardening item.

## Known findings / hardening backlog

See `code-review.md` for the full review. Status summary:

| ID | Severity | Status |
|---|---|---|
| S-1 Real tenancy OCID in `00-config.example.ps1` | Medium | **Fixed** — placeholder |
| S-2 Local compose binds `0.0.0.0` | Low | **Fixed** — bound to `127.0.0.1` |
| S-3 `.bak` private-key copy on rotation failure | Low | Open |
| S-4 keypool `/health` unauthenticated | Info | Internal only |
| S-5 Dockerfiles run as root | Info | Internal only |
| S-6 No rate limiting on `/search` | Info | Behind session auth |
| O-1 `.gitattributes` for LF `.sh` | Medium | **Fixed** |
| O-2 `resources.md` UTF-8 BOM | Info | Open |
| O-3 `$VmPublicIp` informational | Info | Open |

## Key rotation

- `docs/oci-key-rotation.md` — passphrase rotation vs key-pair rotation, verification, rollback.
- `cloud/scripts/rotate-oci-key-passphrase.ps1` — re-encrypts PEM (PBES2/AES-256), verifies against OCI before replacing key, updates DPAPI store.
- Gemini keys: append to `paperless/gemini.api`; keypool re-reads on mtime change, no restart.

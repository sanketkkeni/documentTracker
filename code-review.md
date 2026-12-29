# Code Review — documentTracker

Date: 2026-11-30
Scope: all first-party code, config, and deployment scripts under `paperless/` and `cloud/`.

## Push-readiness verdict

- **No credentials staged.** No `AIza…`, `AQ.…`, `sk-…`, `ghp_…`, `github_pat_…`, private-key blocks, or real passwords anywhere in tracked files (verified by pattern scan + a known-secret grep). The only `SECRET_KEY`/`DBPASS`/`KEYPOOL_TOKEN`/`PASSWORD` lines are `REPLACE_WITH_…` placeholders in the `.env.example` files.
- **Secrets live only in gitignored files** — `paperless/.env`, `paperless/gemini.api`, `cloud/.env.cloud`, `cloud/scripts/00-config.ps1`, `cloud/resources.md` (all confirmed ignored and not staged).
- **One account identifier remains**: the real tenancy OCID in `cloud/scripts/00-config.example.ps1:10` (see S-1). All other OCIDs are fake test values or placeholders.
- Personal names, usernames (`skkeni04`/`kishor`), tenancy display name (`erenyeager_aot`), and public IPs have been scrubbed from tracked files.

---

## Security findings

### S-1 (Medium) — Real tenancy OCID committed in the example config
`cloud/scripts/00-config.example.ps1:10`
```powershell
$TenancyOcid = 'ocid1.tenancy.oc1..aaaa…<redacted>'
```
An OCID is an identifier, not a credential — but it is tied to the owner's OCI account and, in a public repo, confirms the account's existence and home region. It belongs in the gitignored `00-config.ps1`, not the committed example.
**Fix:** replace with `ocid1.tenancy.oc1..aaaaaaaareplaceme` (matching the placeholder style already used in `docs/oci-key-rotation.md`).
**Status: fixed.** `00-config.example.ps1:10` now carries `ocid1.tenancy.oc1..aaaaaaaareplaceme`; the real value remains only in the gitignored `00-config.ps1`.

### S-2 (Low) — Local compose publishes services on all interfaces
`paperless/docker-compose.yml`: `webserver` → `"8000:8000"`, `semantic-search` → `"${SEMANTIC_SEARCH_PORT}:8090"` (no `127.0.0.1` prefix).
The cloud compose correctly binds everything to `127.0.0.1`. Locally this exposes paperless-ngx (plain-HTTP login) and the search API to the LAN. `semantic-search` is protected by `REQUIRE_SESSION_AUTH=true`, but paperless-ngx itself is HTTP with no TLS.
**Fix (if LAN access is not the point):** bind both to `127.0.0.1`. If LAN access *is* intended (family use), document that and rely on the session-auth gate.
**Status: fixed.** `paperless/docker-compose.yml` now maps `127.0.0.1:8000:8000` and `127.0.0.1:${SEMANTIC_SEARCH_PORT}:8090`; LAN devices can no longer reach either. Access is via `http://localhost:8000` / `:8090`.

### S-3 (Low) — Passphrase rotation can leave a `.bak` copy of the private key
`cloud/scripts/rotate-oci-key-passphrase.ps1` does `Copy-Item $KeyPath "$KeyPath.bak"` then `Move-Item $tmpPem $KeyPath`, and `Remove-Item "$KeyPath.bak" -ErrorAction SilentlyContinue`. If the final removal fails (or is interrupted), a second copy of the API private key is left on disk, un-ACL-restricted.
**Fix:** wrap the backup in `try/finally` so `.bak` is removed on success *and* failure, and/or ACL-restrict the `.bak` to the current user like `oci-auth.ps1` does for the DPAPI blob.

### S-4 (Info) — `keypool` `/health` is unauthenticated and leaks internal state
`paperless/keypool/app.py` `health()` returns key count, per-bucket exhausted-key indexes, and the OCR/title model names — no token required. No key *values* are exposed, and the container publishes no port (internal only), so this is defense-in-depth territory.
**Note:** if keypool is ever given a published port, gate `/health` behind `token_ok` too.

### S-5 (Info) — Dockerfiles run as root
`paperless/keypool/Dockerfile` and `paperless/semantic-search/Dockerfile` have no `USER`, so uvicorn runs as root in the container. Internal-only today; low impact.

### S-6 (Info) — No rate limiting on `/search` / `/reindex`
`paperless/semantic-search/app.py` has no per-IP/per-session throttling. Both compose files set `REQUIRE_SESSION_AUTH=true`, so only authenticated paperless sessions can call them (and `/reindex` additionally requires a superuser). Only bare local runs with auth off are fully open.

---

## Other findings (robustness / maintainability)

### O-1 (Medium) — No `.gitattributes`; `core.autocrlf=true` can turn `.sh` files into CRLF
`git config core.autocrlf` is `true`, and `git add` already warns "LF will be replaced by CRLF" for the cloud shell scripts. The VM runs `5-install-docker.sh`, `6-deploy-stack.sh`, and `7-setup-https.sh` in bash, where CRLF breaks `set -euo pipefail` / shebangs. A fresh Windows checkout would corrupt them.
**Fix:** add a `.gitattributes`:
```
*.sh  text eol=lf
*.ps1 text eol=crlf
*.psm1 text eol=crlf
*.md  text eol=lf
```
**Status: fixed.** `.gitattributes` added with `*.sh text eol=lf` (plus CRLF for PowerShell files and LF for docs/py/yaml/json/html/tmpl).

### O-2 (Info) — `9-inventory.ps1` writes `resources.md` with a UTF-8 BOM
`cloud/scripts/9-inventory.ps1` uses `Set-Content -Encoding UTF8`, which prepends a BOM. Harmless for a markdown file, but inconsistent with the rest of the repo.

### O-3 (Info) — `$VmPublicIp` is informational only
`cloud/scripts/00-config.ps1` / `00-config.example.ps1` define `$VmPublicIp`, but no script reads it (it documents the deployed IP; `9-inventory.ps1` re-fetches it live). Fine as documentation — just don't expect it to drive anything.

---

## Verified clean (no finding)

- **XSS** — `static/index.html` and `static/pipeline.html` escape every dynamic value (`title`, `snippet`, `url`, `phase`, model, file names) through a shared `esc()`. Result URLs are built server-side from an integer id, not user input.
- **SQL injection** — `semantic-search/db.py` uses parameterized queries throughout; the only f-string in `search()` interpolates a fixed `WHERE` literal, never user data.
- **Command injection** — `scripts/orientation.py` shells out with `subprocess.run([...])` (list form, no shell) on a path from the `DOCUMENT_WORKING_PATH` env var.
- **SSRF** — `fetch_allowed_doc_ids` follows only paperless's own `next` pagination URLs; upstream base URLs come from env, not request input.
- **Authorization** — `allowed_doc_ids` fails closed (empty set on any error); `/search` short-circuits to zero results; `/pipeline/status` and `/pipeline/runs` drop out-of-scope docs; `/reindex` requires a superuser session.
- **keypool token** — `hmac.compare_digest`, 401 on mismatch, empty token disables (tests/dev).
- **Caddy headers** — HSTS, `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options: SAMEORIGIN`, `-Server`.
- **OCI hardening** — SSH ingress restricted to `$SshSourceCidr` (80/443 stay public); Always-Free cost guards on shape and block storage; DPAPI-encrypted passphrase ACL-restricted to the user.

---

## Secret scan (current index)

- API keys / private keys / tokens: **none**.
- Real passwords: **none** (placeholders only).
- Personal names, usernames, tenancy display name, public IPs: **none**.
- OCIDs: one real value (S-1); the rest are test fixtures (`ocid1.vcn..aaa`) or placeholders (`ocid1.tenancy.oc1..aaaaaaaa...`).

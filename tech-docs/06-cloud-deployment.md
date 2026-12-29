# Cloud Deployment (Oracle Cloud - PAYG on demand)

The `cloud/` directory deploys the same 7-service stack to an Oracle Cloud VM at `/opt/paperless`, fronted by Caddy with automatic HTTPS. It never modifies `paperless/docker-compose.yml` (local-only).

**Live URL**: https://kenidocs.duckdns.org

## Cloud vs local

| Aspect | Local (`paperless/`) | Cloud (`cloud/`) |
|---|---|---|
| paperless-ngx image | 3.1.3 (pinned digest) | 3.6.0 (pinned digest) |
| Published ports | `webserver` 8000, `semantic-search` 8090 on `0.0.0.0`; gpt/vectordb on `127.0.0.1` | **every** port bound `127.0.0.1`; Caddy is the only public entry |
| Public archive bind | `C:/paperless-ngx/processed` | none — archive lives in the `media` volume |
| Reverse proxy / TLS | none | Caddy :443 (Let's Encrypt), HSTS + security headers |
| `REQUIRE_SESSION_AUTH` | `true` | `true` |
| Compose file | `paperless/docker-compose.yml` | `cloud/docker-compose.cloud.yml` → `/opt/paperless/docker-compose.yml` |
| Env file | `paperless/.env` | `cloud/.env.cloud` → `/opt/paperless/.env` |

## OCI resources

| Resource | Name / value |
|---|---|
| Region | `us-chicago-1` (home region — Always Free requires it) |
| Compartment | `paperless` |
| VCN | `paperless-vcn` `10.0.0.0/16`, DNS label `paperlessvcn` |
| Subnet | `paperless-subnet` `10.0.1.0/24` (regional) |
| Internet gateway | `paperless-igw`, default route `0.0.0.0/0` → IGW |
| Security list | `paperless-sl`: TCP 22 from `$SshSourceCidr`; TCP 80/443 from `0.0.0.0/0`; egress all |
| Instance | `paperless` — PAYG `VM.Standard.E5.Flex` 1 OCPU / 6 GB (on demand, see below); config example: `VM.Standard.A1.Flex` 2 OCPU / 12 GB (parked) |
| Boot volume | 50 GB (Always Free block volume pool) |
| Reserved IP | `<vm-public-ip>` — survives stop/start (in `resources.md`) |
| DNS | DuckDNS `kenidocs.duckdns.org` → reserved public IP; Let's Encrypt via Caddy |
| Wake helper | OCI Function + API Gateway (`cloud/functions/wake-helper/`) — auto-start + loading page |

### Always Free cost guards (`OciCommon.psm1`)

- `Assert-AlwaysFreeShape` — throws above 2 OCPU / 12 GB (A1).
- `Assert-BlockVolumeBudget` — throws if existing + new storage > 200 GB (boot counts).
- `Test-AlwaysFreeShapeName` — only `VM.Standard.A1.Flex` and `VM.Standard.E2.1.Micro` are free; any other shape requires `-AllowPaidShape` on `2-create-instance.ps1`.

Limits reference: `docs/always-free.md`. Gotchas: `gotchas/cost.md`. Ongoing costs: `docs/costs.md`.

## Sleep & wake (cost saving)

The archive runs **on demand** on PAYG (`VM.Standard.E5.Flex`, 1 OCPU / 6 GB) at
a measured **$0.042 per running hour**.

- **Sleep:** `wake-idle-stop.py` on the VM (systemd timer `wake-idle-stop.timer`,
  every minute, installed by `install-idle-stop.sh`) watches Caddy's access log;
  after **300 s** without an HTTP request (and uptime > 420 s) it calls the OCI
  API `instance_action STOP` using the instance principal (dynamic group
  `paperless-vm-selfstop`). An OS `shutdown` does not stop billing.
- **Wake:** the wake URL (API Gateway -> OCI Function `wake-helper`, resource
  principal) checks the instance state. RUNNING + site answering -> 302 to the
  site; STOPPED -> starts the instance and returns an auto-refreshing loading
  page until Paperless responds, then 302. Every request (`GET /`, `?manage=1`,
  `?action=start|stop`) requires the shared `WAKE_TOKEN` (`?token=...`); unset
  `WAKE_TOKEN` fails closed (`403`), so an unknown visitor cannot wake, stop or
  manage the instance. The family bookmark is the wake URL + `?token=...`. The
  wake URL and token live in the gitignored `scripts/00-config.ps1`.
- **Reserved IP** keeps DuckDNS constant across stop/start.
- Details and measured costs: `docs/costs.md`.

## Login lockout

`cloud/lockout/` is a custom Django app mounted at `/custom/lockout` and enabled
with `PAPERLESS_APPS=lockout`. It hooks Django's `user_login_failed` signal and
after **5 failures** for an existing user (web login and `/api/token/`) sets
`is_active = False` — a permanent lock until an admin reactivates the account
(`manage.py unlock_user <username>` or Django admin: `/admin/` -> Users list
`/admin/auth/user/` -> tick Active; `/admin/users/` is a 404). A
successful login clears the failure counter. The login page tells a locked user
*"This account is locked after too many failed login attempts. Ask an
administrator to unlock it."* See `cloud/lockout/README.md`.

## Scripts (`cloud/scripts/`)

| Script | Purpose |
|---|---|
| `00-config.example.ps1` | Template for `00-config.ps1` (gitignored — real OCIDs/names). Copy and fill. Placeholder tenancy OCID in git |
| `oci-auth.ps1` | DPAPI-encrypted passphrase store (`Set/Get/Initialize/Remove-OciPassphrase`), `Invoke-Oci` wrapper |
| `OciCommon.psm1` | Pure helpers + cost guards, unit-tested with Pester |
| `1-create-network.ps1` | Compartment, VCN, IGW, route rule, security list, subnet. Idempotent; reconciles SSH source CIDR in place |
| `2-create-instance.ps1` | Launches the VM with retry/AD rotation on capacity; idempotent by name; cost guards first |
| `5-install-docker.sh` | Installs Docker Engine + compose plugin on Ubuntu (idempotent) |
| `6-deploy-stack.sh core\|full` | Brings up the compose stack on the VM; validates compose; refuses `REPLACE_WITH` placeholders |
| `7-setup-https.sh <domain>` | Installs Caddy, verifies DNS, writes **complete** Caddyfile (including `/semantic`), reloads |
| `9-inventory.ps1` | Read-only; regenerates `cloud/resources.md` (OCIDs + public IP) |
| `9-teardown.ps1` | Deletes resources in dependency order; prompts unless `-Force`; `-KeepCompartment` |
| `rotate-oci-key-passphrase.ps1` | Re-encrypts the API private key with a new passphrase, verifies against OCI before replacing |
| `setup-workflow.py` | Creates tags + native *Auto OCR + Title* workflow on the VM |
| `delete-user.py` | Reassign or purge a user's documents before deleting the account |
| `wake-idle-stop.py` | Stops the instance after 300 s without web traffic (systemd timer on VM) |
| `install-idle-stop.sh` | Installs the idle-stop service + timer on the VM |
| `instance-on.ps1` / `instance-off.ps1` | Start / stop the instance from the PC and wait for the site |
| `instance-status.ps1` | Read-only: lifecycle state + site HTTP status (`-Watch` to poll every few seconds) |
| `poll-a1-capacity.ps1` | Tries an Always Free `VM.Standard.A1.Flex` launch in every AD of `us-chicago-1` (home region only); idempotent; run via Prefect or Task Scheduler |
| `register-a1-poller.ps1` | Windows Task Scheduler wrapper for the poller (alternative to the Prefect deployment) |
| `tests/` | Pester tests for `OciCommon.psm1` (53 tests) |

**Script rules**: idempotent (get-or-create by display name); ASCII-only `.ps1`; LF `.sh` (enforced by `.gitattributes`); use `Invoke-Oci` (separates stderr, exit-code based).

## Network security

- **SSH (22)** restricted to `$SshSourceCidr` (set it to your admin IP `/32`; default example is `0.0.0.0/0`). Re-run `1-create-network.ps1` after your IP changes — it rewrites the existing port-22 rule rather than appending a duplicate (handles both kebab-case and camelCase OCI JSON).
- **80/443** stay public (ACME challenge + HTTPS).
- The Ubuntu image's own `iptables` INPUT chain only accepts 22 by default — Caddy/ACME needs it opened (documented in `gotchas/oci-networking.md`).
- All compose ports bound to `127.0.0.1`: only Caddy is public.

## Caddy / HTTPS

`7-setup-https.sh` writes the whole `/etc/caddy/Caddyfile` every run (re-running does not drop `/semantic`):

- `redir /semantic /semantic/ 308`
- `handle_path /semantic/*` → `reverse_proxy 127.0.0.1:8090`
- default → `reverse_proxy 127.0.0.1:8000`
- headers: HSTS (`max-age=31536000; includeSubDomains`), `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `X-Frame-Options: SAMEORIGIN`, `-Server`
- checks that the domain resolves to the host's public IP before issuing a cert; wait-loop for HTTPS response; prints certificate subject/issuer.

Serving both apps on the same hostname is what lets the browser send paperless's `sessionid` cookie to `/semantic/*` (single sign-on).

## Deploy procedure

Two phases because the paperless API token cannot exist until paperless-ngx has run once.

1. **Prepare locally** — copy `cloud/.env.cloud.example` → `cloud/.env.cloud`, fill in secrets (`PAPERLESS_SECRET_KEY`, DB/vector passwords, admin, `KEYPOOL_TOKEN` + `GOOGLEAI_API_KEY` + `EMBEDDING_API_KEY` all equal). Set `PAPERLESS_PUBLIC_URL`/`PAPERLESS_PUBLIC_HOST` once DNS points to the VM.
2. **Provision** — copy `cloud/scripts/00-config.example.ps1` → `00-config.ps1` (real tenancy OCID, `$SshSourceCidr`), then:
   ```powershell
   cd cloud\scripts
   . .\oci-auth.ps1; Initialize-OciAuth
   .\1-create-network.ps1
   .\2-create-instance.ps1
   .\9-inventory.ps1
   ```
3. **Copy files to VM** — `paperless/` directory contents + `cloud/docker-compose.cloud.yml` as `/opt/paperless/docker-compose.yml`, the deploy scripts (`5-install-docker.sh`, `6-deploy-stack.sh`, `7-setup-https.sh`, `setup-workflow.py`, `delete-user.py`), `.env.cloud` as `/opt/paperless/.env`, `gemini.api`, `gemini-ocr-models.api`.
4. **Install Docker** — `bash 5-install-docker.sh` on the VM (or via `ssh ... 'bash -s' < 5-install-docker.sh`).
5. **Phase 1: core** — `bash 6-deploy-stack.sh core` (db, broker, webserver).
6. **Create API token** — `docker compose exec webserver python manage.py drf_create_token admin`; paste into `.env` as `PAPERLESS_API_TOKEN`.
7. **Phase 2: full** — `bash 6-deploy-stack.sh full` (builds keypool + semantic-search, starts everything).
8. **Workflow** — run `python setup-workflow.py` (creates tags + native *Auto OCR + Title*).
9. **HTTPS** — `bash 7-setup-https.sh kenidocs.duckdns.org`.
10. **Recreate after env edits** — `docker compose up -d --force-recreate <service>` (a plain `restart` does not re-read `.env`). `gemini.api` is the exception (mtime-reloaded).

> **The VM's `/opt/paperless/docker-compose.yml` is a copy** — editing `cloud/docker-compose.cloud.yml` in the repo does nothing until you copy it up and recreate affected services. Diff before replacing (gotcha: `gotchas/cloud-stack.md`).

## Operations

| Task | Command (on VM in `/opt/paperless`) |
|---|---|
| Status | `docker compose ps` |
| Logs | `docker compose logs -f <service>` |
| Reindex (inside container) | `docker compose exec -T semantic-search python -c "import indexer; print(indexer.index_all())"` |
| Recreate after `.env` edit | `docker compose up -d --force-recreate <service>` |
| Check live model | `curl -s http://127.0.0.1:8091/health` |
| Check HTTPS headers | `curl -sI https://kenidocs.duckdns.org` |
| Instance / site status | `scripts/instance-status.ps1` (OCI lifecycle state + site HTTP; `-Watch` to poll) — or `curl -s -o /dev/null -w '%{http_code}' https://kenidocs.duckdns.org/accounts/login/` (200 up, 502 booting, 000 stopped); wake URL: 302 = running/ready, 200 = loading/Start page (opening it starts a stopped VM - not passive) |
| Start / stop instance | `scripts/instance-on.ps1` / `scripts/instance-off.ps1`, or the wake URL (`functions/wake-helper/`) |
| Migrate archive | `document_exporter` on source → `document_importer` on target; then re-assign owners and rebuild paperless index (see `gotchas/cloud-stack.md`) |
| Delete a user | `docker compose exec -T webserver python /usr/src/paperless/scripts/delete-user.py --username <u> [--reassign-to <t> \| --purge] --yes` |

## Key management

- **OCI admin API key**: `~/.oci/config` + DPAPI-encrypted passphrase (`oci-auth.ps1`). Stored only on the Windows workstation, not on the VM.
- **Passphrase rotation** vs **API key rotation**: full procedure in `docs/oci-key-rotation.md`. Passphrase rotation re-encrypts the PEM and verifies against live OCI before replacing; key-pair rotation adds a new key, verifies, then deletes the old (OCI allows 3 keys/user).
- **Gemini keys**: `paperless/gemini.api` (one per line, read-only bind; re-read on mtime change). Never committed.
- **`.env` values**: require container **recreation**, not restart.

## Teardown

```powershell
cd cloud\scripts
. .\oci-auth.ps1; Initialize-OciAuth
.\9-teardown.ps1          # prompts for compartment name
.\9-teardown.ps1 -Force   # skip prompt
```

Deletes instances (boot volumes with them), block volumes, subnet, security list, IGW, VCN, then compartment (retries briefly while resources disappear). `-KeepCompartment` keeps the compartment.

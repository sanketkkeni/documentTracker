# Cloud deployment (`cloud/`)

The OCI side of this project. The local Windows stack lives in `paperless/` and is
never modified for cloud work.

## Current state

| | |
|---|---|
| Tenancy | `<your-tenancy>` |
| Home region | `us-chicago-1` (ORD) |
| Compartment | `paperless` |
| Network | `paperless-vcn` 10.0.0.0/16, subnet 10.0.1.0/24 |
| Ingress | TCP 22, 80, 443 from 0.0.0.0/0 |
| Instance | `paperless`, `VM.Standard.E5.Flex` 1 OCPU / 6 GB |
| Public IP | <vm-public-ip> — in `resources.md` (gitignored) and `scripts/00-config.ps1` |
| Boot volume | 50 GB (archive lives here — see TBD below) |
| Stack | 7 containers up, deployed to `/opt/paperless` (compose file `docker-compose.yml` there) |
| Public URL | **https://kenidocs.duckdns.org** (Caddy + Let's Encrypt, auto-renew) |
| Sleep / wake | Idle auto-stop after 5 min (7 min grace) via `wake-idle-stop.timer`; wake URL (OCI Function + API Gateway, `functions/wake-helper/`) starts on visit |
| Cost guard | PAYG; measured $0.042/hr while running; OCI Budget `Budget` $5/month, alert at 50% (email only) - see [../docs/costs.md](../docs/costs.md) |
| Workflow | *Auto OCR + Title* (Document Added → tag `ocr-title`); created by `scripts/setup-workflow.py` |
| Semantic search | **https://kenidocs.duckdns.org/semantic/** — same login as Paperless |

`resources.md` (gitignored) holds the exact OCIDs and the VM's public IP;
regenerate it with `scripts/9-inventory.ps1`.

## Quick status check

```powershell
# 1. Authoritative lifecycle state + site HTTP status (read-only, needs OCI auth)
cd cloud\scripts
.\instance-status.ps1                              # one shot
.\instance-status.ps1 -Watch -IntervalSeconds 5    # poll every 5 s

# 2. Fastest - HTTP probe, no OCI auth needed
curl.exe -s -o NUL -w "%{http_code}" --max-time 5 https://kenidocs.duckdns.org/accounts/login/
#   200 = VM running + paperless ready | 502 = VM up, stack still booting | 000/timeout = stopped

# 3. Wake URL (the gateway hostname is in the gitignored 00-config.ps1)
curl.exe -s -o NUL -w "%{http_code} %{redirect_url}" https://<gateway>/wake/
#   302 -> https://kenidocs.duckdns.org/ (running + ready) | 200 = loading/Start page (stopped or booting)
#   NOTE: NOT passive - if the VM is stopped, opening the wake URL starts it.
```

`instance-status.ps1` never starts or stops anything; it only reads the OCI
lifecycle state and does an HTTP GET. Use `instance-on.ps1` / `instance-off.ps1`
or the wake URL to change state.

## Deploy procedure

Two phases, because the DRF API token cannot exist until paperless-ngx has run once.

```powershell
# 1. upload sources, compose file and .env
tar -czf deploy.tar.gz --exclude=.venv --exclude=__pycache__ --exclude=tests `
  -C paperless keypool semantic-search prompts config scripts gemini-ocr-models.api
scp -i $key deploy.tar.gz docker-compose.cloud.yml .env.cloud gemini.api ubuntu@<ip>:~/deploy/
# 2. lay out /opt/paperless, then:
ssh -i $key ubuntu@<ip> 'cd /opt/paperless && bash 6-deploy-stack.sh core'
# 3. create the token, put it in /opt/paperless/.env, then:
ssh -i $key ubuntu@<ip> 'cd /opt/paperless && bash 6-deploy-stack.sh full'
```

Nothing is published on `0.0.0.0`: every port is bound to `127.0.0.1`, reachable
over an SSH tunnel until Caddy is added.

### After every fresh deploy, fix these (they do not survive a Windows tar)

```bash
sudo chown -R ubuntu:ubuntu /opt/paperless/{consume,export,db}
sudo chown -R 0:0 /opt/paperless/db && sudo chmod -R 777 /opt/paperless/db
chmod +x /opt/paperless/scripts/fix-orientation.py /opt/paperless/scripts/orientation.py
```

Then recreate the workflow and restart the webserver:

```bash
python3 scripts/setup-workflow.py
docker compose restart webserver
```

See `gotchas/cloud-stack.md` for why each one is needed.

```powershell
# <vm-public-ip> is in cloud/resources.md (gitignored) or $VmPublicIp in scripts/00-config.ps1
ssh -i $HOME\.ssh\oci_paperless -L 8000:127.0.0.1:8000 ubuntu@<vm-public-ip>
# then browse http://localhost:8000
```

## Cost status (Pay-As-You-Go, on demand)

The tenancy was upgraded to **Pay-As-You-Go** on 2026-12-28 and the archive runs
**on demand** on `VM.Standard.E5.Flex` (1 OCPU / 6 GB). It stops itself after 5
minutes without web traffic and is woken by the serverless wake helper.

- Measured rate: **$0.042 per running hour** ($1.01/day at 24/7).
- Typical usage (2-3 sessions a month, ~10 min each): **~$0.02-0.03/month**.
- Always Free at this scale: 50 GB boot volume (200 GB pool), reserved public IP
  while attached, Functions/API Gateway at our volume.
- Budget guard: OCI Budget `Budget`, $5/month, alert at 50% ($2.50), evaluated
  daily (email only - no hard stop).
- Full numbers and how to check: [../docs/costs.md](../docs/costs.md).
- Only `VM.Standard.A1.Flex` and `VM.Standard.E2.1.Micro` are Always Free;
  `2-create-instance.ps1` refuses a paid shape unless `-AllowPaidShape` is passed.

Always Free limits (what the final free deployment must stay within):
[../docs/always-free.md](../docs/always-free.md).

## Login lockout

`lockout/` is a tiny Django app mounted into the webserver (`/custom/lockout`,
enabled with `PAPERLESS_APPS=lockout` in the cloud `.env`). After **5 failed
login attempts** for an existing user (web login and `/api/token/`), it sets
`is_active = False` - a permanent lock until an admin reactivates the account.
A successful login clears the counter; unknown usernames are not locked
(allauth's built-in temporary 5-failure limit still applies).

```bash
# on the VM, from /opt/paperless
docker compose exec -T webserver python manage.py unlock_user <username>
docker compose exec -T webserver python manage.py locked_users
```

Or Django admin: log in as a superuser, open
`https://kenidocs.duckdns.org/admin/` (with trailing slash), Users list
`/admin/auth/user/` (note: `/admin/users/` is a 404), open the user and tick
*Active*. Details: `lockout/README.md`.

## Two-way sync with local

The local and cloud instances are kept in sync by `paperless/sync/` (documents
matched by checksum, shared labels, owners by username - auto-created inactive
when missing -, opt-in delete propagation, no re-OCR). The cloud instance is the
golden source for settings and was used to seed local via
`document_exporter`/`document_importer`. See
[../paperless/sync/README.md](../paperless/sync/README.md).

## Scripts

Run from `cloud/scripts`. Each is idempotent; re-running is a no-op.

| Script | Runs on | Purpose |
|---|---|---|
| `00-config.example.ps1` | - | Template; copy to `00-config.ps1` (gitignored) |
| `oci-auth.ps1` | Windows | DPAPI passphrase store + `Invoke-Oci` |
| `OciCommon.psm1` | - | Pure helpers and cost guards (unit-tested) |
| `1-create-network.ps1` | Windows | Compartment, VCN, gateway, route, security list, subnet |
| `2-create-instance.ps1` | Windows | Launch the VM (refuses paid shapes without `-AllowPaidShape`) |
| `5-install-docker.sh` | VM | Docker Engine + compose plugin |
| `wake-idle-stop.py` | VM | Stop the instance after 5 min without web traffic (instance principal) |
| `install-idle-stop.sh` | VM | Install the idle-stop systemd timer (rebuilds venv, verifies oci import) |
| `instance-on.ps1` | Windows | Start the instance and wait for RUNNING + site 200 |
| `instance-off.ps1` | Windows | Stop the instance |
| `instance-status.ps1` | Windows | Read-only: lifecycle state + site HTTP status (`-Watch` to poll) |
| `poll-a1-capacity.ps1` | Windows | Parked: tries an Always Free A1 launch in every AD (no longer run) |
| `register-a1-poller.ps1` | Windows | Parked: Task Scheduler wrapper for the A1 poller |
| `9-inventory.ps1` | Windows | Regenerate `resources.md` |
| `9-teardown.ps1` | Windows | Delete everything, in dependency order |
| `rotate-oci-key-passphrase.ps1` | Windows | Re-encrypt the API key |
| `tests/run-tests.ps1` | Windows | Pester unit tests (no OCI calls) |

The wake helper (OCI Function + API Gateway) lives in `functions/wake-helper/` -
see its `README.md`. The idle-stop units are installed on the VM from
`install-idle-stop.sh`. Every wake request (including the bare auto-wake visit)
requires the shared `WAKE_TOKEN` (`?token=...`) and fails closed when it is
unset; the family bookmark therefore includes `?token=<WAKE_TOKEN>`.

Before committing script changes:

```powershell
cd cloud\scripts\tests; .\run-tests.ps1
```

## SSH is restricted to your admin IP

`00-config.ps1` holds `$SshSourceCidr` (currently `<your-ip>/32`), used for port 22
only — 80/443 stay open. `1-create-network.ps1` reconciles an existing security
list in place.

Home/carrier IPs change. If SSH times out, get the new IP with
`(Invoke-WebRequest -UseBasicParsing https://api.ipify.org).Content`, set
`$SshSourceCidr = '<ip>/32'`, and re-run `1-create-network.ps1`. The OCI Console
is the fallback if you are locked out.

## TBD / future work

Parked deliberately; not needed to prove the stack works.

- [ ] **Separate data block volume.** The archive currently lives on the 50 GB
      boot volume (~40 GB usable). If documents outgrow it, attach a dedicated
      volume instead of resizing: `scripts/3-create-volume.ps1` (not written yet)
      → format → mount → `/etc/fstab` by UUID → point `PAPERLESS_MEDIA_ROOT` at
      it. Cost: ~$2.5/month per 100 GB. Block storage counts against the 200 GB
      Always Free pool only for A1/always-free resources — a paid instance bills
      for it.
- [ ] **Migrate to always-free A1.** A1 capacity in `us-chicago-1` is scarce;
      14+ attempts across 3 ADs failed. Once a slot appears, relaunch on
      `VM.Standard.A1.Flex` (2 OCPU / 12 GB), restore from `document_exporter`,
      then tear this instance down.
- [x] **On-demand PAYG + wake helper.** A1 polling stopped (capacity never
      opened; only A1.Flex is Always Free in `us-chicago-1` - `E2.1.Micro` is
      not offered). Tenancy upgraded to PAYG 2026-12-28; the E5 instance sleeps
      after 5 min idle (`wake-idle-stop.timer`) and wakes on visit via the
      serverless OCI Function in `functions/wake-helper/` (auto-starts, loading
      page until Paperless answers, then 302). See
      `todo/on-demand-paid-fallback.md` and `../docs/costs.md`.
- [x] **HTTPS + Android.** DuckDNS (`kenidocs.duckdns.org`) + Caddy on 80/443,
      auto-renewing Let's Encrypt cert. Guest `iptables` must allow 80/443 — see
      `gotchas/oci-networking.md`.
- [x] **Auto OCR + Title workflow.** Recreated via `scripts/setup-workflow.py`
      (tags `ocr-title` / `ocr-title-done`, trigger Document Added).
      **Requires `docker compose restart webserver` after creation.**
- [x] **End-to-end proof.** Two test images: OCR + English translation, title
      `PAN card - Test Person` / `Birth certificate - Test Person`, renamed to
      `YYYY-MM-DD <title>.pdf`, semantic search returns them in the right order.
- [ ] **Paperless Mobile setup.** Point the app at `https://kenidocs.duckdns.org`.
- [ ] **Batch-completion notifications.** Design in
      [../plan/notifications.md](../plan/notifications.md).

## Migrating from the local instance

Done once, from `paperless/` on the PC to this VM. All 28 documents moved with
titles, tags, OCR text and archive PDFs intact.

1. **Empty the local trash** (`hard_delete`, not `delete`) — the exporter includes
   trashed docs and aborts on a missing archive file, producing no manifest.
2. **Export locally:**
   `docker compose -f paperless/docker-compose.yml exec webserver document_exporter /usr/src/paperless/export -f --no-thumbnail`
3. **Clear the target:** delete documents, **workflows and tags** (tag name/owner
   uniqueness collides otherwise).
4. **Transfer** the export into `/opt/paperless/export` (chown it to `ubuntu` first).
5. **Import:** `docker compose exec -T webserver document_importer /usr/src/paperless/export --no-progress-bar`
   — use `exec`, not `run`.
6. **Assign owner:** `Document.objects.all().update(owner=<user>)`.
7. **Grant group permissions** — the import recreates groups by name with **no**
   permissions, so members get 403 everywhere. Exclude `view_global_statistics`
   so regular users see their own permitted-document total, not the whole archive:
   ```python
   from django.contrib.auth.models import Group, Permission
   Group.objects.get(name='all access').permissions.set(
       Permission.objects.exclude(
           content_type__app_label='paperless',
           codename='view_global_statistics',
       )
   )
   ```
8. **Recreate the workflow** (`python3 scripts/setup-workflow.py`) and restart the
   webserver so its cache reloads.
9. **Reindex:**
   `docker compose exec -T semantic-search python -c "import indexer; print(indexer.index_all())"`
   — HTTP `POST /reindex` needs a superuser session, so use the exec form.
10. **Regenerate thumbnails** (the export used `--no-thumbnail`):
    `docker compose exec -T webserver document_thumbnails --no-progress-bar`
11. **Rebuild paperless's own search index** — it caches visibility, so it must run
    *after* owners are assigned or a regular user's search returns nothing:
    `docker compose exec -T webserver document_index reindex --recreate --no-progress-bar`

> The import **replaces** existing user accounts, keyed by primary key. A cloud
> user created as `admin` became the imported local account, with the local password.

Full failure modes in `gotchas/cloud-stack.md` → "Migrating an archive".

## Semantic search UI

Published at **https://kenidocs.duckdns.org/semantic/** (and
`/semantic/pipeline` for the OCR watcher).

It is served on the **same hostname** as paperless-ngx, behind a Caddy
`handle_path /semantic/*` route. That is deliberate: the browser sends paperless's
`sessionid` cookie with the request, and the service validates it against
`GET /api/profile/` before serving anything.

Consequences:

- **No second login.** Sign in to Paperless once, then open `/semantic/`.
- Signed out → a "Sign in required" page with a link to `/accounts/login/`.
- The service is still bound to `127.0.0.1`; Caddy is the only public entry.
- Env: `REQUIRE_SESSION_AUTH=true` (cloud compose only; local dev stays open).

The static pages use **relative** URLs (`fetch('search?q=')`, `href="pipeline"`)
so they work both at `/` and under the prefix. Do not change them back to
absolute `/search` — that breaks the prefixed deployment.

## Deleting a user

Deleting a user in the paperless UI is **not** a cleanup: their documents survive
with `owner = NULL`, and ownerless documents are visible to *every* user. Use
`scripts/delete-user.py` instead, which makes the outcome explicit.

```bash
# 1. upload once
scp -i $key cloud/scripts/delete-user.py ubuntu@<ip>:/opt/paperless/scripts/

# 2. inspect — changes nothing
docker compose exec -T webserver python /usr/src/paperless/scripts/delete-user.py --username member

# 3. hand everything to another user, then delete the account
docker compose exec -T webserver python /usr/src/paperless/scripts/delete-user.py \
    --username member --reassign-to admin --yes

# 4. or delete the account AND its documents/files permanently
docker compose exec -T webserver python /usr/src/paperless/scripts/delete-user.py \
    --username member --purge --yes
```

Notes:

- `--reassign-to` keeps documents and files, moving ownership of documents and
  labels (tags, correspondents, document types, storage paths).
- `--purge` calls `hard_delete()`, so rows **and** stored files go — that is what
  actually frees disk. It also deletes the user's **notes, share links and share
  bundles**, which would otherwise survive the account.
- Labels owned by the user are **released** (`owner = NULL`) by default, because
  other users' documents may reference them. Add `--delete-labels` to remove them.
- A superuser requires `--allow-superuser` in addition to `--yes`.
- After a purge, refresh both indexes so deleted documents disappear from search:
  `docker compose exec -T semantic-search python -c "import indexer; print(indexer.index_all())"`
  and `docker compose exec -T webserver document_index reindex --recreate --no-progress-bar`.

## Teardown

```powershell
cd cloud\scripts
. .\oci-auth.ps1; Initialize-OciAuth
.\9-teardown.ps1 -Force
```

Deletes instances, volumes, subnet, security list, gateway, VCN and the
compartment. Billing stops as soon as the instance is gone.

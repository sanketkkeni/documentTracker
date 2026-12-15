# Oracle Cloud Free Tier — full-stack deployment plan

This is the plan for moving the whole document pipeline to Oracle Cloud. Nothing
here is implemented yet — it documents *how* we'll do it and *where* every file
will live.

## The goal

Run the entire stack in the cloud:

```
consume → paperless-ngx → paperless-gpt (Gemini OCR + title) → keypool → vector search
```

so it's reachable from an Android phone/tablet over the internet, with per-user
login. The local PC drops back to being a scanner/upload point.

## CLI vs Terraform — decided: OCI CLI, packaged as numbered idempotent scripts

You asked whether resources can be created with the OCI CLI (like AWS CLI) or
Terraform. We're going with the **OCI CLI**, but not as ad-hoc commands — as
**numbered, idempotent scripts** (`1-…`, `2-…`, …) that can be re-run safely
any number of times.

**Why scripts over Terraform:** no extra tool to install and learn, no separate
state file, and the "out of host capacity" retry is just a loop in a script. The
cost is that idempotency must be written by hand, so every script uses the same
*get-or-create* pattern (list → skip if it exists → create only when missing).

**Language split:** scripts `1`–`4` run **on your Windows machine** (where the
OCI CLI is installed), so they are **PowerShell (`.ps1`)**. Scripts `5`–`7` run
**inside the Ubuntu VM**, which has no PowerShell by default, so they stay
**Bash (`.sh`)**. Forcing `.ps1` on the VM would require installing PowerShell
there for no benefit.

> Every script MUST be idempotent. Re-running the whole numbered sequence on an
> already-provisioned tenancy must be a no-op that returns the existing resource
> IDs instead of failing or creating duplicates.

### The idempotency pattern every script follows

PowerShell (local scripts `1`–`4`):

```powershell
# get-or-create: return the existing resource if present, else create it
$vcnId = (oci network vcn list -c $cid `
  --query "data[?\"display-name\"=='paperless-vcn'].id | [0]" --raw-output 2>$null)
if (-not $vcnId -or $vcnId -eq "null") {
  $vcnId = (oci network vcn create -c $cid --cidr-block 10.0.0.0/16 `
    --display-name paperless-vcn --wait-for-state AVAILABLE `
    --query 'data.id' --raw-output)
}
```

Bash (VM scripts `5`–`7`) follows the same get-or-create shape with `$(…)` and
`2>/dev/null` instead.

### The numbered scripts

These will live in `cloud/scripts/` and run top-to-bottom. Each header says
**where it runs** (local machine vs the VM) so the sequence is unambiguous.

| # | Script | Runs on | What it does (idempotently) |
|---|---|---|---|
| `0` | `00-config.env` | — (sourced) | Holds OCIDs, region, shape, ssh key path. The only file you edit by hand. |
| `1` | `1-create-network.ps1` | local (Windows) | Creates VCN, subnet, internet gateway, route table, security list with ingress 22/80/443. Each get-or-create. |
| `2` | `2-create-instance.ps1` | local (Windows) | Launches `VM.Standard.A1.Flex` (2 OCPU / 12 GB, Ubuntu 24.04). Skips if it exists; **retries with backoff** on "out of host capacity". |
| `3` | `3-create-volume.ps1` | local (Windows) | Optional extra block volume for the archive (skips if present). |
| `4` | `4-print-connection.ps1` | local (Windows) | Prints the instance's public IP and the SSH command. Never modifies anything. |
| `5` | `5-install-docker.sh` | VM (Ubuntu, via ssh) | Installs Docker + compose plugin. Re-runnable; detects an existing install. |
| `6` | `6-deploy-stack.sh` | VM (Ubuntu, via ssh) | `git clone`s the repo, copies `gemini*.api` + prompts/config, fills `.env.cloud`, then `docker compose up -d`. Idempotent — skips steps already done. |
| `7` | `7-setup-https.sh` | VM (Ubuntu, via ssh) | Installs Caddy, points DuckDNS subdomain at the VM, gets Let's Encrypt cert. Re-runnable. |

**"Out of host capacity" retry** (in `2-create-instance.ps1`): the launch is
wrapped in a loop that catches Oracle's capacity error and retries with a backoff
(and a cap on total attempts). Free-tier ARM slots are scarce, so this loop is
the whole reason the CLI path is viable.

## The always-free numbers (corrected)

- **Always-free ARM = 2 OCPU / 12 GB RAM** (not 4/24 — that's the 30-day *trial*).
- ~200 GB total block storage (shared between boot volume and any data volume).

**RAM budget — 12 GB is enough.** All seven containers together use roughly 3–4 GB
at rest:

| Service | ~ RAM |
|---|---|
| paperless-ngx webserver | ~1 GB |
| paperless-gpt (Go) | ~0.5 GB |
| postgres (`db`) | ~0.4 GB |
| pgvector (`vectordb`) | ~0.4 GB |
| semantic-search + keypool (FastAPI) | ~0.3 GB each |
| redis | ~0.1 GB |

OCR itself is **off-box** (Gemini API), so CPU stays low. The binding constraint
is storage, not compute — 200 GB is roughly 35–50k documents at 3–5 MB each.

## File layout — local vs cloud (the separation rule)

Nothing in `paperless/` changes. The local compose keeps its Windows bind mounts.
Cloud-specific files get their own top-level `cloud/` directory:

```
repo root
├── plan/                          ← this folder (planning docs)
│   ├── oracle-cloud-setup.md
│   └── notifications.md
├── cloud/                         ← NEW, created when we actually deploy
│   ├── scripts/
│   │   ├── 00-config.env          # OCIDs, region, shape, ssh key (gitignored)
│   │   ├── 00-config.env.example  # committed template
│   │   ├── 1-create-network.ps1   # run on Windows
│   │   ├── 2-create-instance.ps1  # run on Windows
│   │   ├── 3-create-volume.ps1    # run on Windows
│   │   ├── 4-print-connection.ps1 # run on Windows
│   │   ├── 5-install-docker.sh    # run on the Ubuntu VM
│   │   ├── 6-deploy-stack.sh      # run on the Ubuntu VM
│   │   └── 7-setup-https.sh       # run on the Ubuntu VM
│   ├── docker-compose.cloud.yml   # Linux/ARM variant of the compose file
│   ├── .env.cloud.example         # secrets template (real .env.cloud gitignored)
│   └── README.md                  # step-by-step deploy runbook
├── paperless/                     ← UNCHANGED, local-only
│   └── docker-compose.yml         # keeps C:/paperless-ngx/processed Windows bind
├── docs/                          ← unchanged
└── AGENTS.md                      ← unchanged
```

**Rules:**

- `paperless/docker-compose.yml` = **local only** (Windows bind mounts, desktop
  DBeaver port binding).
- `cloud/docker-compose.cloud.yml` = **cloud only** (named `media` volume instead
  of the Windows bind, arm64-pinned `paperless-gpt`, internal-only ports).
- Shared, environment-agnostic code — `keypool/`, `semantic-search/`, `scripts/`,
  `prompts/`, `config/`, `gemini*.api` — is `git clone`d up, but its *source* stays
  where it is. Only cloud-specific compose/env/scripts live under `cloud/`.

## The deploy steps

1. **One-time OCI prerequisites** — install the OCI CLI, generate an API signing
   key, collect tenancy/user/compartment OCID + fingerprint + region (the same
   setup Terraform and CLI both need). Fill these into `00-config.env`.
2. **Run scripts `1`–`4` locally (PowerShell)** — create the network and instance,
   then print the connection details. Re-run any of them safely (idempotent).
3. **SSH in** → run `5-install-docker.sh`, then `6-deploy-stack.sh` (clone repo,
   copy `gemini.api` + `gemini-ocr-models.api` + prompts/config, fill `.env.cloud`,
   `docker compose -f docker-compose.cloud.yml up -d`).
4. **Create the paperless superuser**; recreate the native "Auto OCR + Title"
   workflow (it lives in the DB, not the repo).
5. **Run `7-setup-https.sh`** — DuckDNS subdomain + Caddy for HTTPS (free, no
   tunnel needed since Oracle gives a public IP).
6. **Android:** the Paperless Mobile app pointed at the subdomain.

## Caveats to handle at deploy time

- **arm64 tag pin** — `paperless-gpt` publishes `arm64` tags separately from
  `latest`, so the cloud compose must pin an explicit arm64 tag.
- **"Out of host capacity"** — ARM free-tier slots are scarce; `2-create-instance.ps1`
  retries with backoff for this.
- **Idle reclaim** — Oracle reclaims idle always-free ARM instances. Mitigate with
  regular use + a `document_exporter` backup.
- **Regenerate secrets** — `PAPERLESS_SECRET_KEY` and DB passwords must be new,
  not reused from the PC.

## Starting fresh vs migrating

Deploy **empty** and start fresh. `document_exporter` on the PC → transfer →
`document_importer` on cloud works *later* if we want to merge (imported docs get
new IDs, no data loss).

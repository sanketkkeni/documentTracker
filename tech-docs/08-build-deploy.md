# Build, Test & Deploy

## GitHub

| | |
|---|---|
| Repository | `https://github.com/sanketkkeni/documentTracker` (public, `main`) |
| CI/CD | Manual — no workflows; deploy from the workstation |
| Images | Pinned by repo digest; bump digest + version comment together |

---

## Local deployment (Windows + Docker Desktop)

### Prerequisites

| Tool | Purpose |
|---|---|
| Docker Desktop (WSL2 backend) | Runs the stack |
| PowerShell 5.1+ | Compose commands and cloud scripts |
| `uv` | Tests / Python dev for the three `pyproject.toml` projects |
| OCI CLI | Only for `cloud/scripts/` (`install.ps1` from Oracle if missing) |

### First-time setup

1. Copy `paperless/.env.example` → `paperless/.env`; generate real values for every `REPLACE_WITH_*` (50-char `PAPERLESS_SECRET_KEY`, strong DB/vector passwords, admin password, random `KEYPOOL_TOKEN`). Set `GOOGLEAI_API_KEY` and `EMBEDDING_API_KEY` equal to `KEYPOOL_TOKEN`.
2. Create `paperless/gemini.api` (one Gemini key per project per line). `paperless/gemini-ocr-models.api` is tracked and needs no edit.
3. Start:
   ```powershell
   docker compose -f paperless/docker-compose.yml up -d
   ```
4. Create the DRF token and put it in `.env` as `PAPERLESS_API_TOKEN`:
   ```powershell
   docker compose -f paperless/docker-compose.yml exec webserver python manage.py drf_create_token admin
   docker compose -f paperless/docker-compose.yml up -d --force-recreate paperless-gpt semantic-search
   ```
5. Create the native paperless-ngx workflow *Auto OCR + Title* (not in the repo, lives in the DB) — trigger Document Added (sources consume folder, API upload, mail, web UI) → assign tag `ocr-title`. On the cloud VM `cloud/scripts/setup-workflow.py` creates it.
6. Open http://localhost:8000 (Paperless) and http://localhost:8090 (semantic search). The semantic search page uses the paperless session cookie; log in at `:8000` first.

### Adding a document

Drop a file into `paperless/consume/` or upload through the UI/API; watch `http://localhost:8090/pipeline`.

---

## Tests

Three **uv** projects (each own `pyproject.toml` + `uv.lock`); no root workspace.

| Project | Command | Coverage |
|---|---|---|
| `paperless/keypool` | `cd paperless/keypool; uv run pytest` | **100%** |
| `paperless/semantic-search` | `cd paperless/semantic-search; uv run pytest` | **100%** |
| `paperless/scripts` | `cd paperless/scripts; uv run pytest` | **100%** |

Pure unit tests — Postgres, Gemini and paperless are stubbed; no network.

### Cloud scripts (Pester)

```powershell
cd cloud\scripts\tests
.\run-tests.ps1
```

53 tests covering `OciCommon.psm1` (rule merging, SSH ingress reconciliation, cost guards, shape/arch helpers).

### Dependency changes

```powershell
cd paperless/keypool   # or semantic-search / scripts
# edit pyproject.toml dependencies / dev group
uv lock
uv sync
```

Commit the updated `uv.lock`; Dockerfiles run `uv sync --frozen --no-dev`.

---

## Cloud deployment

See `06-cloud-deployment.md` for the full procedure. Short form:

```powershell
cd cloud\scripts
. .\oci-auth.ps1; Initialize-OciAuth
.\1-create-network.ps1
.\2-create-instance.ps1
.\9-inventory.ps1
# copy stack + .env.cloud + gemini.api to VM:/opt/paperless
# on VM:
bash 5-install-docker.sh
bash 6-deploy-stack.sh core
docker compose exec webserver python manage.py drf_create_token admin   # paste into .env
bash 6-deploy-stack.sh full
python setup-workflow.py
bash 7-setup-https.sh kenidocs.duckdns.org
```

### Changing the cloud stack

- Repo `cloud/docker-compose.cloud.yml` → copy to VM `/opt/paperless/docker-compose.yml` (diff first), then `docker compose up -d --force-recreate <service>`.
- `.env` edits require container recreation, not restart.
- `gemini.api` / `gemini-ocr-models.api` changes are read live.

---

## Common operations

| Task | Command |
|---|---|
| Start / stop local | `docker compose -f paperless/docker-compose.yml up -d` / `down` |
| Status | `docker compose -f paperless/docker-compose.yml ps` |
| Validate compose | `docker compose -f paperless/docker-compose.yml config` |
| Logs | `docker compose -f paperless/docker-compose.yml logs -f <service>` |
| Rebuild custom service | `docker compose -f paperless/docker-compose.yml up -d --build keypool` (or `semantic-search`) |
| Recreate after `.env` edit | `docker compose -f paperless/docker-compose.yml up -d --force-recreate <service>` |
| Reindex incrementally | `docker compose -f paperless/docker-compose.yml exec -T semantic-search python -c "import indexer; print(indexer.index_all())"` |
| Reindex everything | `docker compose -f paperless/docker-compose.yml exec -T semantic-search python -c "import indexer; print(indexer.index_all(force=True))"` |
| keypool health | `docker compose -f paperless/docker-compose.yml exec keypool python -c "import urllib.request;print(urllib.request.urlopen('http://localhost:8091/health').read().decode())"` |
| Rename existing files | `docker compose -f paperless/docker-compose.yml exec webserver document_renamer` |
| Rebuild paperless search index | `docker compose -f paperless/docker-compose.yml exec webserver document_index reindex --recreate --no-progress-bar` |
| Inspect vector store | `docker compose -f paperless/docker-compose.yml exec vectordb psql -U semantic -d semantic -c "select count(*) from chunks;"` |
| Cloud inventory | `cd cloud\scripts; .\9-inventory.ps1` |
| Cloud teardown | `cd cloud\scripts; .\9-teardown.ps1` |

## Backups

| Item | Why |
|---|---|
| `pgdata` volume + `media` volume | The archive |
| `paperless/prompts/`, `paperless/config/` | Customisations |
| `paperless/.env`, `paperless/gemini.api` | Config + keys (not in git) |
| `cloud/.env.cloud`, `cloud/scripts/00-config.ps1`, `cloud/resources.md` | Cloud config (not in git) |

`vectordata` is disposable — rebuild with a full reindex. Export documents via paperless-ngx Settings → Export (`document_exporter`).

## Updating prompts / workflows

- `paperless/prompts/ocr_prompt.tmpl` and templates: edit, then restart paperless-gpt (templates load at startup; workflow files are re-read each poll cycle, but the prompt template requires restart).
- Workflow files under `paperless/prompts/workflows/ocr-title/` are re-read every poll; no restart needed.
- Tag IDs in the paperless-ngx DB are not stable across rebuilds — `setup-workflow.py` resolves/creates by name and validates the created trigger/assignment shape.

## Troubleshooting

See `docs/operations.md` → Common Problems, `docs/ocr-pipeline.md` → Troubleshooting, and `gotchas/` (one file per domain: cloud-stack, postgres, powershell, oci-networking, oci-compute, oci-iam, oci-credentials, cost, testing-pester).

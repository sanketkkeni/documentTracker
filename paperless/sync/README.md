# Two-way document sync (local <-> cloud)

`paperless/sync/` is a small Python tool that keeps the local paperless-ngx
stack (`http://localhost:8000`) and the cloud stack
(`https://kenidocs.duckdns.org`) in sync over their REST APIs.

## What it syncs

- **Documents** — original file, OCR content, title, created date, ASN, owner,
  tags, correspondent, document type, storage path, custom fields. Documents
  are matched across instances by the SHA-256 checksum of their original file
  (the same value paperless stores in `Document.checksum`, looked up via
  `?checksum__iexact=`).
- **Shared labels** — tags, correspondents, document types, storage paths,
  custom fields (created by name on the target when missing).
- **Owners** — mapped by username; a missing owner on the target is created
  **inactive with no password** (`username` + `email` + `is_active: false`), so
  documents have a real owner but an admin must activate the account (and set a
  password) before the user can log in or see the synced documents. Passwords /
  groups / MFA are not synced.
- **Settings (cloud -> local, cloud is golden)** — ApplicationConfiguration
  (non-secret fields) and workflow enabled/order. The initial full clone (below)
  copied every setting, workflow, saved view and UI setting; the API tool keeps
  the exposed settings in line and warns about saved views.
- **Deletions** — with `--delete`, a doc deleted on one side is moved to the
  other side's trash (soft delete, recoverable); a tombstone in the state file
  stops it being recreated.
- **No re-OCR** — when creating a document on the target, the target's native
  workflows are disabled while the original file is uploaded; the content is
  then patched back from the source and the workflows re-enabled. paperless-gpt
  never triggers Gemini OCR for synced documents.

## Running

```powershell
cd paperless\sync
# once: copy .env.example to .env and fill in the two API tokens
python sync.py --dry-run     # show the plan, change nothing
python sync.py              # sync both ways (+ settings cloud -> local)
python sync.py --push       # local -> cloud only (local is the source for conflicts)
python sync.py --pull       # cloud -> local only (cloud is the source for conflicts)
python sync.py --delete     # also propagate deletions (soft delete to trash)
python sync.py --no-wake    # do not wake the cloud VM first
```

- With both directions (default) conflicts are last-write-wins by `modified`.
- `--pull` treats cloud as the source of truth for differing documents (makes
  local match cloud); `--push` treats local as the source (makes cloud match
  local). This is also how a cloud-only owner gets auto-created locally (as an
  inactive account) on a pull.

The tool wakes the cloud VM via the wake URL when it is asleep; every API call
goes through Caddy, so the 5-minute idle timer keeps resetting and the VM stays
up for the run. `--dry-run` still reads the cloud, so it wakes it too.

State lives in `paperless/sync-state.json` (gitignored): checksum -> document
id pairs and deletion tombstones. Delete it to start fresh; the first run then
downloads every document's original file to hash it and re-pair everything.

## Initial cloud -> local golden seed (one-time)

The cloud instance was the golden source; local was reset and re-seeded:

1. Exported local to `paperless/export/local-backup/` (full backup). Compared it
   to the cloud export by checksum: **0 local-only documents** (local 28 was a
   subset of cloud 31), so nothing local was lost by wiping.
2. Exported cloud with `document_exporter` into
   `paperless/export/cloud-seed/` (94 files, 31 documents + manifest).
3. Reset local paperless volumes: `docker compose down` then
   `docker volume rm paperless_data paperless_media paperless_pgdata
   paperless_redisdata paperless_vectordata`; also removed the old
   paperless-gpt local history (`paperless/db/modification_history.db`).
4. Filtered the cloud manifest against local's 3.1.3 models (the cloud is
   3.6.0): dropped the two 3.6-only `ApplicationConfiguration` fields
   (`barcode_store_values`, `llm_embedding_api_key`). The original manifest is
   kept as `cloud-seed-manifest-original.json`.
5. Imported the cloud snapshot with `document_importer`: documents, files, OCR
   content, users (with their password hashes), groups/permissions, tags,
   workflows, app config, UI settings, notes, custom fields.
6. Removed local's fresh-install `AnonymousUser` (cloud has no such user),
   created the local API token for `skkeni04` (same value as
   `paperless/.env`'s `PAPERLESS_API_TOKEN`), recreated `paperless-gpt` and
   `semantic-search`, and reindexed both search indexes (`document_index
   reindex`, `indexer.index_all()`).
7. Seeded `paperless/sync-state.json` from the cloud manifest checksums
   (`pairs[sha] = {local: pk, cloud: pk}`).

After the seed the sync dry-run reported `create=0 update=0 delete=0
warnings=0` — local is an exact copy of cloud.

## Verified live (smoke test)

- update: title changed on cloud -> `update local` on next sync; reverted cleanly.
- create: a new doc uploaded on local -> synced to cloud with the same
  title/content/tags/owner and `ocr-title` absent (no Gemini OCR run on the
  target; `--dry-run` plan showed the create first).
- delete: doc deleted on local -> `--delete` moved the cloud copy to trash;
  re-run did not resurrect it.
- the throwaway test doc was purged from both trash bins and the state tidied.

## Caveats

- Documents are matched by checksum; v1 ignores document *versions*
  (`root_document` non-null rows) and duplicate checksums within one instance
  (warned).
- Local is 3.1.3 and cloud is 3.6.0; the API is tolerant (unknown fields are
  ignored), and the sync avoids version-specific fields.
- A user auto-created by the sync is **inactive with an unusable password** —
  an admin must activate the account and set a password on the target
  (Django admin -> `/admin/auth/user/` -> tick Active).
- `--delete` is opt-in; without it deletions are reported as warnings only.
- Changes to saved views / other users' UI settings are not cloned by the API
  tool (re-run the golden seed to re-clone everything).

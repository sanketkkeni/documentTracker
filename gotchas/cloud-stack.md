# Cloud stack gotchas

Problems specific to running the containers on the VM. OCI-level problems are in
the other files here.

## Internal service calls get a bare HTML 400

**Symptom:** `paperless-gpt` and `semantic-search` log
`received HTML response instead of JSON (status: 400)` with
`<h1>Bad Request (400)</h1>`, while the same request from the host returns `200`.

Django rejects the request because of its `Host` header. Service-to-service calls
use `http://webserver:8000`, and setting `PAPERLESS_URL` narrows the allowed
hosts to that URL's host only — `webserver` is not in it.

**Fix:** the internal name must be allowed explicitly:

```yaml
PAPERLESS_ALLOWED_HOSTS: "webserver,localhost,127.0.0.1,${PAPERLESS_PUBLIC_HOST}"
```

`PAPERLESS_URL` alone is not enough. Recreate `webserver` after changing it.

## A restart briefly looks like a permanent failure

**Symptom:** after `docker compose up -d webserver`, the other services log
`connect: connection refused` or `400`, and continue to look broken.

Those errors are written once per poll cycle and stay in `docker compose logs`.
`paperless-gpt` polls every ~5 minutes, so stale errors linger long after the
cause is gone.

**Check the timestamp, not the presence of `level=error`:**

```bash
docker compose logs --since 90s paperless-gpt | grep -c 'level=error'
```

`0` means healthy. Also wait for `webserver` to report `(healthy)` before
concluding anything — it runs migrations on first start.

## keypool has no published port on purpose

**Symptom:** `curl http://127.0.0.1:8091/health` returns `000` and looks like a
dead service.

`keypool` is internal-only by design: it exists to proxy Gemini traffic for the
other containers and must never be reachable from outside the compose network.
Its absence from `docker compose ps` PORTS is correct.

It also refuses proxy calls without the shared token (`KEYPOOL_TOKEN`, sent as
the caller's API key) — only `/health` is open, because the pipeline page reads it.

Check it from inside the network instead — note the images are minimal and have
no `curl`:

```bash
docker compose exec -T semantic-search python -c "import urllib.request;print(urllib.request.urlopen('http://keypool:8091/health').read())"
```

## `docker compose exec` does not see every `.env` variable

**Symptom:** `os.environ['PAPERLESS_API_TOKEN']` raises `KeyError` inside the
`webserver` container.

`docker compose exec` only exposes variables declared in that service's
`environment:` block. `PAPERLESS_API_TOKEN` is declared for `paperless-gpt` and
`semantic-search`, not for `webserver`.

**Fix:** pass it explicitly, or read it from the file on the host.

## Exec bits are lost when tar-ing from Windows

**Symptom:** every document fails to consume with

```
ConsumerError: Error while executing pre-consume script:
[Errno 13] Permission denied: '/usr/src/paperless/scripts/fix-orientation.py'
```

Windows has no executable permission to preserve, so `tar` from a Windows machine
stores `0644` and the script cannot run. The file *looks* present in the container.

**Fix:** after extracting on the VM:

```bash
chmod +x /opt/paperless/scripts/fix-orientation.py /opt/paperless/scripts/orientation.py
```

The deploy step must always do this.

## A failed consume is not retried automatically

**Symptom:** the pre-consume script is fixed, but the file just sits in `consume/`
and no document appears.

The consumer does not re-attempt a file that already failed. Remove it and re-add,
or upload through the API:

```
curl -H "Authorization: Token $TOK" -F "document=@file.png" http://127.0.0.1:8000/api/documents/post_document/
```

API upload also avoids the folder-watching delay.

## Mounted directories can be owned by `opc`

**Symptom:** `scp` into `/opt/paperless/consume` fails with `Permission denied`,
even though `/opt/paperless` belongs to `ubuntu`.

Extraction or a `sudo mkdir` can leave `consume`, `export` and `db` owned by `opc`
or a container UID.

**Fix:** `sudo chown -R ubuntu:ubuntu /opt/paperless/{consume,export,db}`.

## paperless-gpt: "attempt to write a readonly database"

**Symptom:** OCR succeeds, then the update fails:

```
attempt to write a readonly database
INSERT INTO modification_histories ...
```

`paperless-gpt` keeps its own SQLite history in `./db` and runs as a non-root UID
(`paperless`). If that directory or file is not writable by it, every document
fails *after* paying for the Gemini call — the tag is reverted and nothing is
saved.

**Fix:** make the directory and file writable:

```bash
sudo chown -R 0:0 /opt/paperless/db && sudo chmod -R 777 /opt/paperless/db
```

## A workflow created through the API needs a webserver restart

**Symptom:** `POST /api/workflows/` returns 201, the workflow shows `enabled=true`
with the right trigger and action, but documents are never tagged.

paperless-ngx caches workflows; a newly created one is not consulted until the
worker reloads.

**Fix:** `docker compose restart webserver`, then upload — the next document is
tagged automatically.

## API upload does not guarantee instant auto-tagging, but does work

After the restart above, an API upload (`post_document`) correctly picked up the
`ocr-title` tag and ran the full OCR → title → rename chain with no manual step.
If a document appears untagged, check the workflow cache before assuming the
trigger is wrong.

## Migrating an archive: three traps in a row

### The exporter includes trashed documents, and dies on a missing file

**Symptom:**

```
FileNotFoundError: .../media/documents/archive/orient0-test-upload.pdf
```

The exporter walks **trashed** documents too. If a trashed document's archive
file was deleted, the export aborts *after* writing some files and **without
`manifest.json`** — the output is unusable.

**Fix:** permanently delete the trash first. `delete()` is a soft-delete and does
nothing to already-trashed rows; the permanent one is `hard_delete()`:

```python
Document.global_objects.filter(deleted_at__isnull=False).hard_delete()
```

Verify `Document.objects.count()` unchanged and trash 0 before re-running.

### Import dies on the tag unique constraint

**Symptom:**

```
duplicate key value violates unique constraint "documents_tag_unique_name_owner"
DETAIL: Key (name, owner_id)=(ocr-title, 2) already exists.
```

Tags created by hand (or by a workflow script) before the import collide with the
ones in the manifest.

**Fix:** delete workflows and tags before importing — the manifest recreates them,
and `setup-workflow.py` re-links the trigger afterwards:

```python
Workflow.objects.all().delete(); Tag.objects.all().delete()
```

The imported workflow's `assign_tags` was correctly re-pointed to the new tag id,
so re-running `setup-workflow.py` reported "already exists" and no fix was needed.

### `docker compose run` does not run management commands here

**Symptom:** `docker compose run --rm webserver document_importer ...` exits 1 with
only s6/celery/granian startup-shutdown noise; exit code hides the real error.

The s6-overlay entrypoint starts the whole service stack and the command's output
is buried.

**Fix:** run it with `exec` against a live container:

```bash
docker compose up -d webserver
docker compose exec -T webserver document_importer /usr/src/paperless/export --no-progress-bar
```

### A manifest version-mismatch warning is non-fatal

```
Version mismatch: Currently 3.6.0, importing 3.1.3. Continuing, but import may fail.
```

That is the **manifest schema** version (exporter 5.2.16 vs importer 5.2.19), not
the app version. The import completed with `exit=0` and all 28 documents intact.

### Ownership does not come across

The manifest records the original owner's username. If that user does not exist on
the target, documents land with `owner = NULL` and a regular user sees an empty
archive. Assign after import:

```python
Document.objects.all().update(owner=User.objects.get(username='member'))
```

## The VM's `docker-compose.yml` is a copy — editing the repo file does nothing

**Symptom:** you add an env var to `cloud/docker-compose.cloud.yml`, run
`docker compose up -d`, and the container never sees it (here: keypool stayed
open because `KEYPOOL_TOKEN` was unset).

`/opt/paperless/docker-compose.yml` on the VM is a **standalone copy**, not a
bind-mount or sync of the repo. Editing `cloud/docker-compose.cloud.yml` only
changes the source; the running stack reads the VM copy.

**Fix:** diff before you replace it, then copy it over and recreate:

```powershell
scp -i $key cloud/docker-compose.cloud.yml ubuntu@$ip:/tmp/new-compose.yml
ssh -i $key "ubuntu@$ip" "diff -u /opt/paperless/docker-compose.yml /tmp/new-compose.yml"
# if the diff is only your change:
ssh -i $key "ubuntu@$ip" "cd /opt/paperless && cp docker-compose.yml docker-compose.yml.bak && mv /tmp/new-compose.yml docker-compose.yml && docker compose config --quiet && docker compose up -d keypool"
```

Same applies to `app.py`/scripts copied up earlier — uploading is a separate step
from editing the repo. After changing compose, a plain `up -d` will not pick up
`.env` changes without recreating the affected service.

## Re-running 7-setup-https.sh rewrites the whole Caddyfile

**Symptom:** after re-running the HTTPS script, `/semantic` stopped working (the
request fell through to paperless and 404'd).

The script `tee`s a fresh `/etc/caddy/Caddyfile`. It originally wrote only
`reverse_proxy $UPSTREAM`, dropping the `handle_path /semantic/*` block that had
been added by hand.

**Fix:** the script now writes the complete config — semantic block plus the
security headers (HSTS, nosniff, Referrer-Policy, X-Frame-Options, `-Server`).
Keep the script template and the live Caddyfile identical; if you hand-edit one,
edit the other. Apply with:

```bash
sudo cp /tmp/Caddyfile /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

## `:latest` drifted between the local and cloud deployments

**Symptom:** two deployments of "the same" stack serve different API behaviour,
and `docker compose pull` silently changes a version.

Measured: local `ghcr.io/paperless-ngx/paperless-ngx:latest` was **3.1.3** while
cloud was **3.6.0**; `icereed/paperless-gpt:latest` was v0.31.0 on both.

**Fix:** pin `image:` to the repo digest in *both* compose files, using the
digest each deployment is already running so nothing changes on deploy:

```powershell
docker image inspect ghcr.io/paperless-ngx/paperless-ngx:latest --format '{{json .RepoDigests}}'
```

Use the **RepoDigest** (`name@sha256:...`), not `.Id` — `.Id` is the image config
digest and generally differs. Keep the version in a trailing comment.

## Deleting a user does not delete their documents — it makes them public

**Symptom:** after removing an account, its documents are still there, now visible to
*everyone*; disk usage is unchanged.

`owner` is a `SET_NULL` foreign key on the shared `ModelWithOwner` base class:

```python
class ModelWithOwner(models.Model):
    owner = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
```

And document visibility explicitly includes ownerless rows:

```python
Q(owner=self.request.user) | Q(owner__isnull=True)
```

So deleting a user:

- **keeps** their documents, tags, correspondents, document types and storage paths,
  with `owner` set to NULL
- **keeps** every file on disk (no space is reclaimed)
- **removes** the user's guardian object permissions (so grants they made vanish),
  their sessions, and sets `owner` to NULL on their share links
- **exposes** their documents to all remaining users, because unowned documents are
  visible to anyone with `view_document`

**Correct order:** reassign first, then delete.

```python
u = User.objects.get(username='leaver')
other = User.objects.get(username='admin')
Document.objects.filter(owner=u).update(owner=other)
Tag.objects.filter(owner=u).update(owner=other)
Correspondent.objects.filter(owner=u).update(owner=other)
DocumentType.objects.filter(owner=u).update(owner=other)
StoragePath.objects.filter(owner=u).update(owner=other)
u.delete()
```

Reclaiming disk is a separate action — deleting documents (trash, then permanent
delete) is what removes files.

## After an import, a regular user sees "You do not have permission"

**Symptom:** logging in as a non-superuser, the dashboard shows

```
Error loading settings
URL: /api/ui_settings/   Status: 403   You do not have permission to perform this action.
```

and `/api/documents/` also returns 403.

The importer recreates **groups by name but not their permission assignments**. A
group called `all access` arrived with **0 permissions**, so its members can
authenticate and open the UI but are authorised for nothing.

**Fix:** grant the permissions to the group:

```python
from django.contrib.auth.models import Group, Permission
g = Group.objects.get(name='all access')
g.permissions.set(Permission.objects.all())   # 0 -> 178
```

Then `/api/ui_settings/`, `/api/documents/` and `/api/tags/` all return 200 for
that user, and documents they own become visible.

## The import replaces existing user accounts

**Symptom:** the username you created before importing no longer exists; you can
no longer log in as it.

The manifest contains users, and the importer restores them by primary key — so an
existing account is **overwritten**, not merged. A cloud user created as `admin`
became the imported local admin account, with the local password hash.

**Consequences:**
- Log in with the imported username and the **local** password.
- `PAPERLESS_ADMIN_USER` / `PAPERLESS_ADMIN_PASSWORD` only apply when the user does
  not exist yet; they cannot restore a renamed account.
- Check who exists before assuming: `get_user_model().objects.all()`.

## Publishing a second app on the same host must share the session cookie

**Goal:** `https://host/semantic/` (the search UI) should need no separate login.

Cookies are **host-scoped**, so a subdomain (`search.host`) can never see
paperless's `sessionid`, and `SESSION_COOKIE_DOMAIN` is unset — the only way to get
true single sign-on is to serve the app on the **same hostname**.

What that required:

1. **Caddy** — strip the prefix before proxying:
   ```
   redir /semantic /semantic/ 308
   handle_path /semantic/* {
       reverse_proxy 127.0.0.1:8090
   }
   reverse_proxy 127.0.0.1:8000
   ```
2. **The app's static pages must use relative URLs.** `fetch('/search')` and
   `href="/pipeline"` break under a prefix — they hit paperless instead. Use
   `fetch('search?q=')` and `href="pipeline"`; those resolve correctly at `/` and
   at `/semantic/`.
3. **The app validates the cookie itself**, by forwarding it to a known-protected
   endpoint:
   ```python
   requests.get(f"{PAPERLESS_BASE_URL}/api/profile/",
                headers={"Cookie": cookie_header}, timeout=10).status_code == 200
   ```
   `GET /api/profile/` returns 401 without a live session, so this needs no
   knowledge of paperless's internals and cannot drift out of sync.

Verified: no cookie → `401` with a login page; valid `sessionid` → `200` for `/`
and every `/semantic/...` route.

Cookies are scoped by **hostname, not port** — so the local stack gets the same
SSO without any proxy: a `sessionid` set at `http://localhost:8000` is sent to
`http://localhost:8090`, and one set at `http://<lan-ip>:8000` is sent to
`http://<lan-ip>:8090`. But `localhost` and `127.0.0.1` are *different hosts*, so
logging in on one and opening the other shows the 401 login page. Use the exact
host you signed in on.

Because the middleware calls `requests.get` (blocking) from async code, it is
dispatched with `run_in_threadpool` — otherwise one slow auth check stalls the
event loop.

## Session auth is not document authorization

**Symptom:** any logged-in user could search the semantic index and read snippets
of documents they cannot open in paperless; `/pipeline/*` likewise exposed titles,
filenames, models and durations for the whole archive.

The middleware only proved a session was *valid* (`/api/profile/` returned 200).
Authentication is not authorization, and the vector store has no notion of
ownership — the indexer embeds **every** document, so nothing filtered results by
user.

**Fix:** use paperless as the visibility oracle. Called with the user's own
cookie, `/api/documents/` already returns only what that account may open:

```python
GET {PAPERLESS}/api/documents/?fields=id&page_size=100   # as the user
```

Then restrict the vector query:

```sql
... FROM chunks WHERE paperless_doc_id = ANY(%s) ORDER BY embedding <=> %s LIMIT %s
```

and filter `/pipeline/status` / `/pipeline/runs` by the same id set.

Rules that must not be "simplified":

- **Fail closed.** Any error fetching ids returns an empty set, never the whole
  archive. A paperless outage must produce zero results, not everything.
- **Only when `REQUIRE_SESSION_AUTH` is on.** Local development is single-user,
  so filtering stays off there (`allowed_doc_ids()` returns `None`).
- Cache the set 60 s per cookie — the vector store is already up to 5 min stale.

Verified on the VM: the owning account saw 28 documents, a no-permission account
saw 0, and its `/search` returned `{"count":0}` without an embedding call.

## Search returns nothing for a regular user but works for admin

**Symptom:** the top search bar shows "0 documents (filtered)" for every query as a
non-superuser, while the admin gets normal results. The unfiltered list still shows
all documents, and the "Title & content" filter still works.

paperless-ngx 5.x uses an **external search index** (`documents/search/_backend.py`)
that stores each document's visibility. Search results are filtered through that
index, not through the live permission tables.

**Cause:** ownership was reassigned (`Document.objects.update(owner=...)`) *after*
the index was built, so the index still thinks the documents belong to someone
else. The superuser bypasses the check, which is why only they see results.

**Fix:** rebuild the index so it picks up the new owners:

```bash
docker compose exec -T webserver document_index reindex --recreate --no-progress-bar
```

Verify by querying **as the affected user**, not as admin:

```python
c = APIClient(); c.force_authenticate(user=<user>)
c.get('/api/documents/', {'query': 'PAN'}, HTTP_HOST='localhost').json()['count']
```

**Order matters:** assign owners *before* rebuilding the index, or rebuild again
afterwards.

## "Title & content" filter vs the search bar

They are different features and the difference is confusing:

| Input | What it does |
|---|---|
| Top **search bar** (`query=`) | full-text: splits words, matches documents containing them |
| **"Title & content"** filter (`title_content=`) | literal substring — the phrase must appear verbatim |

So `PAN card number` finds "Permanent Account Number" through the search bar
(because "number" is present) but not through the filter (the exact string is not).

## Thumbnails look inverted / negative in dark mode

**Symptom:** document cards show photographic negatives on a phone (or any dark-mode
browser), while opening the thumbnail URL directly shows correct colours.

This is **paperless-ngx itself**, not the browser. Its CSS inverts document images
when dark mode is active:

```css
[data-bs-theme=dark] .doc-img { filter: invert(10%); }
[data-bs-theme=dark] .doc-img.inverted { filter: invert(95%) hue-rotate(180deg); }
[data-bs-theme=auto] body .doc-img { filter: invert(10%); }
```

and the frontend adds that `inverted` class from a **user setting**:

```js
getIsThumbInverted() { return this.settingsService.get(DARK_MODE_THUMB_INVERTED) }
```

The label in the UI is **"Invert thumbnails in dark mode"**, in *Settings →
Appearance*, enabled by default.

**Fix:** turn that toggle off (or switch the app theme to Light). Do **not** chase
browser flags — Chrome's auto-dark does not invert images, and a bare image tab is
unaffected because the CSS only applies to `.doc-img` on the page.

**Diagnostic that separates the two:** fetch the thumbnail from the API and look at
it. If the file is correct, the inversion is presentation — CSS — not generation.

## Thumbnails are missing after an import

**Symptom:** document cards show broken images (alt text like
`Government Gazette thumbnail`), but the documents themselves open fine.

The export used `--no-thumbnail` to keep the transfer small, and the importer only
restores what the manifest references. Thumbnails are not regenerated
automatically.

**Fix:** generate them from the archived documents:

```bash
docker compose exec -T webserver document_thumbnails --no-progress-bar
```

Check they exist:

```bash
docker compose exec -T webserver sh -c "ls /usr/src/paperless/media/documents/thumbnails | wc -l"
```

`GET /api/documents/<id>/thumb/` should then return `200 image/webp` with a real
byte count. **Hard-refresh the browser** afterwards — it caches the broken image
and will keep showing the placeholder until the cache is bypassed.

## The archive lives on the boot volume

`/opt/paperless` and the `media` named volume are both on the 50 GB boot disk
(~40 GB usable). There is no separate data disk. See the TBD list in
`cloud/README.md` before importing a large archive.

## API token must be created after first start

`PAPERLESS_API_TOKEN` cannot exist before paperless-ngx has run once. The deploy
is therefore two-phase: `6-deploy-stack.sh core`, then
`docker compose exec webserver python manage.py drf_create_token admin`, put the
token in `.env`, then `6-deploy-stack.sh full`.

## `{title}` filename format warns on newer images

```
Filename format {title} is using the old style, please update to use double curly brackets
```

Harmless — it still works. Kept for parity with the local deployment. Newer
paperless-ngx prefers `{{ title }}`.

## Dashboard "Total documents" shows the whole archive to a regular user

**Symptom:** a new non-superuser account logs in and the dashboard's "Total
documents" is the archive total (e.g. 29), not the number of documents that user
can actually open.

**Cause:** `documents.views.StatisticsView` returns archive-wide stats when
`has_global_statistics_permission(user)` is true — i.e. `is_superuser` **or**
`paperless.view_global_statistics` (`documents/permissions.py`). The post-import
step granted the `all access` group `Permission.objects.all()`, which includes
that permission, so every member got global stats and bypassed the
`permitted_document_ids(user)` filter over the document list.

**Fix:** remove `view_global_statistics` from the group; superusers still get
global stats via `is_superuser`:

```sql
DELETE FROM auth_group_permissions
WHERE permission_id IN (
  SELECT p.id FROM auth_permission p
  JOIN django_content_type ct ON ct.id = p.content_type_id
  WHERE ct.app_label = 'paperless' AND p.codename = 'view_global_statistics'
)
AND group_id = (SELECT id FROM auth_group WHERE name = 'all access');
```

Verify with Django shell: `has_global_statistics_permission(user)` is `False`
and `len(permitted_document_ids(user))` is that user's own count (e.g. 28 of 29
for `kishor`, 1 for `test`, while superuser `skkeni04` stays global).
`cloud/README.md` step 7 now excludes the permission when granting the rest.
Note the group also grants other global permissions deliberately (`all access`
is 177 permissions after removing this one) — only `view_global_statistics` has
this per-user-count side effect.

## Wake helper: manual Stop undid itself, and admin controls were open

**Symptom:** stopping the archive from the wake URL's manage page did not keep
it stopped — the page redirected to the bare wake URL, which saw STOPPED and
called START again. Separately, anyone with the wake URL could hit
`?action=stop` or `?manage=1` without credentials (a denial-of-service and a
cost lever on a PAYG instance).

**Cause:** `?manage=1` and `?action=start|stop` were unauthenticated, and the
stop handler redirected to `/` (the auto-wake path) instead of staying on the
manage page.

**Fix (wake-helper 0.0.5, tightened in 0.0.6):** `WAKE_TOKEN` (function env
var) is required on every request — the bare wake visit, `?manage=1`,
`?action=start|stop` — compared with `hmac.compare_digest`; unset fails closed
(403) and nothing starts. Stop now redirects to `?manage=1&token=...`, and
`?action=start` returns to `?token=...`. The family bookmark is
`$WakeUrl?token=$WakeToken`; both live only in the gitignored
`cloud/scripts/00-config.ps1` (`$WakeUrl`, `$WakeToken`). Never put them in a
tracked file.

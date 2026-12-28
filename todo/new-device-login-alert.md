# TODO: New-device login alert email

**Status: PARKED - approved design, not implemented yet.** Pick this up later.

## Goal

When a user logs in from a device/browser not seen before for that user, send an
email (Gmail SMTP). Once that device has logged in once, never alert again for
the same device.

## Prerequisite: Gmail SMTP

Neither instance has email configured. Add to `paperless/.env` (local) and
`cloud/.env.cloud` (cloud) - both gitignored:

```
PAPERLESS_EMAIL_HOST=smtp.gmail.com
PAPERLESS_EMAIL_PORT=587
PAPERLESS_EMAIL_USE_TLS=true
PAPERLESS_EMAIL_HOST_USER=<gmail address>
PAPERLESS_EMAIL_HOST_PASSWORD=<gmail app password>
PAPERLESS_EMAIL_FROM=<gmail address>
LOGIN_NOTIFY_TO=<recipient gmail address>
```

Needs 2FA on the Gmail account plus an App Password from Google Account ->
Security -> App passwords. `.env.example` / `.env.cloud.example` get placeholder
entries.

## Design

A small custom Django app: `paperless/scripts/login_notify/` - mounted into the
webserver at `/custom/login_notify:ro` (same PYTHONPATH=/custom mechanism as
`sitecustomize.py`) and enabled with `PAPERLESS_APPS: login_notify`.

### Files

- `apps.py` - AppConfig `ready()`:
  - connects `django.contrib.auth.signals.user_logged_in` (fires on web/allauth
    login) to the handler;
  - wraps `paperless.views.PaperlessObtainAuthTokenView.post` so successful
    `POST /api/token/` (Android app) logins are recorded too;
  - appends `LoginNotifyMiddleware` to `settings.MIDDLEWARE`.
- `middleware.py` - reads/sets a persistent device cookie `pdx_device_id`
  (UUID4, max-age 400 days, HttpOnly, SameSite=Lax, Secure over HTTPS). Only
  sets it after a login / when authenticated; no cookie for anonymous requests.
- `notify.py` - device store and mailer:
  - raw table created on demand (no Django migrations):
    `login_notify_devices(user_id, device_id, kind, user_agent, ip, first_seen)`,
    primary key `(user_id, device_id)`; `CREATE TABLE IF NOT EXISTS ...` on the
    default DB.
  - **web device id** = cookie value.
  - **API device id** = `X-Device-Id` header if present (Android app's server
    settings -> Additional headers per phone), else `api:<sha256(user-agent)>`.
  - on login: insert only if the (user, device) row is new; if new -> send mail.
    Any failure is logged, never blocks login.
  - mail via `django.core.mail.send_mail`: username, device label/id, user
    agent, IP (`X-Forwarded-For` aware), timestamp, portal URL.

### Compose changes (local + cloud webserver service)

- volume: `./scripts/login_notify:/custom/login_notify:ro`
- env: `PAPERLESS_APPS: login_notify`, `LOGIN_NOTIFY_TO: ${LOGIN_NOTIFY_TO}`,
  and `PAPERLESS_EMAIL_HOST`, `PAPERLESS_EMAIL_PORT`,
  `PAPERLESS_EMAIL_USE_TLS`, `PAPERLESS_EMAIL_HOST_USER`,
  `PAPERLESS_EMAIL_HOST_PASSWORD`, `PAPERLESS_EMAIL_FROM` mapped from `.env`.
- Apply: `up -d --force-recreate webserver` locally; on cloud copy the compose
  file up first (the VM has its own copy!) and only recreate when the OCR queue
  is idle.

### Tests & docs

- unit tests for the pure helpers (device-id derivation, dedupe logic) under
  `paperless/scripts/tests/`; `uv run pytest` must stay 100%.
- `.env.example` / `.env.cloud.example` entries; a short section in
  `docs/operations.md` (and a `tech-docs/07-security.md` notice).

### Notes / caveats

- The Android app has no cookie; by default every app install shares one
  User-Agent fingerprint, so the app alerts once per user, not per phone after
  the first install. Setting the app's Additional headers per device
  (`X-Device-Id: Sanket-Phone`) makes it truly per-device.
- Clearing browser cookies makes the next login look like a new device again.
- API tokens created via `manage.py drf_create_token` are not logins and do not
  alert.

## Verification

1. Web: log in from a fresh browser profile -> one email; log in again from the
   same profile -> no new email; a different browser -> new email.
2. API: `POST /api/token/` twice with the same UA -> one email; a different
   `X-Device-Id` header -> another email.
3. Check `login_notify_devices` rows.
4. Cloud: same checks against https://kenidocs.duckdns.org.
5. `uv run pytest` in `paperless/scripts` stays at 100% coverage.

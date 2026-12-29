# Paperless auth gotchas

Login / Django-admin / rate-limit surprises on the cloud paperless-ngx stack.

## `/admin/users/` is a 404 — the Django admin Users page is `/admin/auth/user/`

**Symptom:** opening `https://kenidocs.duckdns.org/admin/users/` (while logged
in as a superuser) returns **404 Not Found**, even though the admin itself works.

**Cause:** Django admin URLs are per app/model: `<admin>/<app_label>/<model>/`.
The built-in user model is `auth.User`, so the changelist is
`/admin/auth/user/`, not `/admin/users/`. (`/admin/` and `/admin/auth/user/`
both return 200 for a superuser.)

**Fix:** use the real paths:

- admin index: `https://kenidocs.duckdns.org/admin/` (trailing slash)
- users list: `https://kenidocs.duckdns.org/admin/auth/user/`
- user edit: `/admin/auth/user/<id>/change/`

Anonymous visits to `/admin/` redirect through `/admin/login/` to
`/accounts/login/?next=...` — just log in as a superuser and you land on
`/admin/`. The API Gateway host (wake URL) has no admin route: anything other
than `/wake/` there is 404.

## Locked-out user: "This account is inactive" after 5 failed logins

**Symptom:** a user suddenly cannot log in — the login page says *"This account
is locked after too many failed login attempts. Ask an administrator to unlock
it."* (the 5 wrong attempts themselves show the generic "username and/or
password ... not correct"; the locked wording starts on the 6th attempt).
`/accounts/account_inactive/` shows the same locked wording. Failed attempts
log `lockout: failed login N/5 for user ...` and then
`lockout: user ... locked after 5 failed login attempts`.

**Cause:** the custom `cloud/lockout/` Django app sets `is_active = False` after
5 failed login attempts (web login and `/api/token/`) — permanent until an
admin unlocks it.

**Fix:** unlock with the management command (also clears the failure counter):

```bash
cd /opt/paperless
docker compose exec -T webserver python manage.py unlock_user <username>
docker compose exec -T webserver python manage.py locked_users
```

or Django admin -> `/admin/auth/user/` -> open the user -> tick **Active**.
See `cloud/lockout/README.md`.

## allauth's per-IP login throttles share one bucket behind Caddy

**Symptom:** allauth's built-in `login_failed` limit (`10/m/ip,5/300s/key`) blocks
all users after 10 failed attempts in a minute from *anyone*, not just the
offending client.

**Cause:** paperless sets `ALLAUTH_TRUSTED_PROXY_COUNT = 0` when
`PAPERLESS_TRUSTED_PROXIES` is unset. Allauth then ignores
`X-Forwarded-For` and resolves the client IP from `REMOTE_ADDR` — which is
blank/Caddy-side inside the container, so every request maps to the same "ip"
cache key (visible in Redis as `...login_failed:10/60/ip:ip:::`).

**Fix (optional):** set `PAPERLESS_ALLAUTH_TRUSTED_PROXY_COUNT=1` in the cloud
`.env` (Caddy is one hop) and recreate `webserver`; the per-IP buckets then use
the real client IP (also benefits the `/api/token/` DRF throttle). The
per-username `5/300s/key` rule is unaffected and works either way.

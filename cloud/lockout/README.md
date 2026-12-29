# Lockout (custom Django app)

Deactivates a user account after **5 failed login attempts** and keeps it
locked until an admin reactivates it.

- Mounted read-only into `webserver` at `/custom/lockout` and enabled with
  `PAPERLESS_APPS=lockout` in the cloud `.env` (see `../docker-compose.cloud.yml`).
- Counts failures from Django's `user_login_failed` signal (allauth web login
  and the `/api/token/` endpoint) in the Django cache (Redis); a successful
  login resets the counter. Unknown usernames cannot be locked - they fall back
  to allauth's built-in temporary rate limit.
- Lock means `is_active = False`: Django's auth backend refuses the account,
  existing sessions stop working, and it stays locked across restarts.
- **What the user sees:** the login page shows **"This account is locked after
  too many failed login attempts. Ask an administrator to unlock it."** for
  every attempt on a locked account — any password, on the web login form,
  even after allauth's temporary 5-minute limit has expired. (The 5th wrong
  attempt itself still shows the generic "username and/or password...
  not correct" error; the lock message starts from the 6th attempt.) The
  inactive-account page (`/accounts/account_inactive/`) uses the same wording.
  The app patches paperless's allauth adapter message and template override
  for this. `/api/token/` still returns DRF's generic HTTP 400.
  Note: allauth's `too_many_login_attempts` text is replaced globally, so a
  rate-limited *unknown* username sees the same wording.

## Unlock / inspect (on the VM, from `/opt/paperless`)

```bash
# Unlock one user (also clears the failure counter)
docker compose exec -T webserver python manage.py unlock_user <username>

# Who is locked / has pending failures
docker compose exec -T webserver python manage.py locked_users
```

Or in **Django admin** (requires a superuser account, e.g. `skkeni04`):

1. Log in at `https://kenidocs.duckdns.org/accounts/login/`.
2. Open `https://kenidocs.duckdns.org/admin/` (trailing slash; an
   unauthenticated visit redirects to `/admin/login/` -> `/accounts/login/`).
3. Users list: **`https://kenidocs.duckdns.org/admin/auth/user/`** — note this
   is `/admin/auth/user/`, **not** `/admin/users/` (that returns 404 Not Found).
4. Open the user, tick **Active**, Save.

## Related: allauth's built-in temporary limit

Before this app existed, paperless-ngx already blocked a username for a sliding
~5 minutes after 5 failed attempts (django-allauth `login_failed` default
`10/m/ip,5/300s/key`, evaluated before the password check). That still runs; the
lockout app only adds the permanent `is_active=False` after the same 5 failures.
The per-**IP** part of allauth's limit currently resolves to one shared bucket
(`PAPERLESS_ALLAUTH_TRUSTED_PROXY_COUNT=0` behind Caddy, so allauth sees no
client IP in the cache key); set it to `1` in the cloud `.env` if per-client IP
throttling is wanted. See `gotchas/paperless-auth.md`.

Log lines show under the `paperless.auth` logger:

```
lockout: failed login 3/5 for user `alice`
lockout: user `alice` locked after 5 failed login attempts; ...
```

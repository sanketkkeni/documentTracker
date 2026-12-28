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

## Unlock / inspect (on the VM, from `/opt/paperless`)

```bash
# Unlock one user (also clears the failure counter)
docker compose exec -T webserver python manage.py unlock_user <username>

# Who is locked / has pending failures
docker compose exec -T webserver python manage.py locked_users
```

Or in Django admin (`https://kenidocs.duckdns.org/admin/` -> Users -> tick
*Active*).

Log lines show under the `paperless.auth` logger:

```
lockout: failed login 3/5 for user `alice`
lockout: user `alice` locked after 5 failed login attempts; ...
```

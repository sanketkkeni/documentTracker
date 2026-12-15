# Postgres gotchas

## Changing `POSTGRES_PASSWORD` does not change an existing role's password

**Symptom:** after editing the compose file to use `${PAPERLESS_DBPASS}`, the
webserver goes unhealthy and logs `password authentication failed for user
"paperless"` — even though `.env` and compose agree.

The official Postgres image reads `POSTGRES_PASSWORD` **only while initialising an
empty data directory**. With an existing `pgdata` volume it is ignored, so the
role keeps its old password while the app starts sending the new one.

**Fix:** change the role, then recreate:

```powershell
# 1. change the password inside the running database
docker compose -f paperless\docker-compose.yml exec -T db `
    psql -U paperless -d paperless -c "ALTER ROLE paperless WITH PASSWORD '<new>';"

# 2. rewrite .env, then recreate BOTH so the containers see the new value
docker compose -f paperless\docker-compose.yml up -d --force-recreate db webserver
```

Order matters: `ALTER ROLE` first (the old password still works at that moment),
then recreate. Doing it the other way round locks the app out until the role is
fixed.

To verify, ask the webserver to reach the DB rather than trusting container state:

```powershell
docker compose -f paperless\docker-compose.yml exec -T webserver `
    python manage.py shell -c "from documents.models import Document; print(Document.objects.count())"
```

A count (not a traceback) means the new password works.

Related: `.env` values generally need **container recreation**
(`up -d --force-recreate`), not `restart` — `restart` reuses the old environment.

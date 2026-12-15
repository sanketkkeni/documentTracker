#!/usr/bin/env bash
# Bring up the stack on the VM. Run as the deploy user from /opt/paperless.
#
#   bash /opt/paperless/6-deploy-stack.sh core   # db, broker, webserver only
#   bash /opt/paperless/6-deploy-stack.sh full   # everything
#
# Two phases because the API token cannot exist before paperless-ngx has started
# once: start `core`, create the token, put it in .env, then run `full`.
#
# Idempotent: `docker compose up -d` converges.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/paperless}"
PHASE="${1:-full}"
cd "$APP_DIR"

log() { printf '==> %s\n' "$*"; }

[ -f docker-compose.yml ] || { echo "docker-compose.yml missing in $APP_DIR" >&2; exit 1; }
[ -f .env ] || { echo ".env missing in $APP_DIR" >&2; exit 1; }

if grep -q 'REPLACE_WITH' .env; then
    echo "ERROR: .env still contains REPLACE_WITH placeholders. Fill them in first." >&2
    exit 1
fi

log "validating compose file"
docker compose config --quiet
log "compose file is valid"

if [ "$PHASE" = "core" ]; then
    log "starting core services (db, broker, webserver)"
    docker compose up -d --remove-orphans db broker webserver
else
    # Only the full phase needs the Gemini keys; `core` must boot without them.
    [ -f gemini.api ] || { echo "gemini.api missing in $APP_DIR" >&2; exit 1; }
    log "building locally-built images (keypool, semantic-search)"
    docker compose build
    log "starting all services"
    docker compose up -d --remove-orphans
fi

log "waiting for paperless-ngx to answer"
for i in $(seq 1 60); do
    if curl -fsS -o /dev/null "http://127.0.0.1:8000/" 2>/dev/null; then
        log "webserver is up"
        break
    fi
    if [ "$i" -eq 60 ]; then
        echo "webserver did not answer in 5 minutes; check: docker compose logs webserver" >&2
        exit 1
    fi
    sleep 5
done

log "container status"
docker compose ps

log "disk usage"
df -h / | tail -n 1

#!/usr/bin/env bash
# Install Caddy and front paperless-ngx with automatic HTTPS.
#
#   bash 7-setup-https.sh                 # install Caddy only
#   bash 7-setup-https.sh kenidocs.duckdns.org
#
# Requires the DNS name to already resolve to this VM's public IP; Let's Encrypt
# validates over port 80. Idempotent: re-running rewrites the Caddyfile and
# reloads.
set -euo pipefail

DOMAIN="${1:-}"
APP_DIR="${APP_DIR:-/opt/paperless}"
UPSTREAM="${UPSTREAM:-127.0.0.1:8000}"
SEMANTIC_UPSTREAM="${SEMANTIC_UPSTREAM:-127.0.0.1:8090}"

log() { printf '==> %s\n' "$*"; }

# --- install ----------------------------------------------------------------

if command -v caddy >/dev/null 2>&1; then
    log "caddy already installed: $(caddy version | head -n1)"
else
    log "installing caddy"
    sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl >/dev/null
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | sudo gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    sudo apt-get update -qq
    sudo apt-get install -y caddy >/dev/null
    log "caddy installed: $(caddy version | head -n1)"
fi

if [ -z "$DOMAIN" ]; then
    log "no domain given - Caddy installed but not configured"
    echo ""
    echo "Re-run with the DNS name, e.g.:"
    echo "  bash $0 kenidocs.duckdns.org"
    exit 0
fi

# --- verify DNS -------------------------------------------------------------

log "checking that $DOMAIN resolves to this host"
RESOLVED="$(getent hosts "$DOMAIN" | awk '{print $1}' | head -n1 || true)"
PUBLIC_IP="$(curl -s --max-time 8 https://api.ipify.org || true)"
if [ -z "$RESOLVED" ]; then
    echo "ERROR: $DOMAIN does not resolve. Point it at $PUBLIC_IP and retry." >&2
    exit 1
fi
if [ -n "$PUBLIC_IP" ] && [ "$RESOLVED" != "$PUBLIC_IP" ]; then
    echo "WARNING: $DOMAIN resolves to $RESOLVED but this host's public IP is $PUBLIC_IP." >&2
    echo "         Let's Encrypt will fail until they match." >&2
fi

# --- Caddyfile --------------------------------------------------------------

log "preparing access log directory"
sudo mkdir -p /var/log/caddy
sudo chown caddy:caddy /var/log/caddy

log "writing /etc/caddy/Caddyfile"
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
$DOMAIN {
	encode zstd gzip

	log {
		output file /var/log/caddy/access.log {
			roll_size 5mb
			roll_keep 2
		}
	}

	redir /semantic /semantic/ 308
	handle_path /semantic/* {
		reverse_proxy $SEMANTIC_UPSTREAM
	}
	reverse_proxy $UPSTREAM

	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "strict-origin-when-cross-origin"
		X-Frame-Options "SAMEORIGIN"
		-Server
	}
}
EOF

log "validating config"
sudo caddy validate --config /etc/caddy/Caddyfile >/dev/null
# validate runs as root and can create the access log root-owned; take it back.
sudo chown -R caddy:caddy /var/log/caddy
log "config valid"

log "restarting caddy"
sudo systemctl enable --now caddy
sudo systemctl reload-or-restart caddy

# --- wait for the certificate ----------------------------------------------

log "waiting for HTTPS to answer (certificate issuance can take ~30s)"
for i in $(seq 1 30); do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$DOMAIN/" || true)"
    if [ "$code" != "000" ] && [ -n "$code" ]; then
        log "HTTPS responded with $code"
        break
    fi
    if [ "$i" -eq 30 ]; then
        echo "HTTPS did not come up. Check: sudo journalctl -u caddy -n 50" >&2
        exit 1
    fi
    sleep 5
done

log "certificate"
echo | openssl s_client -servername "$DOMAIN" -connect "$DOMAIN:443" 2>/dev/null \
    | openssl x509 -noout -subject -issuer -dates 2>/dev/null || true

log "done - https://$DOMAIN"

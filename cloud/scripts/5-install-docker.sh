#!/usr/bin/env bash
# Install Docker Engine and the compose plugin on the deployment VM.
#
# Idempotent: detects an existing install and does nothing.
# Run on the VM as the default user (ubuntu), which has passwordless sudo:
#
#   ssh -i ~/.ssh/oci_paperless ubuntu@<ip> 'bash -s' < 5-install-docker.sh
#
set -euo pipefail

log() { printf '==> %s\n' "$*"; }

if command -v docker >/dev/null 2>&1; then
    log "docker already installed: $(docker --version)"
else
    log "installing Docker Engine"
    curl -fsSL https://get.docker.com | sudo sh
    log "docker installed: $(docker --version)"
fi

log "enabling the docker service"
sudo systemctl enable --now docker

# The convenience script installs the compose plugin; make sure it is there.
if ! docker compose version >/dev/null 2>&1; then
    log "installing docker compose plugin"
    sudo apt-get update -qq
    sudo apt-get install -y docker-compose-plugin
fi
log "compose: $(docker compose version --short 2>/dev/null || docker compose version)"

# Allow the deploy user to run docker without sudo. Takes effect on next login.
if ! id -nG "$USER" | grep -qw docker; then
    log "adding $USER to the docker group"
    sudo usermod -aG docker "$USER"
    log "re-login (or use sudo) for the group change to apply"
fi

log "disk layout"
df -h / | tail -n 1

log "done"

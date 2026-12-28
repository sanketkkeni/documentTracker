#!/usr/bin/env bash
# Install the wake idle-stop script + systemd timer on the archive instance.
# Run as the deploy user (ubuntu) from wherever this folder was copied:
#   bash install-idle-stop.sh
# The timer checks Caddy's access log every minute and stops the instance after
# IDLE_SECONDS (default 300s) with no web traffic (and uptime > grace period).
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="/opt/wake-idle"
IDLE_SECONDS="${IDLE_SECONDS:-300}"
GRACE_SECONDS="${IDLE_GRACE_SECONDS:-420}"

log() { printf '==> %s\n' "$*"; }

log "installing python venv + oci sdk"
sudo apt-get update -qq
sudo apt-get install -y python3-venv python3-pip >/dev/null
sudo mkdir -p "$APP_DIR"
sudo cp "$SRC_DIR/wake-idle-stop.py" "$APP_DIR/wake-idle-stop.py"
# Rebuild the venv cleanly: an interrupted install leaves a broken oci package.
sudo rm -rf "$APP_DIR/venv"
sudo python3 -m venv "$APP_DIR/venv"
sudo "$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
sudo "$APP_DIR/venv/bin/pip" install --quiet oci
sudo "$APP_DIR/venv/bin/python" -c 'import oci; from oci.auth.signers import InstancePrincipalsSecurityTokenSigner'
sync

log "writing systemd service + timer"
sudo tee /etc/systemd/system/wake-idle-stop.service >/dev/null <<EOF
[Unit]
Description=Stop this OCI instance after ${IDLE_SECONDS}s without web traffic

[Service]
Type=oneshot
Environment=IDLE_SECONDS=${IDLE_SECONDS}
Environment=IDLE_GRACE_SECONDS=${GRACE_SECONDS}
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/wake-idle-stop.py
EOF

sudo tee /etc/systemd/system/wake-idle-stop.timer >/dev/null <<EOF
[Unit]
Description=Check for idle wake archive every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=15s
Unit=wake-idle-stop.service

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
# Write the unit files to disk before the timer can fire (a stop in the same
# second can otherwise lose them on an unclean shutdown).
sudo systemctl enable wake-idle-stop.timer
sync
sudo systemctl start wake-idle-stop.timer
sync
log "enabled wake-idle-stop.timer (IDLE_SECONDS=${IDLE_SECONDS}, GRACE=${GRACE_SECONDS})"

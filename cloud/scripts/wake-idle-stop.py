#!/usr/bin/env python3
"""Stop this OCI instance after IDLE_SECONDS with no web traffic.

Runs on the archive instance via systemd timer. Reads the Caddy access log
mtime; if it is older than IDLE_SECONDS and the instance has been up longer than
GRACE_SECONDS, sends an OCI STOP for itself using the instance principal (no
API keys). An OS-level shutdown would NOT stop billing, so the API call is
required.
"""

import json
import os
import time
import urllib.request
from pathlib import Path

import oci
from oci.auth.signers import InstancePrincipalsSecurityTokenSigner

LOG_PATH = Path(os.getenv("IDLE_LOG", "/var/log/caddy/access.log"))
IDLE_SECONDS = int(os.getenv("IDLE_SECONDS", "300"))
GRACE_SECONDS = int(os.getenv("IDLE_GRACE_SECONDS", "420"))
METADATA = "http://169.254.169.254/opc/v2/instance/"
FILE_LOG = Path(os.getenv("IDLE_LOG_FILE", "/var/log/wake-idle.log"))


def log(message: str) -> None:
    """Write to a durable file (journald can lose the last line on a stop)."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(FILE_LOG, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (stamp, message))
    except OSError:
        pass
    print(message)


def instance_ocid() -> str:
    req = urllib.request.Request(METADATA, headers={"Authorization": "Bearer Oracle"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())["id"]


def uptime_seconds() -> float:
    with open("/proc/uptime", "r", encoding="utf-8") as fh:
        return float(fh.read().split()[0])


def main() -> int:
    if uptime_seconds() < GRACE_SECONDS:
        return 0

    try:
        last = LOG_PATH.stat().st_mtime
    except OSError:
        last = 0.0

    if time.time() - last <= IDLE_SECONDS:
        return 0

    ocid = instance_ocid()
    signer = InstancePrincipalsSecurityTokenSigner()
    client = oci.core.ComputeClient({"region": signer.region}, signer=signer)
    instance = client.get_instance(ocid).data
    if instance.lifecycle_state == "RUNNING":
        log("idle-stop: stopping %s after %ds without traffic" % (ocid, IDLE_SECONDS))
        client.instance_action(ocid, "STOP")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

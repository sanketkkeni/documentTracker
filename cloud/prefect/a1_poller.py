"""Prefect flow that runs cloud/scripts/poll-a1-capacity.ps1 on a schedule."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

from prefect import flow, get_run_logger

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "poll-a1-capacity.ps1"
TIMEOUT_SECONDS = 600


def clean_env() -> dict:
    """Drop the uv venv's Python env so the OCI CLI uses its own interpreter.

    `uv run` prepends the venv Scripts directory to PATH and sets VIRTUAL_ENV;
    the `oci` launcher then picks up the wrong Python and fails with
    'AssertionError: SRE module mismatch'.
    """
    env = os.environ.copy()
    for key in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONIOENCODING"):
        env.pop(key, None)
    env["PATH"] = os.pathsep.join(
        part for part in env.get("PATH", "").split(os.pathsep) if ".venv" not in part.lower()
    )
    return env


def run_poller() -> dict:
    """Run the PowerShell poller and classify its last line for the UI."""
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SCRIPT),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        env=clean_env(),
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    lines = [line for line in output.splitlines() if line.strip()]
    last = lines[-1] if lines else ""

    if "LAUNCHED" in output:
        status = "launched"
    elif "already exists" in output:
        status = "exists"
    elif "no capacity" in output:
        status = "no-capacity"
    elif "rate limited" in output:
        status = "rate-limited"
    elif proc.returncode != 0:
        status = "failed"
    else:
        status = "ok"

    return {
        "status": status,
        "returncode": proc.returncode,
        "last_line": last,
        "output": output,
    }


LOCK_PATH = Path(tempfile.gettempdir()) / "paperless_a1_poller.lock"
LOCK_STALE_SECONDS = 180


def acquire_lock() -> bool:
    """Prevent overlapping OCI polls (avoids 429 bursts after a backlog)."""
    now = time.time()
    try:
        with open(LOCK_PATH, "x") as handle:
            handle.write(str(now))
        return True
    except FileExistsError:
        try:
            age = now - LOCK_PATH.stat().st_mtime
        except OSError:
            age = LOCK_STALE_SECONDS + 1
        if age <= LOCK_STALE_SECONDS:
            return False
        try:
            LOCK_PATH.unlink()
        except OSError:
            return False
        try:
            with open(LOCK_PATH, "x") as handle:
                handle.write(str(now))
            return True
        except FileExistsError:
            return False


def release_lock() -> None:
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


@flow(name="a1-capacity-poller", log_prints=True)
def poll_a1_capacity() -> dict:
    logger = get_run_logger()
    if not acquire_lock():
        logger.info("A1 poll: skipped - another poll is already running")
        return {"status": "skipped", "returncode": 0, "last_line": "locked", "output": ""}
    try:
        result = run_poller()
        logger.info(
            "A1 poll: status=%s returncode=%s | %s",
            result["status"],
            result["returncode"],
            result["last_line"],
        )
        return result
    finally:
        release_lock()


if __name__ == "__main__":
    poll_a1_capacity.serve(
        name="a1-capacity-every-10min",
        cron="*/10 * * * *",
        tags=["oci", "always-free"],
    )

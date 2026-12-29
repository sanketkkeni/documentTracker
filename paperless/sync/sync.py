"""CLI for the two-way paperless sync (local <-> cloud)."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

import requests

from sync_lib import Side, Sync

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

DEFAULT_LOCAL_URL = "http://localhost:8000"
DEFAULT_CLOUD_URL = "https://kenidocs.duckdns.org"
DEFAULT_STATE = ROOT / "paperless" / "sync-state.json"


def load_env_file(path: Path) -> dict:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def read_env_line(path: Path, key: str) -> str:
    values = load_env_file(path)
    return values.get(key, "")


def find_wake_url() -> str:
    """Read the wake URL from the gitignored cloud config comment."""
    config = ROOT / "cloud" / "scripts" / "00-config.ps1"
    if config.exists():
        for line in config.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = re.search(r"https://\S+\.apigateway\.[^\s'\"]+", line)
            if match:
                url = match.group(0).rstrip("/")
                return url if url.endswith("/wake") else url + "/wake/"
    return ""


def resolve_config(env_path: Path) -> dict:
    file_env = load_env_file(env_path)

    def value(key: str, default: str = "") -> str:
        return os.environ.get(key) or file_env.get(key) or default

    local_token = value("LOCAL_TOKEN")
    if not local_token:
        local_token = read_env_line(ROOT / "paperless" / ".env", "PAPERLESS_API_TOKEN")
    cloud_token = value("CLOUD_TOKEN")
    if not cloud_token:
        candidate = read_env_line(ROOT / "cloud" / ".env.cloud", "PAPERLESS_API_TOKEN")
        if candidate and "REPLACE" not in candidate:
            cloud_token = candidate
    wake_url = value("WAKE_URL") or find_wake_url()
    state = value("STATE_FILE")
    return {
        "local_url": value("LOCAL_URL", DEFAULT_LOCAL_URL),
        "local_token": local_token,
        "cloud_url": value("CLOUD_URL", DEFAULT_CLOUD_URL),
        "cloud_token": cloud_token,
        "wake_url": wake_url,
        "state": Path(state) if state else DEFAULT_STATE,
    }


def cloud_is_up(cloud_url: str) -> bool:
    try:
        resp = requests.get(cloud_url.rstrip("/") + "/accounts/login/", timeout=10)
        return resp.status_code < 500
    except requests.RequestException:
        return False


def wake_cloud(cloud_url: str, wake_url: str, timeout: int = 300, log=print) -> None:
    if cloud_is_up(cloud_url):
        return
    if not wake_url:
        log("cloud is unreachable and no wake URL is configured; continuing anyway")
        return
    log("cloud is unreachable; waking it via the wake URL ...")
    try:
        requests.get(wake_url, timeout=60)
    except requests.RequestException as exc:
        log(f"wake request failed: {exc}")
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        if cloud_is_up(cloud_url):
            log("cloud is up")
            return
    raise SystemExit("cloud did not respond after the wake request")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    parser.add_argument(
        "--delete",
        action="store_true",
        help="propagate deletions (moves the document to the other side's trash)",
    )
    directions = parser.add_mutually_exclusive_group()
    directions.add_argument("--push", action="store_true", help="local -> cloud only")
    directions.add_argument("--pull", action="store_true", help="cloud -> local only")
    parser.add_argument("--no-settings", action="store_true", help="skip cloud -> local settings sync")
    parser.add_argument("--no-wake", action="store_true", help="do not wake the cloud VM first")
    parser.add_argument("--env", default=str(HERE / ".env"), help="env file (default: paperless/sync/.env)")
    parser.add_argument("--state", default=None, help="state file (default: paperless/sync-state.json)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    cfg = resolve_config(Path(args.env))
    if not cfg["local_token"] or not cfg["cloud_token"]:
        print(
            "missing API token(s). Put LOCAL_TOKEN / CLOUD_TOKEN in paperless/sync/.env "
            "(see .env.example).",
            file=sys.stderr,
        )
        return 2
    if not args.no_wake:
        wake_cloud(cfg["cloud_url"], cfg["wake_url"])
    targets = ("cloud",) if args.push else ("local",) if args.pull else ("local", "cloud")
    local = Side("local", cfg["local_url"], cfg["local_token"])
    cloud = Side("cloud", cfg["cloud_url"], cfg["cloud_token"])
    state_path = Path(args.state) if args.state else cfg["state"]
    sync = Sync(
        local,
        cloud,
        state_path,
        targets=targets,
        allow_delete=args.delete,
        dry_run=args.dry_run,
        log=print,
    )
    result = sync.run(do_settings=not args.no_settings)
    counts = result["counts"]
    mode = "dry-run" if result["dry_run"] else "done"
    print(
        f"{mode}: create={counts['create']} update={counts['update']} "
        f"delete={counts['delete']} warnings={len(result['warnings'])}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

# On-demand paid + serverless wake (chosen approach)

**Status: implemented (2026-12-28).** Chosen over the Always Free A1 (capacity
never opened up). Measured cost: $0.042/hour while running -> ~$0.02-0.03/month
at 2-3 sessions x ~10 min; helper is $0. See `docs/costs.md`.

## Why

Family members use the app very occasionally (2-3 sessions/month, ~10 min each,
1-2 users). A 24/7 paid instance is ~$15-18/month for almost nothing. Starting
the paid instance only when needed, then stopping it, costs only the minutes it
actually runs.

## Facts / decisions

- Usage: 2-3 sessions/month, ~10 min each.
- Paid compute on-demand: A1 `$0.01/OCPU-hr + $0.0015/GB-hr` (1 OCPU / 6 GB =
  `$0.019/hr`); E5.Flex ~`$0.022-0.024/hr`. 30 min/month -> a few cents.
- Boot volume (50 GB) stays within the 200 GB Always Free allowance -> free.
- **Reserved public IP** (free while attached) replaces the old ephemeral-IP +
  DuckDNS-on-boot idea - the IP stays stable across stop/start.
- **`VM.Standard.E2.1.Micro` is not offered in us-chicago-1** (only A1.Flex is an
  Always Free shape here) - so the wake helper is an **OCI Function**, not a VM.
- After the trial, keeping *any* paid compute requires upgrading to Pay-As-You-Go
  (irreversible). Within Always Free limits costs stay ~$0.

## Implemented so far

- Prefect A1 poller stopped (`cloud\prefect\stop-prefect.ps1`).
- `cloud/scripts/instance-on.ps1` - start instance, wait RUNNING + site 200.
- `cloud/scripts/instance-off.ps1` - stop instance.
- `cloud/functions/wake-helper/` - OCI Function (Python FDK, resource principal)
  serving a mobile-friendly Status / Start / Stop page, with the deploy runbook
  in its `README.md`.
- **Wake helper DEPLOYED (v0.0.6)**: image `ord.ocir.io/axs8s1gfcz9h/wake-helper:0.0.6`
  in OCIR; Fn app/function, dynamic group + policy, public API Gateway route
  `/wake/` all active and tested. Behaviour (every request needs
  `?token=<WAKE_TOKEN>`; no/wrong token -> `403` and nothing starts; fail closed
  when unset):
  - instance RUNNING and site answering -> 302 straight to `https://kenidocs.duckdns.org/`;
  - instance STOPPED -> **auto-starts** the instance and shows an auto-refreshing
    loading page (spinner, no Start button needed); redirects once Paperless
    actually answers;
  - `?manage=1&token=...` -> manual control page (Stop button) while running;
    `?action=start|stop` also require the token.
  - Family bookmark: `$WakeUrl?token=$WakeToken` (manage adds `&manage=1`).
  - Wake URL + OCIDs + `$WakeToken` are recorded in the gitignored
    `cloud/scripts/00-config.ps1` and **not** in tracked files.
  - Note: `PYTHONPATH=/python` is required in the image so `/python/bin/fdk`
    can import `fdk`.
- **Reserved public IP**: `170.9.228.255`, assigned to the instance (stable
  across stop/start); DuckDNS updated to it; old ephemeral IP deleted.
- **Idle auto-stop**: Caddy access log (`/var/log/caddy/access.log`) + systemd
  timer (`wake-idle-stop.timer`, every minute) + `wake-idle-stop.py` (instance
  principal, dynamic group `paperless-vm-selfstop` / policy
  `wake-idle-stop-policy`). Stops after 300s idle once uptime > 420s.
  Installer: `cloud/scripts/install-idle-stop.sh`. Tested: auto-stopped, then
  started again via wake URL on the same IP.

## Remaining / optional

1. ~~Upgrade the OCI tenancy to Pay-As-You-Go~~ - **done 2026-12-28**
   (subscription payment-model PAYG; Budget `Budget` $5/month, 50% alert email).
2. Optionally add a shared secret/token to the wake URL (it is currently open
   to anyone who knows it - start/stop only, no data access).
3. Optional: cost-aware hard limit (wake-helper/idle-stop check the Usage API
   and refuse/stop at a monthly amount) - not built; keeping budget email only
   for now.
4. Real phone test of the wake URL (Android + PC).

## Accepted trade-offs

- OCR/indexing/semantic-search only run while the instance is up; scheduled tasks
  (trash empty, index optimize, email fetch) don't run in the background.
- A stopped instance is unreachable until the wake URL is opened (it
  auto-starts) or a start script runs.

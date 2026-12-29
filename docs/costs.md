# Ongoing costs (cloud archive)

The cloud archive runs **on demand** on a Pay-As-You-Go (PAYG) OCI tenancy: the
VM sleeps when nobody is using it and is woken by a serverless OCI Function
when someone opens the wake URL. This page records what has been measured and
what to expect.

## TL;DR

| Item | Cost |
|---|---|
| Typical month (2-3 sessions x ~10 min) | **~$0.02 - $0.03** |
| One hour of E5 runtime | **$0.042** (measured) |
| $1 buys | ~24 hours of VM runtime |
| $5 monthly budget (alert only) | ~119 hours of runtime |
| Wake helper, boot volume, reserved IP, DuckDNS, TLS | $0 |
| Left running 24/7 (don't) | ~$30/month |

## Measured rate (December 2026, Usage API)

Before the switch the E5 instance ran 24/7 on the 30-day trial. Usage API for
2026-12-01 .. 2026-12-27:

| Service / SKU | Amount (USD) |
|---|---|
| Compute - Standard E5 (OCPU) | $10.09 |
| Compute - Standard E5 - Memory | $4.03 |
| Block Storage - "Block Volume - Free" | $0.00 |
| Virtual Cloud Network / Telemetry | $0.00 |
| Functions / API Gateway | (no line items) |
| **Total** | **$14.12** (~$0.042/hr, ~$1.01/day) |

Hourly rows confirmed **$0.042 per running hour** for `VM.Standard.E5.Flex`
(1 OCPU / 6 GB).

## What bills and what does not

Bills only while the E5 instance is **RUNNING**:

- Compute: `VM.Standard.E5.Flex`, 1 OCPU + 6 GB -> ~$0.042/hr. The ~1-2 minute
  boot counts as running time.

Zero cost at this scale:

- The 50 GB boot volume counts toward the 200 GB Always Free block-storage
  pool ("Block Volume - Free" in usage).
- Reserved public IP: free while attached (kept stable across stop/start, so
  DuckDNS never needs updating).
- OCI Functions + API Gateway: our request volume has produced no cost line
  items (a few requests per visit).
- DuckDNS, Let's Encrypt, Caddy, OCI Budgets: free.

## How the cost is kept low

1. **Sleep** - `wake-idle-stop` (systemd timer, every minute) reads Caddy's
   access log; if no HTTP request reached the site for 5 minutes (and uptime >
   7 minutes) it calls the OCI API `instance_action STOP` using the instance
   principal. An OS shutdown does NOT stop billing - the API call is required.
2. **Wake** - opening the wake URL calls the OCI Function (`wake-helper`). If
   the instance is STOPPED, the function starts it and returns an auto-refreshing
   loading page; once Paperless answers it redirects (302) to the site. If the
   instance is RUNNING, it redirects immediately. Every wake request (including
   the bare visit) requires the shared `WAKE_TOKEN` (`?token=...`) and fails
   closed when it is unset, so an unknown visitor cannot wake the instance.
3. **Fixed address** - the reserved public IP stays attached through stop/start,
   so `kenidocs.duckdns.org` is correct without updates.

## Budget guard

- OCI Budget `Budget` targets the whole tenancy, **$5/month**, one alert rule:
  **actual spend >= 50%** ($2.50) -> email to the owner.
- Budget alerts are evaluated **every 24 hours** (not real time) and are email
  only: they never stop or cap spending. There is no native hard dollar cap in
  OCI. See `gotchas/cost.md`.
- A budget created mid-month includes spend already accrued that month, so the
  first calendar month shows an over-budget number (December 2026: $14.33
  including the trial's 24/7 hours); it resets on the 1st.
- Optional (not built): a cost-aware wake/idle-stop that reads the Usage API and
  refuses to start / stops the instance at a set monthly total.

## Checking the actual bill

- Console: **Billing & Cost Management -> Cost Analysis** (filter by service).
- CLI: `usage-api usage-summary request-summarized-usages` with
  `--granularity HOURLY|DAILY|MONTHLY`, `--query-type COST`; dates must be UTC
  midnight (HOURLY: exact hours). Data lags by roughly 1-2 hours.
- The budget object also shows `actual-spend`, `forecasted-spend`,
  `time-spend-computed` (last evaluation).

## Levers if it ever grows

- 24/7 E5 (1 OCPU / 6 GB): ~$30/month (~$1.01/day).
- Extra block storage beyond 200 GB: ~$0.0255/GB-month.
- Outbound data transfer: 10 TB/month free.
- Always Free A1 (2 OCPU / 12 GB) is still $0 but capacity in `us-chicago-1`
  never opened; see `always-free.md`.

## FAQ: inactivity and reclamation

- **Is the instance deleted after N days without access?** No. OCI does not
  reclaim resources for inactivity on Pay-As-You-Go; the Always Free "idle
  compute reclamation" rule (7 days of low CPU/network -> Oracle may reclaim)
  applies to Always Free compute shapes (A1 / E2 micro), not the paid
  `VM.Standard.E5.Flex`.
- **What does happen after no access?** The idle auto-stop puts the instance in
  STOPPED about 5 minutes after the last HTTP request (7-minute grace). Data,
  boot volume and the reserved IP remain; opening the wake URL starts it again.
- **TLS / DNS:** Caddy renews the Let's Encrypt certificate while running (and
  re-issues on the next start if it expired while asleep). The DuckDNS record
  does not expire from inactivity.
- **Gone for good only if** someone runs `cloud/scripts/9-teardown.ps1`.

## See also

- `../todo/on-demand-paid-fallback.md` - decisions and wake helper design
- `always-free.md` - Always Free limits
- `../gotchas/cost.md` - cost traps
- `../cloud/functions/wake-helper/README.md` - wake helper deploy
- `../cloud/scripts/wake-idle-stop.py`, `install-idle-stop.sh` - idle stop

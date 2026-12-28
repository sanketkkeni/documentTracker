# Prefect - A1 Always Free poller UI

Prefect 3 (self-hosted, OSS) runs `cloud/scripts/poll-a1-capacity.ps1` every
10 minutes and shows each run in a local web UI.

## One-time setup

```powershell
cd cloud\prefect
uv sync
```

## Start

```powershell
.\start-prefect.ps1
```

- UI: http://127.0.0.1:4200
  - Deployments -> `a1-capacity-poller` / `a1-capacity-every-10min`
  - Flow Runs -> each run's status and stdout (`launched`, `no-capacity`, `exists`, ...)
- Logs: `prefect-server.*.log`, `prefect-serve.*.log` in this folder

## Trigger a run now

```powershell
$env:PREFECT_API_URL = 'http://127.0.0.1:4200/api'
uv run prefect deployment run "a1-capacity-poller/a1-capacity-every-10min"
```

## View runs from the CLI

```powershell
$env:PREFECT_API_URL = 'http://127.0.0.1:4200/api'
uv run prefect flow-run ls
```

## Stop

```powershell
.\stop-prefect.ps1
```

## What the flow does

`a1_poller.py` runs `powershell.exe -File ..\scripts\poll-a1-capacity.ps1`,
classifies the result (`launched` = A1 acquired, `no-capacity` = all ADs full,
`exists` = instance already running, `rate-limited`), logs it and returns it.
The flow is a normal Completed run for `no-capacity` - that is expected; look
for `launched` or check the run log.

## Note

- This replaces the `paperless-a1-poller` Windows Scheduled Task while you use
  Prefect; keep only one of them running to avoid overlapping launches.
- The Prefect server + serve processes must stay running for the schedule to
  fire; restart with `start-prefect.ps1` after a reboot.
- The poller unlocks OCI through the DPAPI passphrase, so it must run as your
  Windows user (Prefect runs natively here).

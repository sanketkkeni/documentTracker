# Wake helper (OCI Function)

A tiny OCI Function that shows the archive status and starts/stops the main
`paperless` instance. No VM and no API keys: the function authenticates with its
resource principal. The page is mobile-friendly (Android + PC).

- `func.py` — the function (returns HTML on GET; auto-wakes, plus admin
  controls `?manage=1` / `?action=start|stop` gated by `WAKE_TOKEN`)
- `func.yaml` — Fn deployment manifest
- `requirements.txt` — Python FDK + OCI SDK

Costs: OCI Functions and API Gateway are within the Always Free allowances at
this usage; the only real cost stays the archive instance's compute (~$0.05/mo
on-demand).

## Prerequisites

- Docker (installed)
- OCI CLI authenticated (`cloud/scripts/oci-auth.ps1` / `~/.oci/config`)
- Fn Project CLI (not installed yet) — download `fn.exe` from
  https://github.com/fnproject/fn/releases and put it on PATH
- OCIR namespace: `<namespace>` (currently `axs8s1gfcz9h`)
- An OCI auth token:
  `oci iam auth-token create --user-id <your-user-ocid> --description wake-fn`
  (or use `fn login` with the token)

## 1. Fn context (one-time)

```powershell
fn create context us-chicago-1 --provider oracle-ip
fn use context us-chicago-1
fn update context oracle.compartment-id <compartment-ocid>
fn update context api-url https://functions.us-chicago-1.oci.oraclecloud.com
fn update context registry us-chicago-1.ocir.io/axs8s1gfcz9h
fn update context oracle.profile DEFAULT
fn login   # docker login to OCIR; user = axs8s1gfcz9h/<oci-username>, pass = auth token
```

## 2. Create the Fn application

```powershell
fn create app wake-helper --annotation oracle.com/oci/subnetIds='["<subnet-ocid>"]'
```

## 3. Deploy the function

From this folder (`cloud/functions/wake-helper/`):

```powershell
fn deploy --app wake-helper
```

Then set its environment variables (do NOT put the OCID or token in code):

```powershell
fn config function wake-helper wake-helper ARCHIVE_INSTANCE_OCID <archive-instance-ocid>
fn config function wake-helper wake-helper HEALTH_URL https://kenidocs.duckdns.org/
fn config function wake-helper wake-helper WAKE_TOKEN <40-char-random-token>
```

`WAKE_TOKEN` is required on every request (`?token=...`) - the bare wake visit
can start the instance, so it is gated too. Leave it unset and every request
returns `403` (fail closed). The family bookmark is the wake URL with
`?token=<WAKE_TOKEN>` appended (the manage link adds `&manage=1`).

Generate one with:

```powershell
-join ((48..57)+(65..90)+(97..122) | Get-Random -Count 40 | %{[char]$_})
```

When updating env with the OCI CLI instead of Fn, `--config` replaces the whole
function config map, so include the existing keys too:

```powershell
oci fn function update container-function --function-id <function-ocid> --force `
  --config '{"ARCHIVE_INSTANCE_OCID":"<archive-instance-ocid>","HEALTH_URL":"https://kenidocs.duckdns.org/","WAKE_TOKEN":"<token>"}'
```

## 4. IAM: let the function start/stop the archive

Dynamic group (compartment-level, matches the function):

```
ALL {resource.type = 'fnfunc', resource.compartment.id = '<compartment-ocid>'}
```

Policy (start/stop uses `use instance-family`):

```
allow dynamic-group wake-fn-dg to use instance-family in compartment paperless
```

## 5. API Gateway (public HTTPS URL)

1. Create an API Gateway in the same compartment/subnet; wait for it to become
   Active. Note its hostname (e.g.
   `xxxxx.apigateway.us-chicago-1.oci.customer-oci.com`).
2. Create a deployment `wake-helper` with a route `/` (GET) -> backend type
   `ORACLE_FUNCTIONS` pointing at the function OCID.
3. Let the gateway invoke the function (policy):

```
allow any-user to use functions-family in compartment paperless
where all {request.principal.type = 'ApiGateway', request.resource.compartment.id = '<compartment-ocid>'}
```

4. The wake URL is:
   `https://<api-gateway-hostname>/<deployment-path>` (e.g. `/wake-helper`).

### URL note

DuckDNS only supports A records (an IP), but API Gateway is hostname-based, so
we can't point `wake.kenidocs.duckdns.org` at it directly. Share the API Gateway
URL instead (works from Android + PC, HTTPS). If a friendlier name is wanted
later, front the gateway with a free CDN/custom-domain service that supports
CNAME.

## How it behaves

- `GET /?token=<WAKE_TOKEN>` — auto-wake. Any request without a valid token is
  `403` and does not start the instance:
  - instance **RUNNING** and the site answering → `302` straight to
    `https://kenidocs.duckdns.org/` (Paperless).
  - instance **STOPPED** → the function calls `instance_action START` itself
    and returns a mobile-friendly **loading page** (spinner + 5 s meta refresh)
    with no button to press. Boot takes ~1–2 min, the page refreshes through it.
  - instance **STARTING/PROVISIONING** or RUNNING but services still booting
    (the function health-checks `HEALTH_URL` with a short TLS liveness check)
    → same auto-refreshing loading page.
- `?manage=1&token=<WAKE_TOKEN>` — the manual control page (status, Open
  archive, Stop archive while running, Start archive while stopped). Not linked
  from the auto-wake flow; kept for admin use. Without a valid `token` it
  returns `403`.
- `?action=start` / `?action=stop` (also require `&token=<WAKE_TOKEN>`) — manual
  start / stop, used by the manage page. Stop redirects to the manage page, not
  the bare wake URL (which would immediately auto-start the instance again).
- `Cache-Control: no-store` on all pages so a phone doesn't cache the loading
  page.
- Env: `ARCHIVE_INSTANCE_OCID`, `HEALTH_URL`, `WAKE_TOKEN` (admin controls;
  unset = disabled), optional `REFRESH_SECONDS` (default `5`).

## Security

- Every request (`GET /`, `?manage=1`, `?action=start|stop`) requires the shared
  `WAKE_TOKEN`, compared in constant time (`hmac.compare_digest`). An unset
  token fails closed (`403`), so an unknown visitor with the wake URL cannot
  start, stop or manage the instance.
- The family bookmark is the wake URL with `?token=<WAKE_TOKEN>` appended; the
  manage page uses `?manage=1&token=<WAKE_TOKEN>`.
- The token travels in the query string, so it can appear in browser history
  and proxy/access logs. Treat any tokenized URL as a secret; it is documented
  only in the gitignored `cloud/scripts/00-config.ps1`.

### Deploying an updated image (what actually works)

The OCI CLI is the path used here (not Fn CLI). From the OCI CLI with the
`oci` binary at `$env:USERPROFILE\bin\oci.exe`:

1. Build in this folder: `docker build -t ord.ocir.io/axs8s1gfcz9h/wake-helper:<tag> .`
2. Login to OCIR with an API-key bearer token (authorization-token logins fail
   with 401 here; a 20-char token is not enough):
   `oci raw-request --http-method GET --target-uri https://ord.ocir.io/20180419/docker/token`
   → `docker login ord.ocir.io -u BEARER_TOKEN --password-stdin`, then
   `docker push ord.ocir.io/axs8s1gfcz9h/wake-helper:<tag>`.
3. Update the function (note the `container-function` subcommand and `--force`):
   `oci fn function update container-function --function-id <function-ocid> --image ord.ocir.io/axs8s1gfcz9h/wake-helper:<tag> --force`
   and poll `oci fn function get --function-id <function-ocid>` until
   lifecycle-state `ACTIVE`.

## Notes

- The archive instance's boot volume is within the Always Free 200 GB and its
  reserved IP is free while attached, so only the minutes it runs are billed.
- A stopped instance has no listening ports, so `https://kenidocs.duckdns.org`
  is unreachable until the wake URL is opened (which starts it automatically
  now) or someone runs the start script.
- Quick status checks (full details in `../../README.md`):
  - `scripts/instance-status.ps1` (from `cloud/scripts/`) - OCI lifecycle state
    + site HTTP status; add `-Watch` to poll.
  - `curl.exe -s -o NUL -w "%{http_code}" --max-time 5 https://kenidocs.duckdns.org/accounts/login/`
    -> `200` running + ready, `502` VM up/stack booting, `000`/timeout stopped.
  - The wake URL itself: `302` -> site (running + ready), `200` -> loading/Start
    page (stopped or booting). Not passive - opening the wake URL when the VM is
    stopped starts it.

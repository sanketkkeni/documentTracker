"""OCI Function: wake the archive automatically and land the visitor on paperless.

Every request needs the shared WAKE_TOKEN (?token=...) because the bare wake
visit can start the instance. Use the tokenized link:
  .../wake/?token=<WAKE_TOKEN>            wake / open the archive
  .../wake/?manage=1&token=<WAKE_TOKEN>   manual control page
  ?action=start|stop&token=<WAKE_TOKEN>   manual start / stop

GET / behaves like the archive's front door:
  * instance RUNNING and the site answering -> 302 to HEALTH_URL (paperless)
  * instance STOPPED -> starts it and serves an auto-refreshing loading page
  * instance starting / services still booting -> auto-refreshing loading page

Uses the function's resource principal, so no API keys are stored. Required env:
  ARCHIVE_INSTANCE_OCID  OCID of the main archive instance
  HEALTH_URL             app URL (default https://kenidocs.duckdns.org/)
  WAKE_TOKEN             shared secret required on every request;
                         unset = all requests disabled (fail closed, 403)
"""

import hmac
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

import oci
from fdk import response

INSTANCE_OCID = os.environ["ARCHIVE_INSTANCE_OCID"]
HEALTH_URL = os.environ.get("HEALTH_URL", "https://kenidocs.duckdns.org/")
REFRESH_SECONDS = int(os.environ.get("REFRESH_SECONDS", "5"))

# Shared secret required on every request (the bare wake visit can start the
# instance). Unset means all requests are denied (fail closed, 403).
WAKE_TOKEN = os.environ.get("WAKE_TOKEN", "").strip()

# Liveness only - the response body is never trusted or parsed.
_SSL = ssl._create_unverified_context()


def compute():
    signer = oci.auth.signers.get_resource_principals_signer()
    return oci.core.ComputeClient({}, signer=signer)


def state_name():
    return compute().get_instance(INSTANCE_OCID).data.lifecycle_state


def start_instance():
    try:
        compute().instance_action(INSTANCE_OCID, "START")
    except oci.exceptions.ServiceError:
        # A concurrent request may already have started it - harmless.
        pass


def site_ready(timeout=6):
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout, context=_SSL) as resp:
            return 200 <= resp.status < 400
    except urllib.error.HTTPError as exc:
        return 200 <= exc.code < 400
    except Exception:
        return False


def authorized(presented):
    """True only when the shared WAKE_TOKEN is configured and matches."""
    if not WAKE_TOKEN:
        return False
    return hmac.compare_digest(presented or "", WAKE_TOKEN)


def wake_href():
    return "?token=" + urllib.parse.quote(WAKE_TOKEN, safe="")


def control_href(action):
    token = urllib.parse.quote(WAKE_TOKEN, safe="")
    return "?action=" + action + "&token=" + token


def manage_href():
    token = urllib.parse.quote(WAKE_TOKEN, safe="")
    return "?manage=1&token=" + token


def forbidden(ctx):
    return response.Response(
        ctx,
        status_code=403,
        response_data="Forbidden: this link requires a valid token.",
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Cache-Control": "no-store",
        },
    )


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Paperless archive</title>
{refresh}
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 24rem; margin: 3rem auto;
         padding: 0 1rem; text-align: center; }}
  h1 {{ font-size: 1.3rem; }}
  .state {{ margin: 1rem 0; font-size: 1.1rem; color: #555; }}
  a.btn {{ display: block; margin: .6rem 0; padding: .9rem; border-radius: 10px;
          text-decoration: none; font-weight: 600; }}
  .start {{ background: #15803d; color: #fff; }}
  .stop {{ background: #b91c1c; color: #fff; }}
  .open {{ background: #2563eb; color: #fff; }}
  .muted {{ color: #777; font-size: .85rem; }}
</style>
</head>
<body>
  <h1>Paperless archive</h1>
  <p class="state">Status: {state}</p>
  {body}
  <p class="muted">Start to wake it, Stop when done.</p>
</body>
</html>
"""

LOADING = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Starting paperless</title>
<meta http-equiv="refresh" content="{refresh}" />
<style>
  body { font-family: system-ui, sans-serif; max-width: 24rem; margin: 3rem auto;
         padding: 0 1rem; text-align: center; color: #111; }
  h1 { font-size: 1.25rem; }
  .spinner { width: 44px; height: 44px; margin: 1.4rem auto; border: 4px solid #e5e7eb;
             border-top-color: #2563eb; border-radius: 50%; animation: spin 1s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .muted { color: #777; font-size: .85rem; }
</style>
</head>
<body>
  <h1>Waking up your document archive</h1>
  <div class="spinner" aria-hidden="true"></div>
  <p>{message}</p>
  <p class="muted">This page refreshes automatically &mdash; it usually takes 1&ndash;2 minutes.</p>
</body>
</html>
"""


def loading_page(ctx, message):
    return response.Response(
        ctx,
        response_data=LOADING.replace("{refresh}", str(REFRESH_SECONDS)).replace("{message}", message),
        headers={"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"},
    )


def redirect(ctx, location):
    return response.Response(
        ctx,
        status_code=302,
        headers={"Location": location, "Cache-Control": "no-store"},
    )


def handler(ctx, data=None):
    parsed = urllib.parse.urlparse(ctx.RequestURL())
    query = urllib.parse.parse_qs(parsed.query)
    action = query.get("action", [None])[0]
    manage = query.get("manage", [None])[0]
    token = query.get("token", [None])[0]

    # Every request needs the shared token: the bare wake visit can start the
    # instance, and the admin actions can stop it or expose controls. Unset
    # WAKE_TOKEN fails closed (403).
    if not authorized(token):
        return forbidden(ctx)

    if action == "stop":
        compute().instance_action(INSTANCE_OCID, "STOP")
        # Land on the manage page, not the bare wake URL: the bare URL
        # auto-starts a stopped instance and would undo the stop.
        return redirect(ctx, manage_href())

    if action == "start":
        start_instance()
        # Back to the wake flow, which waits and then redirects to Paperless.
        return redirect(ctx, parsed.path + wake_href())

    state = state_name()

    if manage:
        refresh = ""
        if state in ("STARTING", "PROVISIONING", "STOPPING"):
            refresh = '<meta http-equiv="refresh" content="10" />'
        if state == "RUNNING":
            body = '<a class="btn open" href="' + HEALTH_URL + '">Open archive</a>'
            body += '<a class="btn stop" href="' + control_href("stop") + '">Stop archive</a>'
        elif state in ("STARTING", "PROVISIONING", "STOPPING"):
            body = "<p>Transitioning&#8230;</p>"
        else:
            body = '<a class="btn start" href="' + control_href("start") + '">Start archive</a>'
        return response.Response(
            ctx,
            response_data=PAGE.format(state=state, body=body, refresh=refresh),
            headers={"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"},
        )

    if state == "RUNNING":
        if site_ready():
            return redirect(ctx, HEALTH_URL)
        return loading_page(ctx, "The server is up, loading Paperless...")

    if state == "STOPPED":
        start_instance()
        return loading_page(ctx, "Starting the server...")

    if state == "STOPPING":
        return loading_page(ctx, "Waiting for the previous session to shut down...")

    return loading_page(ctx, "Starting the server...")

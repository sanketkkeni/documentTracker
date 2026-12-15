import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
ENV = "/opt/paperless/.env"


def token():
    for line in open(ENV, encoding="utf-8"):
        if line.startswith("PAPERLESS_API_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("PAPERLESS_API_TOKEN not found in .env")


TOK = token()
HDRS = {"Authorization": f"Token {TOK}", "Content-Type": "application/json"}


def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=HDRS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode()
            return r.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def ensure_tag(name):
    status, data = call("GET", "/api/tags/?page_size=200")
    if status != 200:
        raise SystemExit(f"listing tags failed: {status} {data}")
    for t in data["results"]:
        if t["name"] == name:
            return t["id"], False
    status, created = call("POST", "/api/tags/", {"name": name})
    if status != 201:
        raise SystemExit(f"creating tag {name} failed: {status} {created}")
    return created["id"], True


trigger_id, made_trigger = ensure_tag("ocr-title")
done_id, made_done = ensure_tag("ocr-title-done")
print(f"tag ocr-title id={trigger_id} ({'created' if made_trigger else 'exists'})")
print(f"tag ocr-title-done id={done_id} ({'created' if made_done else 'exists'})")

NAME = "Auto OCR + Title"
status, wf = call("GET", "/api/workflows/?page_size=100")
if status != 200:
    raise SystemExit(f"listing workflows failed: {status} {wf}")

existing = [w for w in wf["results"] if w["name"] == NAME]
if existing:
    print(f"workflow '{NAME}' already exists id={existing[0]['id']}")
    sys.exit(0)

payload = {
    "name": NAME,
    "order": 0,
    "enabled": True,
    "triggers": [
        {
            "type": 2,          # Document Added
            "sources": [1, 2, 4],  # Consume Folder, Api Upload, Web UI
        }
    ],
    "actions": [
        {
            "type": 1,          # Assignment
            "assign_tags": [trigger_id],
        }
    ],
}

status, created = call("POST", "/api/workflows/", payload)
if status != 201:
    raise SystemExit(f"creating workflow failed: {status} {created}")

# These ids are paperless-ngx-version-specific. Verify what came back instead of
# trusting that the constants still mean what they meant when written.
triggers = created.get("triggers") or []
actions = created.get("actions") or []
trigger = triggers[0] if triggers else {}
assign = next((a for a in actions if a.get("assign_tags")), {})
if trigger.get("type") != 2 or sorted(trigger.get("sources") or []) != [1, 2, 4]:
    raise SystemExit(
        "workflow trigger mismatch - trigger type/sources constants may have "
        f"changed: {trigger!r}"
    )
if assign.get("assign_tags") != [trigger_id]:
    raise SystemExit(
        "workflow action did not assign the trigger tag - action constants may "
        f"have changed: {actions!r}"
    )

print(f"workflow created id={created['id']}")
print("triggers:", json.dumps(created.get("triggers")))
print("actions :", json.dumps(created.get("actions")))

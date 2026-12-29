"""Two-way document sync between two paperless-ngx instances over the REST API.

The local stack and the cloud stack are matched by the SHA-256 checksum of each
document's original file (the same value paperless stores in ``Document.checksum``
and can filter on with ``checksum__iexact``).

Rules:
  * new documents are created on the other side (original file uploaded, content
    patched back; target native workflows are disabled during the upload so
    paperless-gpt does NOT run OCR again);
  * changed metadata is last-write-wins by the document ``modified`` timestamp;
  * deletions propagate to the other side's trash (``--delete`` required);
  * missing owners are created by username (no password); labels are created by
    name; cloud is the golden source for settings (config, workflows).

See README.md.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

DOC_FIELDS = ",".join(
    [
        "id",
        "title",
        "content",
        "created",
        "modified",
        "added",
        "owner",
        "correspondent",
        "document_type",
        "storage_path",
        "tags",
        "custom_fields",
        "archive_serial_number",
        "original_file_name",
        "root_document",
    ]
)

LABEL_PATHS = {
    "tags": "/api/tags/",
    "correspondents": "/api/correspondents/",
    "document_types": "/api/document_types/",
    "storage_paths": "/api/storage_paths/",
    "custom_fields": "/api/custom_fields/",
}

# ApplicationConfiguration fields never mirrored from cloud to local:
# - id: row pk; externally_configured_variables: env-derived, read-only
# - *_api_key: obfuscated secrets, not comparable/mirrorable
# - app_logo: file upload handled separately (not cloned by the API sync)
CONFIG_SKIP = {
    "id",
    "externally_configured_variables",
    "llm_api_key",
    "remote_ocr_api_key",
    "llm_embedding_api_key",
    "app_logo",
}

SIDES = ("local", "cloud")


class ApiError(RuntimeError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class Side:
    """Minimal paperless-ngx REST client for one instance."""

    def __init__(self, name: str, base_url: str, token: str, session=None):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": f"Token {token}"})

    def url(self, path: str) -> str:
        return self.base_url + path

    def request(self, method: str, path: str, **kwargs):
        timeout = kwargs.pop("timeout", 120)
        resp = self.session.request(method, self.url(path), timeout=timeout, **kwargs)
        if resp.status_code >= 400:
            raise ApiError(
                f"{self.name} {method} {path} -> {resp.status_code}: {resp.text[:400]}"
            )
        return resp

    def get_json(self, path: str, params=None):
        return self.request("GET", path, params=params).json()

    def post_json(self, path: str, payload):
        resp = self.request("POST", path, json=payload)
        return resp.json() if resp.content else {}

    def patch_json(self, path: str, payload):
        resp = self.request("PATCH", path, json=payload)
        return resp.json() if resp.content else {}

    def list_all(self, path: str, params=None):
        out: list = []
        page = 1
        while True:
            query = dict(params or {})
            query["page"] = page
            query.setdefault("page_size", 100)
            data = self.get_json(path, params=query)
            if isinstance(data, list):
                return data
            out.extend(data.get("results") or [])
            if not data.get("next"):
                break
            page += 1
        return out

    # ---- snapshots ----
    def docs(self):
        return [
            d
            for d in self.list_all("/api/documents/", {"fields": DOC_FIELDS})
            if d.get("root_document") is None
        ]

    def users(self):
        return self.list_all("/api/users/")

    def labels(self, kind: str):
        return self.list_all(LABEL_PATHS[kind])

    def workflows(self):
        return self.list_all("/api/workflows/")

    def saved_views(self):
        return self.list_all("/api/saved_views/")

    def config(self):
        data = self.get_json("/api/config/")
        if isinstance(data, list):
            return data[0] if data else None
        return data

    # ---- document actions ----
    def download_original(self, doc_id: int) -> bytes:
        resp = self.request(
            "GET",
            f"/api/documents/{doc_id}/download/",
            params={"original": "true"},
            timeout=600,
        )
        return resp.content

    def find_checksum(self, sha: str) -> list[int]:
        data = self.get_json(
            "/api/documents/",
            params={"checksum__iexact": sha, "fields": "id,modified"},
        )
        return [d["id"] for d in data.get("results") or []]

    def patch_document(self, doc_id: int, payload: dict):
        return self.patch_json(f"/api/documents/{doc_id}/", payload)

    def delete_document(self, doc_id: int):
        self.request("DELETE", f"/api/documents/{doc_id}/")

    def post_document(self, fields: dict, filename: str, content: bytes):
        resp = self.request(
            "POST",
            "/api/documents/post_document/",
            data=fields,
            files={"document": (filename, content)},
            timeout=600,
        )
        return resp.json() if resp.content else {}


@dataclass
class Snapshot:
    side: Side
    docs: dict[int, dict] = field(default_factory=dict)
    users: dict[int, dict] = field(default_factory=dict)
    labels: dict[str, dict[int, dict]] = field(default_factory=dict)
    config: dict | None = None
    workflows: list = field(default_factory=list)
    saved_views: list = field(default_factory=list)

    def username(self, user_id) -> str | None:
        if user_id is None:
            return None
        user = self.users.get(user_id)
        return user["username"] if user else None

    def user_email(self, username: str | None) -> str:
        for user in self.users.values():
            if user["username"].lower() == (username or "").lower():
                return user.get("email") or ""
        return ""

    def label(self, kind: str, label_id):
        return self.labels.get(kind, {}).get(label_id)

    def label_name(self, kind: str, label_id) -> str | None:
        obj = self.label(kind, label_id)
        return obj.get("name") if obj else None


def build_snapshot(side: Side, with_settings: bool = False) -> Snapshot:
    snap = Snapshot(side=side)
    snap.docs = {d["id"]: d for d in side.docs()}
    snap.users = {u["id"]: u for u in side.users()}
    snap.labels = {kind: {o["id"]: o for o in side.labels(kind)} for kind in LABEL_PATHS}
    if with_settings:
        snap.config = side.config() or {}
        snap.workflows = side.workflows()
        snap.saved_views = side.saved_views()
    return snap


def _json_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, default=str)
    return "" if value is None else value


def doc_canon(doc: dict, snap: Snapshot) -> dict:
    """Comparable metadata for a document (label names, not ids)."""

    def name(kind: str, label_id):
        return snap.label_name(kind, label_id)

    cfs = []
    for cf in doc.get("custom_fields") or []:
        cfs.append([name("custom_fields", cf.get("field")), _json_value(cf.get("value"))])
    cfs.sort(key=lambda pair: (str(pair[0]), str(pair[1])))
    tags = sorted(name("tags", t) or f"#{t}" for t in (doc.get("tags") or []))
    return {
        "title": doc.get("title") or "",
        "content": sha256_bytes((doc.get("content") or "").encode("utf-8")),
        "created": str(doc.get("created") or "")[:10],
        "asn": doc.get("archive_serial_number"),
        "owner": snap.username(doc.get("owner")),
        "correspondent": name("correspondents", doc.get("correspondent")),
        "document_type": name("document_types", doc.get("document_type")),
        "storage_path": name("storage_paths", doc.get("storage_path")),
        "tags": tags,
        "custom_fields": cfs,
    }


def doc_hash(doc: dict, snap: Snapshot) -> str:
    return sha256_bytes(
        json.dumps(doc_canon(doc, snap), sort_keys=True, default=str).encode("utf-8")
    )


def load_state(path: Path) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data.setdefault("version", 1)
            data.setdefault("pairs", {})
            data.setdefault("tombstones", {})
            return data
        except (OSError, ValueError):
            pass
    return {"version": 1, "pairs": {}, "tombstones": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(state)
    data["last_run"] = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


@dataclass
class Action:
    kind: str  # create | update | delete
    target: str  # local | cloud
    sha: str
    source: str | None = None
    src_id: int | None = None
    dst_id: int | None = None
    detail: str = ""

    def describe(self) -> str:
        return f"{self.kind:6s} {self.target:5s} sha={self.sha[:12]} {self.detail}".strip()


def new_user_payload(username: str, email: str) -> dict:
    """Payload to auto-create a missing document owner on the target.

    The account starts inactive on purpose: an admin must activate it (and set
    a password) before the user can log in or see the synced documents.
    """
    return {"username": username, "email": email or "", "is_active": False}


def label_payload(kind: str, obj: dict) -> dict:
    payload: dict = {
        "name": obj.get("name"),
        "matching_algorithm": obj.get("matching_algorithm", 1),
        "match": obj.get("match") or "",
        "is_insensitive": bool(obj.get("is_insensitive", True)),
    }
    if kind == "tags":
        payload["color"] = obj.get("color") or "#a6cee3"
        payload["is_inbox_tag"] = bool(obj.get("is_inbox_tag", False))
    elif kind == "storage_paths":
        payload["path"] = obj.get("path") or ""
    elif kind == "custom_fields":
        payload["data_type"] = obj.get("data_type")
        payload["extra_data"] = obj.get("extra_data") or {}
    return payload


class Sync:
    def __init__(
        self,
        local: Side,
        cloud: Side,
        state_path,
        *,
        targets=("local", "cloud"),
        allow_delete: bool = False,
        dry_run: bool = False,
        log=None,
    ):
        self.sides = {"local": local, "cloud": cloud}
        self.state_path = Path(state_path)
        self.targets = tuple(targets)
        self.allow_delete = allow_delete
        self.dry_run = dry_run
        self.log = log or (lambda *a, **k: None)
        self.state = load_state(self.state_path)
        self.snaps: dict[str, Snapshot] = {}
        self._orig_cache: dict[tuple[str, int], bytes] = {}
        self._label_maps: dict[str, dict[str, dict]] = {"local": {}, "cloud": {}}
        self._user_maps: dict[str, dict] = {"local": {}, "cloud": {}}
        self.actions: list[Action] = []
        self.warnings: list[str] = []

    # ---- helpers ----
    def snap(self, name: str) -> Snapshot:
        return self.snaps[name]

    def original(self, name: str, doc_id: int) -> bytes:
        key = (name, doc_id)
        if key not in self._orig_cache:
            self._orig_cache[key] = self.sides[name].download_original(doc_id)
        return self._orig_cache[key]

    def prepare(self):
        for name in SIDES:
            self.snaps[name] = build_snapshot(self.sides[name], with_settings=True)
            snap = self.snaps[name]
            self._label_maps[name] = {
                kind: {o.get("name"): o["id"] for o in objs.values()}
                for kind, objs in snap.labels.items()
            }
            self._user_maps[name] = {
                u["username"].lower(): u["id"] for u in snap.users.values()
            }

    # ---- planning ----
    def plan(self):
        pairs = self.state.setdefault("pairs", {})
        tombstones = self.state.setdefault("tombstones", {})
        warnings = self.warnings

        # ids already known from the state, as long as the doc is still present
        sha_by_side: dict[str, dict[int, str]] = {"local": {}, "cloud": {}}
        for sha, pair in pairs.items():
            for name in SIDES:
                doc_id = pair.get(name)
                if doc_id is not None and doc_id in self.snaps[name].docs:
                    sha_by_side[name][doc_id] = sha

        # hash documents not paired yet (download their original once)
        for name in SIDES:
            for doc_id in self.snaps[name].docs:
                if doc_id not in sha_by_side[name]:
                    sha_by_side[name][doc_id] = sha256_bytes(
                        self.original(name, doc_id)
                    )

        cur: dict[str, dict[str, int]] = {}
        for name in SIDES:
            for doc_id, sha in sha_by_side[name].items():
                present = cur.setdefault(sha, {})
                if name in present:
                    warnings.append(
                        f"duplicate checksum {sha[:12]} on {name}: ids "
                        f"{present[name]} and {doc_id}; keeping the first"
                    )
                else:
                    present[name] = doc_id

        actions: list[Action] = []
        skip_shas: set[str] = set()

        # 1) deletions since the last run (tracked ids that disappeared)
        for sha, pair in list(pairs.items()):
            deleted_on = [
                name
                for name in SIDES
                if pair.get(name) is not None
                and pair[name] not in self.snaps[name].docs
            ]
            if not deleted_on:
                continue
            present = cur.get(sha, {})
            tomb = tombstones.get(sha)
            if tomb and present.get(tomb.get("deleted_on")) is not None:
                # restored on the side that deleted it -> allow it to sync again
                tombstones.pop(sha, None)
                tomb = None
            if tomb:
                skip_shas.add(sha)
                continue
            for name in deleted_on:
                other = "cloud" if name == "local" else "local"
                skip_shas.add(sha)
                if present.get(other) is not None:
                    if other in self.targets:
                        if self.allow_delete:
                            actions.append(
                                Action(
                                    "delete",
                                    other,
                                    sha,
                                    source=name,
                                    dst_id=present[other],
                                    detail=f"deleted on {name}",
                                )
                            )
                        else:
                            warnings.append(
                                f"doc {present[other]} on {other} not deleted: deleted "
                                f"on {name} but --delete was not given"
                            )

        # 2) pair what is present on both sides / create what is missing on one
        for sha in sorted(cur):
            if sha in skip_shas or sha in tombstones:
                continue
            present = cur[sha]
            local_id = present.get("local")
            cloud_id = present.get("cloud")
            if local_id is not None and cloud_id is not None:
                pairs[sha] = {"local": local_id, "cloud": cloud_id}
                lsnap = self.snaps["local"]
                csnap = self.snaps["cloud"]
                if doc_hash(lsnap.docs[local_id], lsnap) != doc_hash(
                    csnap.docs[cloud_id], csnap
                ):
                    lmod = _utc(lsnap.docs[local_id].get("modified")) or datetime.min.replace(
                        tzinfo=timezone.utc
                    )
                    cmod = _utc(csnap.docs[cloud_id].get("modified")) or datetime.min.replace(
                        tzinfo=timezone.utc
                    )
                    # Direction-specific runs use the source as the truth:
                    # --pull (target local) => cloud wins; --push => local wins.
                    if self.targets == ("local",):
                        prefer_cloud, detail = True, "cloud is source (pull)"
                    elif self.targets == ("cloud",):
                        prefer_cloud, detail = False, "local is source (push)"
                    else:
                        prefer_cloud = cmod >= lmod
                        detail = "cloud is newer" if prefer_cloud else "local is newer"
                    if prefer_cloud:
                        if "local" in self.targets:
                            actions.append(
                                Action(
                                    "update",
                                    "local",
                                    sha,
                                    source="cloud",
                                    src_id=cloud_id,
                                    dst_id=local_id,
                                    detail=detail,
                                )
                            )
                    else:
                        if "cloud" in self.targets:
                            actions.append(
                                Action(
                                    "update",
                                    "cloud",
                                    sha,
                                    source="local",
                                    src_id=local_id,
                                    dst_id=cloud_id,
                                    detail=detail,
                                )
                            )
            else:
                source = "local" if local_id is not None else "cloud"
                src_id = local_id if local_id is not None else cloud_id
                other = "cloud" if source == "local" else "local"
                pairs[sha] = {source: src_id, other: None}
                if other in self.targets:
                    actions.append(
                        Action(
                            "create",
                            other,
                            sha,
                            source=source,
                            src_id=src_id,
                            detail=f"new on {source}",
                        )
                    )

        # 3) drop stale pairs whose document no longer exists anywhere
        for sha in list(pairs):
            pair = pairs[sha]
            has_local = pair.get("local") is not None and pair["local"] in self.snaps["local"].docs
            has_cloud = pair.get("cloud") is not None and pair["cloud"] in self.snaps["cloud"].docs
            if not has_local and not has_cloud and sha not in tombstones and sha not in skip_shas:
                pairs.pop(sha, None)

        self.actions = actions
        return actions

    # ---- applying ----
    def _mapped(self, target: str, source: str, kind: str, src_id):
        if src_id is None:
            return None
        obj = self.snaps[source].label(kind, src_id)
        if not obj or not obj.get("name"):
            return None
        return self._ensure_label(target, kind, obj)

    def _ensure_label(self, target: str, kind: str, obj: dict):
        name = obj.get("name")
        known = self._label_maps[target][kind]
        if name in known:
            return known[name]
        created = self.sides[target].post_json(LABEL_PATHS[kind], label_payload(kind, obj))
        label_id = created["id"]
        known[name] = label_id
        self.log(f"created {kind} '{name}' on {target} (id {label_id})")
        return label_id

    def _ensure_user(self, target: str, username: str, email: str):
        key = username.lower()
        known = self._user_maps[target]
        if key in known:
            return known[key]
        created = self.sides[target].post_json(
            "/api/users/", new_user_payload(username, email)
        )
        user_id = created["id"]
        known[key] = user_id
        self.log(
            f"created user '{username}' on {target} (id {user_id}, inactive, no "
            "password; an admin must activate it)"
        )
        return user_id

    def _disable_workflows(self, target: str) -> list[int]:
        disabled = []
        for workflow in self.snaps[target].workflows or []:
            if workflow.get("enabled"):
                self.sides[target].patch_json(
                    f"/api/workflows/{workflow['id']}/", {"enabled": False}
                )
                disabled.append(workflow["id"])
        return disabled

    def _restore_workflows(self, target: str, ids: list[int]):
        for workflow_id in ids:
            try:
                self.sides[target].patch_json(
                    f"/api/workflows/{workflow_id}/", {"enabled": True}
                )
            except ApiError as exc:
                self.warnings.append(
                    f"could not re-enable workflow {workflow_id} on {target}: {exc}"
                )

    def _wait_for_checksum(self, target: str, sha: str, timeout: int = 180) -> int:
        deadline = time.time() + timeout
        side = self.sides[target]
        while time.time() < deadline:
            ids = side.find_checksum(sha)
            if ids:
                return ids[0]
            time.sleep(2)
        raise ApiError(f"uploaded document {sha[:12]} did not appear on {target}")

    def _apply_create(self, action: Action) -> int:
        source, target = action.source, action.target
        src_snap = self.snaps[source]
        doc = src_snap.docs[action.src_id]
        side = self.sides[target]

        tag_ids = [
            i
            for i in (
                self._mapped(target, source, "tags", t)
                for t in (doc.get("tags") or [])
            )
            if i is not None
        ]
        correspondent = self._mapped(
            target, source, "correspondents", doc.get("correspondent")
        )
        document_type = self._mapped(
            target, source, "document_types", doc.get("document_type")
        )
        storage_path = self._mapped(
            target, source, "storage_paths", doc.get("storage_path")
        )
        cf_values: dict = {}
        for cf in doc.get("custom_fields") or []:
            cf_id = self._mapped(target, source, "custom_fields", cf.get("field"))
            if cf_id is not None:
                cf_values[str(cf_id)] = cf.get("value")
        owner_name = src_snap.username(doc.get("owner"))
        owner_id = None
        if owner_name:
            owner_id = self._ensure_user(
                target, owner_name, src_snap.user_email(owner_name)
            )

        content = self.original(source, action.src_id)
        filename = doc.get("original_file_name") or f"document-{action.src_id}"
        fields: dict = {"title": doc.get("title") or filename}
        created = str(doc.get("created") or "")[:10]
        if created:
            fields["created"] = created
        if correspondent is not None:
            fields["correspondent"] = correspondent
        if document_type is not None:
            fields["document_type"] = document_type
        if storage_path is not None:
            fields["storage_path"] = storage_path
        if tag_ids:
            fields["tags"] = tag_ids
        if doc.get("archive_serial_number") is not None:
            fields["archive_serial_number"] = doc["archive_serial_number"]
        if cf_values:
            fields["custom_fields"] = json.dumps(cf_values)

        side.post_document(fields, filename, content)
        new_id = self._wait_for_checksum(target, action.sha)
        # always send owner: None clears the token-user ownership the upload
        # would otherwise default to, matching an unowned source document.
        patch: dict = {"content": doc.get("content") or "", "owner": owner_id}
        side.patch_document(new_id, patch)
        return new_id

    def _apply_update(self, action: Action):
        source, target = action.source, action.target
        src_snap = self.snaps[source]
        doc = src_snap.docs[action.src_id]
        side = self.sides[target]
        tag_ids = [
            i
            for i in (
                self._mapped(target, source, "tags", t)
                for t in (doc.get("tags") or [])
            )
            if i is not None
        ]
        cf_list = []
        for cf in doc.get("custom_fields") or []:
            cf_id = self._mapped(target, source, "custom_fields", cf.get("field"))
            if cf_id is not None:
                cf_list.append({"field": cf_id, "value": cf.get("value")})
        owner_name = src_snap.username(doc.get("owner"))
        owner_id = (
            self._ensure_user(target, owner_name, src_snap.user_email(owner_name))
            if owner_name
            else None
        )
        payload: dict = {
            "title": doc.get("title") or "",
            "content": doc.get("content") or "",
            "archive_serial_number": doc.get("archive_serial_number"),
            "correspondent": self._mapped(
                target, source, "correspondents", doc.get("correspondent")
            ),
            "document_type": self._mapped(
                target, source, "document_types", doc.get("document_type")
            ),
            "storage_path": self._mapped(
                target, source, "storage_paths", doc.get("storage_path")
            ),
            "tags": tag_ids,
            "custom_fields": cf_list,
            # owner is always included: None clears ownership on the target
            "owner": owner_id,
        }
        created = str(doc.get("created") or "")[:10]
        if created:
            payload["created"] = created
        side.patch_document(action.dst_id, payload)

    def _apply_delete(self, action: Action):
        try:
            self.sides[action.target].delete_document(action.dst_id)
        except ApiError as exc:
            if "404" not in str(exc):
                raise
        self.state.setdefault("pairs", {}).pop(action.sha, None)
        self.state.setdefault("tombstones", {})[action.sha] = {
            "deleted_on": action.source,
            "at": datetime.now(timezone.utc).isoformat(),
        }

    def apply(self):
        creates = [a for a in self.actions if a.kind == "create"]
        for target in SIDES:
            batch = [a for a in creates if a.target == target]
            if not batch:
                continue
            disabled = self._disable_workflows(target)
            try:
                for action in batch:
                    new_id = self._apply_create(action)
                    pair = self.state["pairs"].setdefault(action.sha, {})
                    pair[action.source] = action.src_id
                    pair[target] = new_id
                    self.state["tombstones"].pop(action.sha, None)
                    self.log(
                        f"created {new_id} on {target} (from {action.source} "
                        f"{action.src_id}) sha={action.sha[:12]}"
                    )
            finally:
                self._restore_workflows(target, disabled)
        for action in self.actions:
            if action.kind == "update":
                self._apply_update(action)
                self.log(
                    f"updated {action.dst_id} on {action.target} from "
                    f"{action.source} sha={action.sha[:12]}"
                )
            elif action.kind == "delete":
                self._apply_delete(action)
                self.log(f"deleted {action.dst_id} on {action.target} sha={action.sha[:12]}")

    # ---- settings (cloud is the golden source) ----
    def sync_settings(self):
        csnap = self.snaps["cloud"]
        lsnap = self.snaps["local"]
        if csnap.config is None or lsnap.config is None:
            return
        patch = {}
        for key, value in csnap.config.items():
            if key in CONFIG_SKIP or key not in lsnap.config:
                continue
            if lsnap.config.get(key) != value:
                patch[key] = value
        if patch:
            if self.dry_run:
                self.log("would update config on local: " + ", ".join(sorted(patch)))
            else:
                self.sides["local"].patch_json(
                    f"/api/config/{lsnap.config['id']}/", patch
                )
                self.log("config updated on local: " + ", ".join(sorted(patch)))

        local_workflows = {w.get("name"): w for w in lsnap.workflows}
        for workflow in csnap.workflows:
            current = local_workflows.get(workflow.get("name"))
            if current is None:
                self.warnings.append(
                    f"workflow '{workflow.get('name')}' missing on local "
                    "(re-run the golden seed to clone it)"
                )
                continue
            changes = {}
            if bool(current.get("enabled")) != bool(workflow.get("enabled")):
                changes["enabled"] = bool(workflow.get("enabled"))
            if current.get("order") != workflow.get("order"):
                changes["order"] = workflow.get("order")
            if changes:
                if self.dry_run:
                    self.log(
                        f"would update workflow '{workflow.get('name')}' on local: {changes}"
                    )
                else:
                    self.sides["local"].patch_json(
                        f"/api/workflows/{current['id']}/", changes
                    )
                    self.log(f"workflow '{workflow.get('name')}' updated on local: {changes}")

        cloud_views = sorted(v.get("name") for v in csnap.saved_views)
        local_views = sorted(v.get("name") for v in lsnap.saved_views)
        if cloud_views != local_views:
            self.warnings.append(
                f"saved views differ (cloud {cloud_views}, local {local_views}); "
                "not synced by the API tool (re-run the golden seed)"
            )

    # ---- entry point ----
    def run(self, do_settings: bool = True):
        self.prepare()
        self.plan()
        for action in self.actions:
            self.log("plan: " + action.describe())
        for warning in self.warnings:
            self.log("WARN: " + warning)
        counts = {
            kind: sum(1 for a in self.actions if a.kind == kind)
            for kind in ("create", "update", "delete")
        }
        if not self.dry_run and self.actions:
            self.apply()
        if do_settings and "local" in self.targets:
            self.sync_settings()
        if self.dry_run:
            return {"dry_run": True, "counts": counts, "warnings": list(self.warnings)}
        save_state(self.state_path, self.state)
        return {"dry_run": False, "counts": counts, "warnings": list(self.warnings)}

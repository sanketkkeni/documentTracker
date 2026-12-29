"""Unit tests for sync_lib (no HTTP, no live paperless)."""

from __future__ import annotations

import hashlib
import json

from sync_lib import (
    Side,
    Sync,
    doc_canon,
    doc_hash,
    label_payload,
    load_state,
    new_user_payload,
    save_state,
)


class FakeSide(Side):
    """In-memory stand-in for Synclib's Side (no network)."""

    def __init__(
        self,
        name,
        docs=(),
        users=(),
        labels=None,
        workflows=None,
        saved_views=None,
        config=None,
        originals=None,
    ):
        self.name = name
        self.base_url = ""
        self.token = ""
        self._docs = list(docs)
        self._users = list(users)
        self._labels = labels or {}
        self._workflows = workflows or []
        self._saved_views = saved_views or []
        self._config = config or {}
        self._originals = originals or {}

    def docs(self):
        return list(self._docs)

    def users(self):
        return list(self._users)

    def labels(self, kind):
        return list(self._labels.get(kind, []))

    def workflows(self):
        return list(self._workflows)

    def saved_views(self):
        return list(self._saved_views)

    def config(self):
        return dict(self._config)

    def download_original(self, doc_id):
        return self._originals[doc_id]


USER = [{"id": 1, "username": "alice", "email": ""}]


def make_doc(doc_id, **over):
    doc = {
        "id": doc_id,
        "title": f"Doc {doc_id}",
        "content": "some text",
        "created": "2026-01-01",
        "modified": "2026-01-02T00:00:00+00:00",
        "owner": 1,
        "correspondent": None,
        "document_type": None,
        "storage_path": None,
        "tags": [],
        "custom_fields": [],
        "archive_serial_number": None,
        "original_file_name": f"file{doc_id}.pdf",
    }
    doc.update(over)
    return doc


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_sync(local, cloud, tmp_path, **kwargs):
    kwargs.setdefault("dry_run", True)
    logs: list[str] = []
    sync = Sync(
        local,
        cloud,
        tmp_path / "state.json",
        log=logs.append,
        **kwargs,
    )
    result = sync.run()
    return result, logs, sync


def test_paired_documents_produce_no_actions(tmp_path):
    data = b"hello"
    doc = make_doc(10)
    local = FakeSide("local", docs=[doc], users=USER, originals={10: data})
    cloud = FakeSide("cloud", docs=[doc], users=USER, originals={10: data})
    result, logs, sync = run_sync(local, cloud, tmp_path, dry_run=False)
    assert result["counts"] == {"create": 0, "update": 0, "delete": 0}
    state = load_state(tmp_path / "state.json")
    assert state["pairs"][sha_of(data)] == {"local": 10, "cloud": 10}


def test_local_only_document_creates_on_cloud(tmp_path):
    local = FakeSide("local", docs=[make_doc(1)], users=USER, originals={1: b"abc"})
    cloud = FakeSide("cloud", docs=[], users=USER, originals={})
    result, logs, _ = run_sync(local, cloud, tmp_path)
    assert result["counts"]["create"] == 1
    assert any("create cloud" in line for line in logs)


def test_cloud_only_document_creates_on_local(tmp_path):
    local = FakeSide("local", docs=[], users=USER, originals={})
    cloud = FakeSide("cloud", docs=[make_doc(2)], users=USER, originals={2: b"abc"})
    result, logs, _ = run_sync(local, cloud, tmp_path)
    assert result["counts"]["create"] == 1
    assert any("create local" in line for line in logs)


def test_push_only_does_not_create_locally(tmp_path):
    local = FakeSide("local", docs=[], users=USER, originals={})
    cloud = FakeSide("cloud", docs=[make_doc(2)], users=USER, originals={2: b"abc"})
    result, _, _ = run_sync(local, cloud, tmp_path, targets=("cloud",))
    assert result["counts"] == {"create": 0, "update": 0, "delete": 0}


def test_newer_cloud_metadata_updates_local(tmp_path):
    data = b"abc"
    local_doc = make_doc(5, title="Old", modified="2026-01-01T00:00:00+00:00")
    cloud_doc = make_doc(5, title="New", modified="2026-02-01T00:00:00+00:00")
    local = FakeSide("local", docs=[local_doc], users=USER, originals={5: data})
    cloud = FakeSide("cloud", docs=[cloud_doc], users=USER, originals={5: data})
    result, logs, _ = run_sync(local, cloud, tmp_path)
    assert result["counts"]["update"] == 1
    assert any("update local" in line for line in logs)


def test_newer_local_metadata_updates_cloud(tmp_path):
    data = b"abc"
    local_doc = make_doc(5, title="New", modified="2026-03-01T00:00:00+00:00")
    cloud_doc = make_doc(5, title="Old", modified="2026-02-01T00:00:00+00:00")
    local = FakeSide("local", docs=[local_doc], users=USER, originals={5: data})
    cloud = FakeSide("cloud", docs=[cloud_doc], users=USER, originals={5: data})
    result, logs, _ = run_sync(local, cloud, tmp_path)
    assert result["counts"]["update"] == 1
    assert any("update cloud" in line for line in logs)


def test_pull_uses_cloud_as_source_even_when_local_is_newer(tmp_path):
    data = b"abc"
    local_doc = make_doc(5, title="Local edit", modified="2026-03-01T00:00:00+00:00")
    cloud_doc = make_doc(5, title="Cloud title", modified="2026-02-01T00:00:00+00:00")
    local = FakeSide("local", docs=[local_doc], users=USER, originals={5: data})
    cloud = FakeSide("cloud", docs=[cloud_doc], users=USER, originals={5: data})
    result, logs, _ = run_sync(local, cloud, tmp_path, targets=("local",))
    assert result["counts"]["update"] == 1
    assert any("update local" in line and "source (pull)" in line for line in logs)


def test_push_uses_local_as_source_even_when_cloud_is_newer(tmp_path):
    data = b"abc"
    local_doc = make_doc(5, title="Local title", modified="2026-01-01T00:00:00+00:00")
    cloud_doc = make_doc(5, title="Cloud edit", modified="2026-02-01T00:00:00+00:00")
    local = FakeSide("local", docs=[local_doc], users=USER, originals={5: data})
    cloud = FakeSide("cloud", docs=[cloud_doc], users=USER, originals={5: data})
    result, logs, _ = run_sync(local, cloud, tmp_path, targets=("cloud",))
    assert result["counts"]["update"] == 1
    assert any("update cloud" in line and "source (push)" in line for line in logs)


def test_metadata_canon_uses_label_names_not_ids():
    tags = {"tags": [{"id": 7, "name": "ocr-title-done"}]}
    users = [{"id": 3, "username": "alice", "email": ""}]
    doc = make_doc(1, owner=3, tags=[7], correspondent=None)
    local = FakeSide("local", docs=[doc], users=users, labels=tags, originals={1: b"a"})
    from sync_lib import build_snapshot

    snap = build_snapshot(local)
    canon = doc_canon(doc, snap)
    assert canon["owner"] == "alice"
    assert canon["tags"] == ["ocr-title-done"]
    assert doc_hash(doc, snap) == doc_hash(doc, snap)


def test_delete_detection_requires_delete_flag(tmp_path):
    data = b"gone"
    sha = sha_of(data)
    state = {"version": 1, "pairs": {sha: {"local": 1, "cloud": 9}}, "tombstones": {}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    local = FakeSide("local", docs=[], users=USER, originals={})
    cloud = FakeSide("cloud", docs=[make_doc(9)], users=USER, originals={})
    # cloud id 9 is mapped to sha via state; local id 1 is missing -> deleted on local
    result, logs, _ = run_sync(local, cloud, tmp_path)
    assert result["counts"]["delete"] == 0
    assert any("WARN" in line and "--delete" in line for line in logs)


def test_delete_propagates_with_flag(tmp_path):
    data = b"gone"
    sha = sha_of(data)
    state = {"version": 1, "pairs": {sha: {"local": 1, "cloud": 9}}, "tombstones": {}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    local = FakeSide("local", docs=[], users=USER, originals={})
    cloud = FakeSide("cloud", docs=[make_doc(9)], users=USER, originals={9: data})
    result, logs, _ = run_sync(local, cloud, tmp_path, allow_delete=True)
    assert result["counts"]["delete"] == 1
    assert any("delete cloud" in line for line in logs)


def test_settings_dry_run_logs_config_changes(tmp_path):
    data = b"a"
    doc = make_doc(1)
    local = FakeSide(
        "local",
        docs=[doc],
        users=USER,
        originals={1: data},
        config={"id": 1, "app_title": "Local", "language": None},
        workflows=[{"id": 1, "name": "Auto OCR + Title", "enabled": False, "order": 0}],
    )
    cloud = FakeSide(
        "cloud",
        docs=[doc],
        users=USER,
        originals={1: data},
        config={"id": 1, "app_title": "Cloud", "language": None},
        workflows=[{"id": 1, "name": "Auto OCR + Title", "enabled": True, "order": 0}],
    )
    result, logs, _ = run_sync(local, cloud, tmp_path, dry_run=True)
    assert result["dry_run"] is True
    assert any("would update config on local" in line for line in logs)
    assert any("would update workflow" in line for line in logs)

def test_label_payload_shapes():
    assert label_payload("tags", {"name": "t", "color": "#123456"})["color"] == "#123456"
    sp = label_payload("storage_paths", {"name": "s", "path": "{{ title }}"})
    assert sp["path"] == "{{ title }}"
    cf = label_payload(
        "custom_fields", {"name": "c", "data_type": "string", "extra_data": {}}
    )
    assert cf["data_type"] == "string"


def test_new_user_payload_is_inactive_without_password():
    payload = new_user_payload("alice", "a@example.com")
    assert payload == {"username": "alice", "email": "a@example.com", "is_active": False}
    assert new_user_payload("bob", "")["email"] == ""


def test_state_roundtrip(tmp_path):
    path = tmp_path / "nested" / "state.json"
    save_state(path, {"version": 1, "pairs": {"a": {"local": 1, "cloud": 2}}, "tombstones": {}})
    data = load_state(path)
    assert data["pairs"]["a"] == {"local": 1, "cloud": 2}
    assert "last_run" in data
    assert load_state(tmp_path / "missing.json")["pairs"] == {}

"""Unit tests for the keypool proxy (no network, no upstream calls)."""

import importlib
import os

import pytest
from fastapi.testclient import TestClient

import app as keypool
from app import KeyPool


@pytest.fixture()
def keys_file(tmp_path):
    def write(*lines: str) -> str:
        path = tmp_path / "gemini.api"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    return write


@pytest.fixture()
def pool(keys_file):
    p = KeyPool(keys_file("k1", "k2", "k3"))
    # The proxy calls keys() before rotating; rotation state operates on the
    # loaded list, so do the same here.
    p.keys()
    return p


class TestClassify:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("v1beta/models/x:embedContent", "embedding"),
            ("v1beta/models/x:batchEmbedContents", "embedding"),
            ("models/x:EMBEDCONTENT", "embedding"),
            ("v1beta/models/x:generateContent", "generation"),
            ("v1beta/models/x:streamGenerateContent", "generation"),
            ("v1beta/models", "generation"),
            ("", "generation"),
        ],
    )
    def test_classify(self, path, expected):
        assert keypool.classify(path) == expected


class TestModelFromPath:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("v1beta/models/gemini-3.8-flash:generateContent", "gemini-3.8-flash"),
            ("/v1/models/gemini-3.5-flash-lite:generateContent", "gemini-3.5-flash-lite"),
            ("models/gemini-2.5-pro:generateContent", "gemini-2.5-pro"),
            ("v1beta/models/x:embedContent", "x"),
        ],
    )
    def test_model_from_path(self, path, expected):
        assert keypool.model_from_path(path) == expected


class TestBucketFor:
    def test_combines_line_and_model(self):
        assert (
            keypool.bucket_for("v1beta/models/gemini-3.8-flash:generateContent")
            == "generation:gemini-3.8-flash"
        )

    def test_embedding_line(self):
        assert (
            keypool.bucket_for("v1beta/models/gemini-embedding-2:embedContent")
            == "embedding:gemini-embedding-2"
        )

    def test_different_models_are_different_buckets(self):
        a = keypool.bucket_for("v1beta/models/gemini-3.8-flash:generateContent")
        b = keypool.bucket_for("v1beta/models/gemini-3.5-flash-lite:generateContent")
        assert a != b


class TestReplaceModelInPath:
    @pytest.mark.parametrize(
        ("path", "model", "expected"),
        [
            (
                "v1beta/models/gemini-3.8-flash:generateContent",
                "gemini-3.7-flash",
                "/v1beta/models/gemini-3.7-flash:generateContent",
            ),
            (
                "/v1beta/models/a:streamGenerateContent",
                "b",
                "/v1beta/models/b:streamGenerateContent",
            ),
            ("models/x:generateContent", "y", "/v1beta/models/y:generateContent"),
            # No method suffix: still rewrites the model segment.
            ("v1beta/models/x", "y", "/v1beta/models/y"),
            (
                "/v1/models/gemini-3.8-flash:embedContent",
                "gemini-embedding-2",
                "/v1/models/gemini-embedding-2:embedContent",
            ),
        ],
    )
    def test_rewrites_model(self, path, model, expected):
        assert keypool.replace_model_in_path(path, model) == expected


class TestModelList:
    def test_loads_in_order(self, tmp_path):
        path = tmp_path / "models.api"
        path.write_text("m1\nm2\nm3\n", encoding="utf-8")
        ml = keypool.ModelList(str(path))
        assert ml.models() == ["m1", "m2", "m3"]
        assert ml.primary() == "m1"

    def test_skips_comments_and_blanks(self, tmp_path):
        path = tmp_path / "models.api"
        path.write_text("# comment\n\nm1\n   \n  # indented\nm2\n", encoding="utf-8")
        assert keypool.ModelList(str(path)).models() == ["m1", "m2"]

    def test_missing_file_yields_empty(self, tmp_path):
        ml = keypool.ModelList(str(tmp_path / "nope.api"))
        assert ml.models() == []
        assert ml.primary() is None

    def test_reloads_on_mtime_change(self, tmp_path):
        path = tmp_path / "models.api"
        path.write_text("m1\n", encoding="utf-8")
        ml = keypool.ModelList(str(path))
        assert ml.models() == ["m1"]

        path.write_text("m1\nm2\n", encoding="utf-8")
        stat = os.stat(path)
        os.utime(path, (stat.st_atime, stat.st_mtime + 10))
        assert ml.models() == ["m1", "m2"]

    def test_chain_expands_only_for_the_primary(self, tmp_path):
        path = tmp_path / "models.api"
        path.write_text("m1\nm2\nm3\n", encoding="utf-8")
        ml = keypool.ModelList(str(path))

        assert ml.chain("m1") == ["m1", "m2", "m3"]
        # A non-primary model is used as-is: the title model must not be
        # silently served by a vision fallback.
        assert ml.chain("gemini-3.5-flash-lite") == ["gemini-3.5-flash-lite"]

    def test_chain_without_models_is_single(self, tmp_path):
        ml = keypool.ModelList(str(tmp_path / "nope.api"))
        assert ml.chain("anything") == ["anything"]

    def test_read_error_after_mtime_change_keeps_cache(self, tmp_path, monkeypatch):
        path = tmp_path / "models.api"
        path.write_text("m1\n", encoding="utf-8")
        ml = keypool.ModelList(str(path))
        assert ml.models() == ["m1"]

        real_open = open
        monkeypatch.setattr(
            "builtins.open",
            lambda p, *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
            if str(p) == str(path)
            else real_open(p, *a, **k),
        )
        stat = os.stat(path)
        os.utime(path, (stat.st_atime, stat.st_mtime + 10))

        assert ml.models() == ["m1"]


class TestNormalizePath:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("v1beta/models/x:generateContent", "/v1beta/models/x:generateContent"),
            ("/v1beta/models/x", "/v1beta/models/x"),
            ("v1/models/x", "/v1/models/x"),
            ("/v1/models/x", "/v1/models/x"),
            ("models/x:embedContent", "/v1beta/models/x:embedContent"),
            ("", "/v1beta/"),
        ],
    )
    def test_normalize_path(self, raw, expected):
        assert keypool.normalize_path(raw) == expected


class TestIsQuotaError:
    def test_429_is_always_quota(self):
        assert keypool.is_quota_error(429, b"anything") is True

    @pytest.mark.parametrize(
        "body",
        [
            b'{"error": "RESOURCE_EXHAUSTED"}',
            b'{"error": "Quota exceeded"}',
            b'{"error": "rate limit reached"}',
            b'{"error": "Limit Exceeded"}',
        ],
    )
    def test_403_with_marker_is_quota(self, body):
        assert keypool.is_quota_error(403, body) is True

    def test_403_without_marker_is_not_quota(self):
        assert keypool.is_quota_error(403, b'{"error": "permission denied"}') is False

    @pytest.mark.parametrize("status", [200, 400, 401, 500, 503])
    def test_other_statuses_are_not_quota(self, status):
        assert keypool.is_quota_error(status, b"quota") is False

    def test_binary_body_does_not_raise(self):
        assert keypool.is_quota_error(403, b"\xff\xfe\x00quota") is True


DAILY = (
    b'{"error": {"details": ['
    b'{"@type": "type.googleapis.com/google.rpc.QuotaFailure",'
    b' "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},'
    b'{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "69898s"}'
    b"]}}"
)

MINUTE = (
    b'{"error": {"details": ['
    b'{"@type": "type.googleapis.com/google.rpc.QuotaFailure",'
    b' "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},'
    b'{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "48s"}'
    b"]}}"
)


class TestClassifyQuota:
    def test_daily(self):
        assert keypool.classify_quota(DAILY) == "daily"

    def test_minute(self):
        assert keypool.classify_quota(MINUTE) == "minute"

    def test_retry_delay_fallback_daily(self):
        body = b'{"error": {"details": [{"@type": "RetryInfo", "retryDelay": "3600s"}]}}'
        assert keypool.classify_quota(body) == "daily"

    def test_retry_delay_fallback_minute(self):
        body = b'{"error": {"details": [{"@type": "RetryInfo", "retryDelay": "59s"}]}}'
        assert keypool.classify_quota(body) == "minute"

    def test_retry_delay_without_seconds_suffix_is_unknown(self):
        body = b'{"error": {"details": [{"@type": "RetryInfo", "retryDelay": "69898"}]}}'
        assert keypool.classify_quota(body) == "unknown"

    def test_retry_delay_non_numeric_is_unknown(self):
        # Ends in "s" so the int() parse is attempted, then fails.
        body = b'{"error": {"details": [{"@type": "RetryInfo", "retryDelay": "abc-seconds"}]}}'
        assert keypool.classify_quota(body) == "unknown"

    def test_retry_info_before_quota_failure_still_uses_quota_id(self):
        # RetryInfo appears first, but QuotaFailure's quotaId must win.
        body = (
            b'{"error": {"details": ['
            b'{"@type": "RetryInfo", "retryDelay": "48s"},'
            b'{"@type": "QuotaFailure",'
            b' "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}'
            b"]}}"
        )
        assert keypool.classify_quota(body) == "daily"

    def test_unknown_when_no_details(self):
        assert keypool.classify_quota(b'{"error": {}}') == "unknown"

    def test_unknown_on_garbage(self):
        assert keypool.classify_quota(b"\xff\xfe\x00 not json") == "unknown"

    def test_unknown_on_empty(self):
        assert keypool.classify_quota(b"") == "unknown"

    def test_case_insensitive_per_minute(self):
        body = (
            b'{"error": {"details": [{"@type": "QuotaFailure",'
            b' "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}]}}'
        )
        assert keypool.classify_quota(body) == "minute"


class TestKeysLoading:
    def test_skips_comments_and_blanks(self, keys_file):
        pool = KeyPool(keys_file("# comment", "", "k1", "   ", "  # indented", "k2"))
        assert pool.keys() == ["k1", "k2"]

    def test_strips_whitespace(self, keys_file):
        pool = KeyPool(keys_file("  k1  ", "\tk2\t"))
        assert pool.keys() == ["k1", "k2"]

    def test_missing_file_returns_empty(self, tmp_path):
        pool = KeyPool(str(tmp_path / "nope.api"))
        assert pool.keys() == []

    def test_reloads_when_mtime_changes(self, keys_file):
        path = keys_file("k1")
        pool = KeyPool(path)
        assert pool.keys() == ["k1"]

        with open(path, "w", encoding="utf-8") as fh:
            fh.write("k1\nk2\n")
        # Force a different mtime so the reload is deterministic.
        stat = os.stat(path)
        os.utime(path, (stat.st_atime, stat.st_mtime + 10))

        assert pool.keys() == ["k1", "k2"]

    def test_keeps_previous_keys_on_read_error(self, keys_file, tmp_path):
        path = keys_file("k1")
        pool = KeyPool(path)
        assert pool.keys() == ["k1"]
        os.remove(path)
        # mtime lookup fails -> returns the cached list rather than emptying it.
        assert pool.keys() == ["k1"]

    def test_read_error_after_mtime_change_keeps_cache(self, keys_file, monkeypatch):
        path = keys_file("k1")
        pool = KeyPool(path)
        assert pool.keys() == ["k1"]

        # mtime succeeds but open() fails: the cache must survive.
        real_open = open
        monkeypatch.setattr(
            "builtins.open",
            lambda p, *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
            if str(p) == path
            else real_open(p, *a, **k),
        )
        stat = os.stat(path)
        os.utime(path, (stat.st_atime, stat.st_mtime + 10))

        assert pool.keys() == ["k1"]


class TestRotation:
    BUCKET = "generation:gemini-3.8-flash"

    def test_starts_at_first_key(self, pool):
        assert pool.current_index(self.BUCKET) == 0

    def test_mark_exhausted_advances(self, pool):
        pool.mark_exhausted(self.BUCKET, 0)
        assert pool.current_index(self.BUCKET) == 1

    def test_skips_exhausted_keys(self, pool):
        pool.mark_exhausted(self.BUCKET, 0)
        pool.mark_exhausted(self.BUCKET, 1)
        assert pool.current_index(self.BUCKET) == 2

    def test_returns_none_when_all_exhausted(self, pool):
        for idx in range(3):
            pool.mark_exhausted(self.BUCKET, idx)
        assert pool.current_index(self.BUCKET) is None

    def test_returns_none_without_keys(self, tmp_path):
        pool = KeyPool(str(tmp_path / "empty.api"))
        assert pool.current_index(self.BUCKET) is None

    def test_exclude_does_not_mark_exhausted(self, pool):
        assert pool.current_index(self.BUCKET, exclude={0}) == 1
        # Excluding only skips for this request; it is never marked exhausted.
        assert pool.snapshot()["buckets"][self.BUCKET]["exhausted"] == []

    def test_exclude_advances_the_pointer(self, pool):
        assert pool.current_index(self.BUCKET, exclude={0}) == 1
        # current_index commits the pointer, so the next call continues from 1.
        assert pool.current_index(self.BUCKET) == 1

    def test_skip_advances_without_exhausting(self, pool):
        pool.skip(self.BUCKET, 0)
        assert pool.current_index(self.BUCKET) == 1
        assert pool.snapshot()["buckets"][self.BUCKET]["exhausted"] == []

    def test_wraps_around(self, pool):
        pool.mark_exhausted(self.BUCKET, 2)
        # Index 2 -> 0, and 0 is free.
        assert pool.current_index(self.BUCKET) == 0

    def test_models_are_independent_buckets(self, pool):
        flash = "generation:gemini-3.8-flash"
        lite = "generation:gemini-3.5-flash-lite"
        pool.mark_exhausted(flash, 0)
        assert pool.current_index(flash) == 1
        assert pool.current_index(lite) == 0

    def test_exhausted_model_does_not_block_other_model(self, pool):
        flash = "generation:gemini-3.8-flash"
        lite = "generation:gemini-3.5-flash-lite"
        for idx in range(3):
            pool.mark_exhausted(flash, idx)
        assert pool.current_index(flash) is None
        assert pool.current_index(lite) == 0

    def test_embedding_line_is_independent(self, pool):
        gen = "generation:gemini-3.8-flash"
        emb = "embedding:gemini-embedding-2"
        pool.mark_exhausted(gen, 0)
        assert pool.current_index(gen) == 1
        assert pool.current_index(emb) == 0


class TestDayRollover:
    def test_state_resets_on_new_day(self, pool):
        bucket = "generation:gemini-3.8-flash"
        pool.mark_exhausted(bucket, 0)
        pool.mark_exhausted(bucket, 1)
        assert pool.current_index(bucket) == 2

        # Pretend the stored day is yesterday.
        from datetime import timedelta

        pool._state[bucket]["day"] -= timedelta(days=1)

        assert pool.current_index(bucket) == 0
        assert pool.snapshot()["buckets"][bucket]["exhausted"] == []

    def test_no_reset_within_same_day(self, pool):
        bucket = "generation:gemini-3.8-flash"
        pool.mark_exhausted(bucket, 0)
        pool.current_index(bucket)
        assert pool.snapshot()["buckets"][bucket]["exhausted"] == [1]


class TestSnapshot:
    def test_shape(self, pool):
        snap = pool.snapshot()
        assert snap["keys"] == 3
        assert set(snap) == {"keys", "buckets"}

    def test_reports_current_and_exhausted(self, pool):
        bucket = "generation:gemini-3.8-flash"
        pool.mark_exhausted(bucket, 0)
        snap = pool.snapshot()
        assert snap["buckets"][bucket] == {"current": 2, "exhausted": [1]}

    def test_uses_one_based_indices(self, pool):
        bucket = "embedding:gemini-embedding-2"
        pool.mark_exhausted(bucket, 1)
        assert pool.snapshot()["buckets"][bucket]["exhausted"] == [2]

    def test_no_keys_reports_none(self, tmp_path):
        snap = KeyPool(str(tmp_path / "empty.api")).snapshot()
        assert snap["keys"] == 0
        assert snap["buckets"] == {}


class TestHealthEndpoint:
    def test_health_ok(self, monkeypatch, keys_file):
        monkeypatch.setattr(keypool.pool, "path", keys_file("k1", "k2"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)

        with TestClient(keypool.app) as client:
            resp = client.get("/health")

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["keys"] == 2
        assert body["buckets"] == {}


class TestProxyWithoutKeys:
    def test_returns_503_when_no_keys(self, monkeypatch, tmp_path):
        monkeypatch.setattr(keypool.pool, "path", str(tmp_path / "empty.api"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)
        monkeypatch.setattr(keypool.pool, "_keys", [])

        with TestClient(keypool.app) as client:
            resp = client.post(
                "/v1beta/models/x:generateContent",
                json={"contents": []},
            )

        assert resp.status_code == 503
        assert "no keys" in resp.json()["error"]


class FakeResponse:
    def __init__(self, status_code, content=b"{}", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {"content-type": "application/json"}


class FakeClient:
    """Records calls and replays a scripted list of responses."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._responses.pop(0)


@pytest.fixture()
def proxy_pool(monkeypatch, keys_file):
    p = KeyPool(keys_file("k1", "k2", "k3"))
    p.keys()
    monkeypatch.setattr(keypool, "pool", p)
    # Default: no fallback list, so these tests exercise single-model behaviour.
    monkeypatch.setattr(
        keypool, "model_list", keypool.ModelList("/nonexistent/models.api")
    )
    monkeypatch.setattr(keypool, "_last_used", {})
    monkeypatch.setattr(keypool, "_last_key", {})
    monkeypatch.setattr(keypool, "_last_vision", None)
    monkeypatch.setattr(keypool, "_last_title", None)
    monkeypatch.setattr(keypool, "_last_vision_key", None)
    monkeypatch.setattr(keypool, "_last_title_key", None)
    return p


@pytest.fixture()
def fallback_models(monkeypatch, tmp_path):
    """Install a 3-model fallback chain for the primary."""
    path = tmp_path / "models.api"
    path.write_text("primary-model\nalt-one\nalt-two\n", encoding="utf-8")
    monkeypatch.setattr(keypool, "model_list", keypool.ModelList(str(path)))
    return ["primary-model", "alt-one", "alt-two"]


def install_client(monkeypatch, responses):
    client = FakeClient(responses)
    monkeypatch.setattr(keypool.httpx, "AsyncClient", lambda **kw: client)
    return client


class TestProxyForwarding:
    def test_success_returns_upstream_response(self, monkeypatch, proxy_pool):
        client = install_client(
            monkeypatch,
            [FakeResponse(200, b'{"ok":true}')],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={"a": 1})

        assert resp.status_code == 200
        assert resp.content == b'{"ok":true}'
        assert len(client.calls) == 1

    def test_injects_first_key(self, monkeypatch, proxy_pool):
        client = install_client(monkeypatch, [FakeResponse(200)])
        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/x:generateContent", json={})

        call = client.calls[0]
        assert call["headers"]["x-goog-api-key"] == "k1"
        assert ("key", "k1") in call["params"]

    def test_strips_inbound_key(self, monkeypatch, proxy_pool):
        client = install_client(monkeypatch, [FakeResponse(200)])
        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/x:generateContent?key=LEAKED", json={})

        call = client.calls[0]
        # Inbound key must never be forwarded; exactly one is added.
        assert all(k != "key" or v != "LEAKED" for k, v in call["params"])
        assert [v for k, v in call["params"] if k == "key"] == ["k1"]

    def test_strips_host_header(self, monkeypatch, proxy_pool):
        client = install_client(monkeypatch, [FakeResponse(200)])
        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/x:generateContent", json={})

        lowered = {k.lower() for k in client.calls[0]["headers"]}
        assert "host" not in lowered

    def test_rotates_on_quota_error(self, monkeypatch, proxy_pool):
        client = install_client(
            monkeypatch,
            [
                FakeResponse(429, DAILY),
                FakeResponse(200, b"ok"),
            ],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        assert resp.status_code == 200
        assert len(client.calls) == 2
        assert client.calls[1]["headers"]["x-goog-api-key"] == "k2"
        # Per-day quota: key 1 is parked for the model.
        assert proxy_pool.snapshot()["buckets"]["generation:gemini-3.8-flash"]["exhausted"] == [1]

    def test_per_minute_quota_skips_without_exhausting(self, monkeypatch, proxy_pool):
        client = install_client(
            monkeypatch,
            [
                FakeResponse(429, MINUTE),
                FakeResponse(200, b"ok"),
            ],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        assert resp.status_code == 200
        assert len(client.calls) == 2
        assert client.calls[1]["headers"]["x-goog-api-key"] == "k2"
        # Per-minute: not parked for the day.
        assert proxy_pool.snapshot()["buckets"]["generation:gemini-3.8-flash"]["exhausted"] == []

    def test_bad_key_skipped_without_exhausting(self, monkeypatch, proxy_pool):
        client = install_client(
            monkeypatch,
            [FakeResponse(401), FakeResponse(200)],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        assert resp.status_code == 200
        assert proxy_pool.snapshot()["buckets"]["generation:gemini-3.8-flash"]["exhausted"] == []

    def test_daily_quota_is_per_model(self, monkeypatch, proxy_pool):
        client = install_client(
            monkeypatch,
            [FakeResponse(429, DAILY), FakeResponse(200, b"ok")],
        )
        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        snap = proxy_pool.snapshot()
        assert snap["buckets"]["generation:gemini-3.8-flash"]["exhausted"] == [1]
        # The lite model bucket was never touched.
        assert "generation:gemini-3.5-flash-lite" not in snap["buckets"]

    def test_quota_on_embedding_line_ignores_generation(self, monkeypatch, proxy_pool):
        install_client(
            monkeypatch,
            [FakeResponse(429, DAILY), FakeResponse(200)],
        )
        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/gemini-embedding-2:embedContent", json={})

        snap = proxy_pool.snapshot()
        assert snap["buckets"]["embedding:gemini-embedding-2"]["exhausted"] == [1]
        assert "generation:gemini-embedding-2" not in snap["buckets"]

    def test_returns_last_error_when_all_keys_fail(self, monkeypatch, proxy_pool):
        client = install_client(
            monkeypatch,
            [FakeResponse(429, DAILY), FakeResponse(429, DAILY), FakeResponse(429, DAILY)],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        assert resp.status_code == 429
        assert len(client.calls) == 3

    def test_all_keys_exhausted_returns_503(self, monkeypatch, proxy_pool):
        bucket = "generation:gemini-3.8-flash"
        for idx in range(3):
            proxy_pool.mark_exhausted(bucket, idx)

        client = install_client(monkeypatch, [])
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        assert resp.status_code == 503
        assert "all keys failed" in resp.json()["error"]
        assert client.calls == []

    def test_retries_once_on_503(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(
            monkeypatch,
            [FakeResponse(503), FakeResponse(200, b"recovered")],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={})

        assert resp.status_code == 200
        assert resp.content == b"recovered"
        assert len(client.calls) == 2
        # Same key retried, not rotated.
        assert client.calls[0]["headers"]["x-goog-api-key"] == "k1"
        assert client.calls[1]["headers"]["x-goog-api-key"] == "k1"

    def test_rotates_to_next_key_after_persistent_503(self, monkeypatch, proxy_pool):
        """A 503 is often per-project, so another key can succeed immediately.

        The bug this covers: 503 was missing from ROTATE_STATUSES, so every
        request stayed pinned to one key and the document failed forever.
        """
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(
            monkeypatch,
            [
                FakeResponse(503),  # key #1 first try
                FakeResponse(503),  # key #1 retry
                FakeResponse(200, b"ok"),  # key #2
            ],
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        assert resp.status_code == 200
        assert client.calls[2]["headers"]["x-goog-api-key"] == "k2"

    def test_503_tries_every_key(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(monkeypatch, [FakeResponse(503) for _ in range(6)])
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        keys_used = [c["headers"]["x-goog-api-key"] for c in client.calls]
        # Each key is tried (retry + rotate); all three must be attempted.
        assert {"k1", "k2", "k3"} <= set(keys_used)
        assert resp.status_code == 503

    def test_503_does_not_park_the_key(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        install_client(monkeypatch, [FakeResponse(503) for _ in range(6)])
        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/gemini-3.8-flash:generateContent", json={})

        # Capacity errors are transient, so nothing is out for the day.
        assert proxy_pool.snapshot()["buckets"]["generation:gemini-3.8-flash"]["exhausted"] == []

    def test_transport_error_moves_to_next_key(self, monkeypatch, proxy_pool):
        class Failing(FakeClient):
            async def request(self, method, url, **kwargs):
                self.calls.append(kwargs)
                if len(self.calls) == 1:
                    raise keypool.httpx.ConnectError("boom")
                return FakeResponse(200, b"ok")

        client = Failing([])
        monkeypatch.setattr(keypool.httpx, "AsyncClient", lambda **kw: client)
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={})

        assert resp.status_code == 200
        assert client.calls[1]["headers"]["x-goog-api-key"] == "k2"

    def test_transport_error_during_503_retry_moves_on(self, monkeypatch, proxy_pool):
        class FailOnRetry(FakeClient):
            async def request(self, method, url, **kwargs):
                self.calls.append(kwargs)
                if len(self.calls) == 1:
                    return FakeResponse(503)
                if len(self.calls) == 2:
                    raise keypool.httpx.ConnectError("boom on retry")
                return FakeResponse(200, b"ok")

        client = FailOnRetry([])
        monkeypatch.setattr(keypool.httpx, "AsyncClient", lambda **kw: client)
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={})

        assert resp.status_code == 200
        # key #1 attempted twice (503 + failed retry), then key #2 succeeds.
        assert client.calls[2]["headers"]["x-goog-api-key"] == "k2"

    def test_all_transport_errors_returns_503(self, monkeypatch, proxy_pool):
        class AlwaysFailing(FakeClient):
            async def request(self, method, url, **kwargs):
                raise keypool.httpx.ConnectError("boom")

        monkeypatch.setattr(
            keypool.httpx,
            "AsyncClient",
            lambda **kw: AlwaysFailing([]),
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={})

        assert resp.status_code == 503
        assert "all keys failed" in resp.json()["error"]


async def _no_sleep(_seconds):
    return None


class TestModelFallback:
    def test_falls_back_when_primary_fails_all_keys(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """3 keys x 503 then the next model succeeds."""
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        responses = [FakeResponse(503) for _ in range(6)]  # 3 keys x retry
        responses.append(FakeResponse(200, b"from-alt-one"))
        client = install_client(monkeypatch, responses)

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/primary-model:generateContent", json={})

        assert resp.status_code == 200
        assert resp.content == b"from-alt-one"
        # The url of the successful call points at the fallback model.
        assert "alt-one" in client.calls[-1]["url"]
        assert keypool._last_used["generation"] == "alt-one"

    def test_walks_the_whole_chain(self, monkeypatch, proxy_pool, fallback_models):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        # primary: 6 failures, alt-one: 6 failures, alt-two: success
        responses = [FakeResponse(503) for _ in range(12)]
        responses.append(FakeResponse(200, b"ok-alt-two"))
        client = install_client(monkeypatch, responses)

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/primary-model:generateContent", json={})

        assert resp.status_code == 200
        assert "alt-two" in client.calls[-1]["url"]
        assert keypool._last_used["generation"] == "alt-two"

    def test_non_primary_model_does_not_fall_back(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """Title generation must never be served by a vision model."""
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        responses = [FakeResponse(503) for _ in range(6)]
        client = install_client(monkeypatch, responses)

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-3.5-flash-lite:generateContent", json={})

        assert resp.status_code == 503
        # Every attempt stayed on the requested model.
        assert all(
            "gemini-3.5-flash-lite" in call["url"] for call in client.calls
        )
        assert all("alt-one" not in call["url"] for call in client.calls)

    def test_embeddings_do_not_fall_back(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(
            monkeypatch, [FakeResponse(429, DAILY), FakeResponse(429, DAILY), FakeResponse(429, DAILY)]
        )
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-embedding-2:embedContent", json={})

        assert resp.status_code == 429
        assert all("embedding" in call["url"] for call in client.calls)

    def test_all_models_failing_returns_last_error(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(monkeypatch, [FakeResponse(503) for _ in range(30)])

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/primary-model:generateContent", json={})

        assert resp.status_code == 503
        urls = [call["url"] for call in client.calls]
        assert any("primary-model" in u for u in urls)
        assert any("alt-one" in u for u in urls)
        assert any("alt-two" in u for u in urls)

    def test_quota_exhaustion_falls_through_to_next_model(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """All keys out of primary quota must use the next model's fresh bucket."""
        for idx in range(3):
            proxy_pool.mark_exhausted("generation:primary-model", idx)

        client = install_client(monkeypatch, [FakeResponse(200, b"alt")])
        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/primary-model:generateContent", json={})

        assert resp.status_code == 200
        assert "alt-one" in client.calls[0]["url"]
        # The primary bucket stayed exhausted; the fallback bucket was used.
        snap = proxy_pool.snapshot()["buckets"]
        assert snap["generation:primary-model"]["exhausted"] == [1, 2, 3]

    def test_no_key_retried_twice_across_models(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """Each model gets its own full key rotation."""
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        responses = [FakeResponse(503) for _ in range(30)]
        client = install_client(monkeypatch, responses)

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        keys_on_primary = [
            call["headers"]["x-goog-api-key"]
            for call in client.calls
            if "primary-model" in call["url"]
        ]
        keys_on_alt = [
            call["headers"]["x-goog-api-key"]
            for call in client.calls
            if "alt-one" in call["url"]
        ]
        assert set(keys_on_primary) == {"k1", "k2", "k3"}
        assert set(keys_on_alt) == {"k1", "k2", "k3"}


class TestEmptyCandidate:
    """A 200 with no content must advance the model chain, not end the request.

    paperless-gpt fails the page outright on such a response, and the chain
    never reached the next model — measured on doc 51, where 3.6-flash answered
    empty and 3.5-flash was never tried even though it transcribes the page.
    """

    def _resp(self, payload, status=200, content_type="application/json"):
        import json as _json

        return FakeResponse(
            status,
            _json.dumps(payload).encode(),
            {"content-type": content_type},
        )

    def test_real_text_is_not_empty(self):
        resp = self._resp(
            {"candidates": [{"content": {"parts": [{"text": "COURT FEE"}]}}]}
        )
        assert keypool.empty_candidate(resp) == (False, "")

    def test_empty_part_list_is_empty(self):
        resp = self._resp({"candidates": [{"content": {"parts": []}}]})
        empty, finish = keypool.empty_candidate(resp)
        assert empty is True

    def test_whitespace_only_text_is_empty(self):
        resp = self._resp(
            {"candidates": [{"content": {"parts": [{"text": "   \n\t "}]}}]}
        )
        assert keypool.empty_candidate(resp)[0] is True

    def test_missing_content_is_empty(self):
        resp = self._resp({"candidates": [{}]})
        assert keypool.empty_candidate(resp)[0] is True

    def test_empty_candidates_list_is_empty(self):
        resp = self._resp({"candidates": []})
        assert keypool.empty_candidate(resp)[0] is True

    def test_finish_reason_is_reported(self):
        resp = self._resp(
            {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]}
        )
        empty, finish = keypool.empty_candidate(resp)
        assert empty is True
        assert finish == "MAX_TOKENS"

    def test_function_call_counts_as_content(self):
        resp = self._resp(
            {"candidates": [{"content": {"parts": [{"functionCall": {"name": "x"}}]}}]}
        )
        assert keypool.empty_candidate(resp)[0] is False

    def test_inline_data_counts_as_content(self):
        resp = self._resp(
            {"candidates": [{"content": {"parts": [{"inlineData": {"data": "abc"}}]}}]}
        )
        assert keypool.empty_candidate(resp)[0] is False

    def test_second_candidate_with_text_is_not_empty(self):
        resp = self._resp(
            {
                "candidates": [
                    {"content": {"parts": []}},
                    {"content": {"parts": [{"text": "ok"}]}},
                ]
            }
        )
        assert keypool.empty_candidate(resp)[0] is False

    def test_embedding_body_has_no_candidates_key(self):
        """Embeddings must never be read as empty."""
        resp = self._resp({"embedding": {"values": [0.1, 0.2]}})
        assert keypool.empty_candidate(resp) == (False, "")

    def test_non_json_content_type_is_ignored(self):
        resp = FakeResponse(200, b"not json", {"content-type": "text/plain"})
        assert keypool.empty_candidate(resp) == (False, "")

    def test_unparsable_json_is_ignored(self):
        resp = FakeResponse(200, b"{broken", {"content-type": "application/json"})
        assert keypool.empty_candidate(resp) == (False, "")

    def test_non_200_is_ignored(self):
        resp = self._resp({"candidates": []}, status=503)
        assert keypool.empty_candidate(resp) == (False, "")

    def test_json_list_body_is_ignored(self):
        resp = FakeResponse(200, b"[1,2,3]", {"content-type": "application/json"})
        assert keypool.empty_candidate(resp) == (False, "")

    def test_non_dict_candidate_is_tolerated(self):
        resp = self._resp({"candidates": ["nope"]})
        assert keypool.empty_candidate(resp)[0] is True


class TestEmptyCandidateFallback:
    def _json(self, payload):
        import json as _json

        return FakeResponse(200, _json.dumps(payload).encode())

    def test_empty_primary_advances_to_next_model(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(
            monkeypatch,
            [
                self._json({"candidates": [{"content": {"parts": []}}]}),
                self._json({"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}),
            ],
        )

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/primary-model:generateContent", json={})

        assert resp.status_code == 200
        assert b"OK" in resp.content
        assert "alt-one" in client.calls[-1]["url"]
        assert keypool._last_used["generation"] == "alt-one"

    def test_empty_does_not_rotate_keys(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """An empty answer is (model, page), not a key fault: one call per model."""
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(
            monkeypatch,
            [
                self._json({"candidates": []}),
                self._json({"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}),
            ],
        )

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        primary_calls = [x for x in client.calls if "primary-model" in x["url"]]
        assert len(primary_calls) == 1, "must not retry other keys on an empty answer"
        snap = proxy_pool.snapshot()["buckets"]
        assert snap["generation:primary-model"]["exhausted"] == []

    def test_empty_everywhere_returns_last_and_sets_no_last_used(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        install_client(
            monkeypatch,
            [self._json({"candidates": []}) for _ in range(3)],
        )

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/primary-model:generateContent", json={})

        assert resp.status_code == 200
        assert "generation" not in keypool._last_used

    def test_single_model_chain_is_unchanged(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """The title model has no chain, so behaviour must match today's."""
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        client = install_client(
            monkeypatch,
            [self._json({"candidates": []})],
        )

        with TestClient(keypool.app) as c:
            resp = c.post(
                "/v1beta/models/gemini-3.5-flash-lite:generateContent", json={}
            )

        assert resp.status_code == 200
        assert all("gemini-3.5-flash-lite" in x["url"] for x in client.calls)
        assert "generation" not in keypool._last_used

    def test_embedding_without_candidates_still_succeeds(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        install_client(
            monkeypatch,
            [self._json({"embedding": {"values": [0.1]}})],
        )

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/gemini-embedding-2:embedContent", json={})

        assert resp.status_code == 200
        assert keypool._last_used["embedding"] == "gemini-embedding-2"


class TestHealthVision:
    def test_reports_primary_fallback_and_last_used(
        self, monkeypatch, keys_file, fallback_models
    ):
        monkeypatch.setattr(keypool.pool, "path", keys_file("k1"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)
        monkeypatch.setattr(keypool, "_last_used", {"generation": "alt-one"})

        with TestClient(keypool.app) as client:
            body = client.get("/health").json()

        assert body["vision"]["primary"] == "primary-model"
        assert body["vision"]["fallback"] == ["alt-one", "alt-two"]
        assert body["vision"]["last_used"] == "alt-one"

    def test_no_models_file_reports_empty(self, monkeypatch, keys_file):
        monkeypatch.setattr(keypool.pool, "path", keys_file("k1"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)
        monkeypatch.setattr(
            keypool, "model_list", keypool.ModelList("/nonexistent/models.api")
        )
        with TestClient(keypool.app) as client:
            body = client.get("/health").json()

        assert body["vision"]["primary"] is None
        assert body["vision"]["fallback"] == []

    def test_reports_last_ocr(self, monkeypatch, keys_file, fallback_models):
        monkeypatch.setattr(keypool.pool, "path", keys_file("k1"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)
        monkeypatch.setattr(keypool, "_last_vision", "alt-one")

        with TestClient(keypool.app) as client:
            body = client.get("/health").json()

        assert body["vision"]["last_ocr"] == "alt-one"


class TestOcrVsTitleAttribution:
    """The pipeline page shows "OCR model", so a title call must not claim it.

    paperless-gpt runs OCR then a title a second later, both as generateContent
    on the same quota line. Sharing one slot made the page report the *title*
    model as the OCR model — seen live as "gemini-3.5-flash-lite (fallback)"
    after three documents whose OCR had actually been served by 3.6-flash.
    """

    def _json(self, payload):
        import json as _json

        return FakeResponse(200, _json.dumps(payload).encode())

    def test_title_call_does_not_overwrite_ocr_model(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        monkeypatch.setattr(keypool, "_last_vision", None)
        text = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
        install_client(monkeypatch, [self._json(text), self._json(text)])

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})
            c.post("/v1beta/models/title-model:generateContent", json={})

        assert keypool._last_vision == "primary-model"
        assert keypool._last_used["generation"] == "title-model"

    def test_fallback_model_is_recorded_as_ocr_model(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """When the chain substitutes, the substitute is the OCR model.

        All three keys must fail on the primary first: a 503 rotates keys before
        it advances the model, so one failing key is not enough.
        """
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        monkeypatch.setattr(keypool, "_last_vision", None)
        busy = FakeResponse(503, b'{"error":{"status":"UNAVAILABLE"}}')
        install_client(
            monkeypatch,
            [
                *(busy for _ in range(6)),  # 3 keys, one retry each
                self._json({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
            ],
        )

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        assert keypool._last_vision == "alt-one"

    def test_embedding_never_sets_ocr_model(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool, "_last_vision", None)
        install_client(
            monkeypatch, [self._json({"embedding": {"values": [0.1]}})]
        )

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/gemini-embedding-2:embedContent", json={})

        assert keypool._last_vision is None

    def test_no_models_file_means_no_ocr_attribution(
        self, monkeypatch, proxy_pool
    ):
        """Without a models file there is no primary, so nothing is OCR."""
        monkeypatch.setattr(keypool, "_last_vision", None)
        install_client(
            monkeypatch,
            [self._json({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})],
        )

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        assert keypool._last_vision is None


class TestModelAndKeyAttribution:
    """The pipeline records which model AND key served each run.

    The model is only knowable here (paperless-gpt reports the configured one),
    and the key index is the only way to trace a quota problem to a project.
    """

    def _json(self, payload):
        import json as _json

        return FakeResponse(200, _json.dumps(payload).encode())

    TEXT = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    def test_ocr_records_model_and_key(self, monkeypatch, proxy_pool, fallback_models):
        install_client(monkeypatch, [self._json(self.TEXT)])

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        assert keypool._last_vision == "primary-model"
        assert keypool._last_vision_key == 1
        assert keypool._last_title is None
        assert keypool._last_title_key is None

    def test_title_records_model_and_key(self, monkeypatch, proxy_pool, fallback_models):
        install_client(monkeypatch, [self._json(self.TEXT)])

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/title-model:generateContent", json={})

        assert keypool._last_title == "title-model"
        assert keypool._last_title_key == 1
        assert keypool._last_vision is None
        assert keypool._last_vision_key is None

    def test_key_index_follows_rotation(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        """A rotated request records the key that actually served it, not #1."""
        install_client(
            monkeypatch,
            [FakeResponse(429, DAILY), self._json(self.TEXT)],
        )

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        assert keypool._last_vision_key == 2

    def test_fallback_model_records_its_own_key(
        self, monkeypatch, proxy_pool, fallback_models
    ):
        monkeypatch.setattr(keypool.asyncio, "sleep", _no_sleep)
        busy = FakeResponse(503, b'{"error":{"status":"UNAVAILABLE"}}')
        install_client(
            monkeypatch,
            [*(busy for _ in range(6)), self._json(self.TEXT)],
        )

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/primary-model:generateContent", json={})

        assert keypool._last_vision == "alt-one"
        assert keypool._last_vision_key == 1

    def test_embedding_records_neither(self, monkeypatch, proxy_pool, fallback_models):
        install_client(monkeypatch, [self._json({"embedding": {"values": [0.1]}})])

        with TestClient(keypool.app) as c:
            c.post("/v1beta/models/gemini-embedding-2:embedContent", json={})

        assert keypool._last_key == {"embedding": 1}
        assert keypool._last_vision is None
        assert keypool._last_title is None


class TestHealthVisionKeys:
    def test_reports_title_and_keys(self, monkeypatch, keys_file, fallback_models):
        monkeypatch.setattr(keypool.pool, "path", keys_file("k1"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)
        monkeypatch.setattr(keypool, "_last_vision", "primary-model")
        monkeypatch.setattr(keypool, "_last_title", "title-model")
        monkeypatch.setattr(keypool, "_last_vision_key", 2)
        monkeypatch.setattr(keypool, "_last_title_key", 3)

        with TestClient(keypool.app) as client:
            body = client.get("/health").json()

        assert body["vision"]["last_ocr"] == "primary-model"
        assert body["vision"]["last_title"] == "title-model"
        assert body["vision"]["last_ocr_key"] == 2
        assert body["vision"]["last_title_key"] == 3


class TestCallerToken:
    """When KEYPOOL_TOKEN is set, callers must present it or be rejected."""

    def test_disabled_by_default(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool, "KEYPOOL_TOKEN", "")
        install_client(monkeypatch, [FakeResponse(200)])

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={})

        assert resp.status_code == 200

    def test_missing_token_is_401(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool, "KEYPOOL_TOKEN", "s3cret")
        install_client(monkeypatch, [])

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent", json={})

        assert resp.status_code == 401
        assert "token" in resp.json()["error"]

    def test_wrong_token_is_401(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool, "KEYPOOL_TOKEN", "s3cret")
        install_client(monkeypatch, [])

        with TestClient(keypool.app) as c:
            resp = c.post(
                "/v1beta/models/x:generateContent",
                headers={"x-goog-api-key": "nope"},
                json={},
            )

        assert resp.status_code == 401

    def test_header_token_allowed(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool, "KEYPOOL_TOKEN", "s3cret")
        install_client(monkeypatch, [FakeResponse(200)])

        with TestClient(keypool.app) as c:
            resp = c.post(
                "/v1beta/models/x:generateContent",
                headers={"x-goog-api-key": "s3cret"},
                json={},
            )

        assert resp.status_code == 200

    def test_query_token_allowed(self, monkeypatch, proxy_pool):
        monkeypatch.setattr(keypool, "KEYPOOL_TOKEN", "s3cret")
        install_client(monkeypatch, [FakeResponse(200)])

        with TestClient(keypool.app) as c:
            resp = c.post("/v1beta/models/x:generateContent?key=s3cret", json={})

        assert resp.status_code == 200

    def test_health_stays_open(self, monkeypatch, keys_file):
        monkeypatch.setattr(keypool, "KEYPOOL_TOKEN", "s3cret")
        monkeypatch.setattr(keypool.pool, "path", keys_file("k1"))
        monkeypatch.setattr(keypool.pool, "_mtime", None)

        with TestClient(keypool.app) as c:
            resp = c.get("/health")

        assert resp.status_code == 200


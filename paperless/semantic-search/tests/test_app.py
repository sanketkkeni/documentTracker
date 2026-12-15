"""HTTP-level tests for app.py."""

import pytest
from fastapi.testclient import TestClient

import app as search_app
import db
import indexer


@pytest.fixture()
def client(monkeypatch):
    # Never start the background indexer during tests.
    monkeypatch.setattr(indexer, "start_background", lambda: None)
    with TestClient(search_app.app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clear_allowed_cache():
    """Keep the permitted-document cache from leaking between tests."""
    search_app._allowed_cache.clear()
    yield
    search_app._allowed_cache.clear()


class TestHealth:
    def test_health_ok(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


class TestHome:
    def test_serves_search_page(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]


class TestSearch:
    def test_returns_results_with_urls(self, client, monkeypatch):
        class Emb:
            def embed(self, texts):
                return [[0.1, 0.2]]

        class Conn:
            def close(self):
                pass

        monkeypatch.setattr(search_app, "make_embedder", lambda: Emb())
        monkeypatch.setattr(db, "connect", lambda: Conn())
        monkeypatch.setattr(
            db,
            "search",
            lambda conn, vec, top_k, allowed_docs=None: [
                {"id": 7, "title": "T", "score": 0.9, "snippet": "s"},
            ],
        )
        monkeypatch.setattr(search_app, "PAPERLESS_PUBLIC_URL", "http://localhost:8000")

        resp = client.get("/search", params={"q": "pan card"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        assert body["results"][0]["url"] == "http://localhost:8000/documents/7/details"

    def test_respects_limit(self, client, monkeypatch):
        class Emb:
            def embed(self, texts):
                return [[0.0]]

        class Conn:
            def close(self):
                pass

        monkeypatch.setattr(search_app, "make_embedder", lambda: Emb())
        monkeypatch.setattr(db, "connect", lambda: Conn())
        monkeypatch.setattr(
            db,
            "search",
            lambda conn, vec, top_k, allowed_docs=None: [
                {"id": i, "title": "T", "score": 0.5, "snippet": ""} for i in range(5)
            ],
        )

        resp = client.get("/search", params={"q": "x", "limit": 2})

        assert resp.json()["count"] == 2
        assert len(resp.json()["results"]) == 2

    def test_requires_query(self, client):
        assert client.get("/search").status_code == 422

    def test_rejects_empty_query(self, client):
        assert client.get("/search", params={"q": ""}).status_code == 422

    def test_limit_bounds(self, client):
        assert client.get("/search", params={"q": "x", "limit": 0}).status_code == 422
        assert client.get("/search", params={"q": "x", "limit": 101}).status_code == 422

    def test_closes_connection(self, client, monkeypatch):
        closed = {"v": False}

        class Emb:
            def embed(self, texts):
                return [[0.0]]

        class Conn:
            def close(self):
                closed["v"] = True

        monkeypatch.setattr(search_app, "make_embedder", lambda: Emb())
        monkeypatch.setattr(db, "connect", lambda: Conn())
        monkeypatch.setattr(db, "search", lambda conn, vec, top_k, allowed_docs=None: [])

        client.get("/search", params={"q": "x"})
        assert closed["v"] is True


class TestPipelineRuns:
    def test_returns_runs_and_closes(self, client, monkeypatch):
        closed = {"v": False}

        class Conn:
            def close(self):
                closed["v"] = True

        monkeypatch.setattr(db, "connect", lambda: Conn())
        monkeypatch.setattr(
            db,
            "recent_runs",
            lambda conn, limit: [{"doc_id": 51, "llm_model": "gemini-3.6-flash"}],
        )

        resp = client.get("/pipeline/runs")

        assert resp.status_code == 200
        assert resp.json()["runs"][0]["doc_id"] == 51
        assert closed["v"] is True

    def test_passes_limit(self, client, monkeypatch):
        seen = {}
        monkeypatch.setattr(db, "connect", lambda: type("C", (), {"close": lambda s: None})())
        monkeypatch.setattr(
            db, "recent_runs", lambda conn, limit: seen.update(limit=limit) or []
        )

        client.get("/pipeline/runs", params={"limit": 7})

        assert seen["limit"] == 7

    def test_rejects_out_of_range_limit(self, client):
        assert client.get("/pipeline/runs", params={"limit": 0}).status_code == 422
        assert client.get("/pipeline/runs", params={"limit": 201}).status_code == 422


class TestSessionAuth:
    """The cloud deployment reuses the paperless-ngx session cookie."""

    def test_disabled_by_default(self, client):
        # Local development and tests run without credentials.
        assert client.get("/health").status_code == 200

    def test_rejects_request_without_a_valid_session(self, client, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: False)

        resp = client.get("/health")

        assert resp.status_code == 401
        assert "text/html" in resp.headers["content-type"]
        assert "Sign in required" in resp.text
        assert "/accounts/login/" in resp.text

    def test_allows_request_with_a_valid_session(self, client, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: True)

        assert client.get("/health").status_code == 200

    def test_passes_the_cookie_through_to_the_check(self, client, monkeypatch):
        seen = {}
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(
            search_app,
            "session_is_valid",
            lambda cookie: seen.update(cookie=cookie) or True,
        )

        client.get("/health", headers={"cookie": "sessionid=abc123"})

        assert "sessionid=abc123" in seen["cookie"]


class TestSessionIsValid:
    """session_is_valid asks paperless-ngx whether the cookie is good."""

    class _Resp:
        def __init__(self, status_code):
            self.status_code = status_code

    def test_empty_cookie_is_invalid(self):
        assert search_app.session_is_valid("") is False

    def test_200_means_valid(self, monkeypatch):
        monkeypatch.setattr(search_app.requests, "get", lambda *a, **k: self._Resp(200))
        assert search_app.session_is_valid("sessionid=x") is True

    def test_401_means_invalid(self, monkeypatch):
        monkeypatch.setattr(search_app.requests, "get", lambda *a, **k: self._Resp(401))
        assert search_app.session_is_valid("sessionid=x") is False

    def test_network_error_is_invalid(self, monkeypatch):
        def boom(*a, **k):
            raise search_app.requests.RequestException("unreachable")

        monkeypatch.setattr(search_app.requests, "get", boom)
        assert search_app.session_is_valid("sessionid=x") is False

    def test_queries_the_profile_endpoint(self, monkeypatch):
        seen = {}

        def fake_get(url, headers=None, timeout=None):
            seen["url"] = url
            seen["headers"] = headers
            return self._Resp(200)

        monkeypatch.setattr(search_app.requests, "get", fake_get)
        search_app.session_is_valid("sessionid=x")

        assert seen["url"].endswith("/api/profile/")
        assert seen["headers"]["Cookie"] == "sessionid=x"

    def test_forwards_only_the_sessionid_cookie(self, monkeypatch):
        seen = {}

        def fake_get(url, headers=None, timeout=None):
            seen["cookie"] = headers["Cookie"]
            return self._Resp(200)

        monkeypatch.setattr(search_app.requests, "get", fake_get)
        assert search_app.session_is_valid("theme=dark; sessionid=abc123; other=zzz") is True
        assert seen["cookie"] == "sessionid=abc123"

    def test_missing_sessionid_is_invalid(self, monkeypatch):
        monkeypatch.setattr(
            search_app.requests, "get", lambda *a, **k: self._Resp(200)
        )
        assert search_app.session_is_valid("theme=dark; other=x") is False


class TestFetchProfile:
    """fetch_profile returns the paperless profile, or None when unauthenticated."""

    class _Resp:
        def __init__(self, status_code, body=None):
            self.status_code = status_code
            self._body = body

        def json(self):
            if isinstance(self._body, Exception):
                raise self._body
            return self._body

    def test_empty_cookie(self):
        assert search_app.fetch_profile("") is None

    def test_200_returns_profile(self, monkeypatch):
        monkeypatch.setattr(
            search_app.requests,
            "get",
            lambda *a, **k: self._Resp(200, {"is_superuser": True}),
        )
        assert search_app.fetch_profile("sessionid=x") == {"is_superuser": True}

    def test_401_returns_none(self, monkeypatch):
        monkeypatch.setattr(search_app.requests, "get", lambda *a, **k: self._Resp(401))
        assert search_app.fetch_profile("sessionid=x") is None

    def test_network_error_returns_none(self, monkeypatch):
        def boom(*a, **k):
            raise search_app.requests.RequestException("down")

        monkeypatch.setattr(search_app.requests, "get", boom)
        assert search_app.fetch_profile("sessionid=x") is None

    def test_unreadable_body_becomes_empty_dict(self, monkeypatch):
        monkeypatch.setattr(
            search_app.requests,
            "get",
            lambda *a, **k: self._Resp(200, ValueError("bad")),
        )
        assert search_app.fetch_profile("sessionid=x") == {}

    def test_missing_sessionid_returns_none(self):
        assert search_app.fetch_profile("theme=dark; other=x") is None

    def test_forwards_only_sessionid(self, monkeypatch):
        seen = {}

        def fake_get(url, headers=None, timeout=None):
            seen["cookie"] = headers["Cookie"]
            return self._Resp(200, {"is_superuser": False})

        monkeypatch.setattr(search_app.requests, "get", fake_get)
        search_app.fetch_profile("a=1; sessionid=xyz; b=2")
        assert seen["cookie"] == "sessionid=xyz"


class TestReindex:
    def test_incremental(self, client, monkeypatch):
        calls = {}
        monkeypatch.setattr(
            indexer,
            "index_all",
            lambda force=False: calls.update(force=force) or {"indexed": 1},
        )

        resp = client.post("/reindex")

        assert resp.status_code == 200
        assert calls["force"] is False

    def test_full(self, client, monkeypatch):
        calls = {}
        monkeypatch.setattr(
            indexer,
            "index_all",
            lambda force=False: calls.update(force=force) or {"indexed": 5},
        )

        resp = client.post("/reindex", params={"full": "true"})

        assert resp.status_code == 200
        assert calls["force"] is True

    def test_requires_superuser_when_auth_on(self, client, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: True)
        monkeypatch.setattr(
            search_app, "fetch_profile", lambda cookie: {"is_superuser": False}
        )
        called = {"n": 0}

        def boom(force=False):
            called["n"] += 1
            return {}

        monkeypatch.setattr(indexer, "index_all", boom)

        resp = client.post("/reindex", headers={"cookie": "sessionid=u"})

        assert resp.status_code == 403
        assert called["n"] == 0

    def test_allows_superuser(self, client, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: True)
        monkeypatch.setattr(
            search_app, "fetch_profile", lambda cookie: {"is_superuser": True}
        )
        monkeypatch.setattr(indexer, "index_all", lambda force=False: {"indexed": 2})

        resp = client.post("/reindex", headers={"cookie": "sessionid=u"})

        assert resp.status_code == 200
        assert resp.json()["indexed"] == 2

    def test_forbidden_when_profile_missing(self, client, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: True)
        monkeypatch.setattr(search_app, "fetch_profile", lambda cookie: None)

        resp = client.post("/reindex", headers={"cookie": "sessionid=u"})

        assert resp.status_code == 403


class _Req:
    """Minimal stand-in for a Starlette request (only .state is read)."""

    def __init__(self, cookie=None):
        self.state = type("State", (), {})()
        if cookie is not None:
            self.state.session_cookie = cookie


class TestFetchAllowedDocIds:
    """fetch_allowed_doc_ids asks paperless which ids the session may see."""

    class _Resp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body

        def json(self):
            return self._body

    def test_pages_and_collects_ids(self, monkeypatch):
        pages = {
            "http://pl/api/documents/?fields=id&page_size=100": self._Resp(
                200,
                {
                    "results": [{"id": 1}, {"id": 2}],
                    "next": "http://pl/api/documents/?page=2",
                },
            ),
            "http://pl/api/documents/?page=2": self._Resp(
                200, {"results": [{"id": 3}], "next": None}
            ),
        }
        monkeypatch.setattr(search_app, "PAPERLESS_BASE_URL", "http://pl")
        monkeypatch.setattr(
            search_app.requests,
            "get",
            lambda url, headers=None, timeout=None: pages[url],
        )

        assert search_app.fetch_allowed_doc_ids("sessionid=x") == {1, 2, 3}

    def test_non_200_fails_closed(self, monkeypatch):
        monkeypatch.setattr(search_app, "PAPERLESS_BASE_URL", "http://pl")
        monkeypatch.setattr(
            search_app.requests, "get", lambda *a, **k: self._Resp(500, {})
        )
        assert search_app.fetch_allowed_doc_ids("c") == set()

    def test_network_error_fails_closed(self, monkeypatch):
        def boom(*a, **k):
            raise search_app.requests.RequestException("down")

        monkeypatch.setattr(search_app.requests, "get", boom)
        assert search_app.fetch_allowed_doc_ids("c") == set()


class TestAllowedDocIds:
    """allowed_doc_ids decides whether filtering applies and caches the set."""

    def test_none_when_auth_disabled(self, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", False)
        assert search_app.allowed_doc_ids(_Req("sessionid=x")) is None

    def test_empty_cookie_yields_empty_set(self, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        assert search_app.allowed_doc_ids(_Req("")) == set()

    def test_returns_cached_set(self, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        calls = {"n": 0}

        def fake(cookie):
            calls["n"] += 1
            return {1, 2}

        monkeypatch.setattr(search_app, "fetch_allowed_doc_ids", fake)

        assert search_app.allowed_doc_ids(_Req("sessionid=z")) == {1, 2}
        assert search_app.allowed_doc_ids(_Req("sessionid=z")) == {1, 2}
        assert calls["n"] == 1

    def test_refetches_after_ttl(self, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "_ALLOWED_TTL", -1.0)
        calls = {"n": 0}

        def fake(cookie):
            calls["n"] += 1
            return {1}

        monkeypatch.setattr(search_app, "fetch_allowed_doc_ids", fake)

        search_app.allowed_doc_ids(_Req("sessionid=z"))
        search_app.allowed_doc_ids(_Req("sessionid=z"))

        assert calls["n"] == 2

    def test_cache_capacity_is_bounded(self, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "fetch_allowed_doc_ids", lambda cookie: {1})

        for i in range(66):
            search_app.allowed_doc_ids(_Req(f"sessionid={i}"))

        # The 66th insert clears the map first, so it never grows past 65.
        assert len(search_app._allowed_cache) == 1


class TestSearchPermissionFilter:
    """The search endpoint must pass the caller's permitted ids to the query."""

    class _Emb:
        def embed(self, texts):
            return [[0.1]]

    class _Conn:
        def close(self):
            pass

    def _auth_on(self, monkeypatch, allowed):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: True)
        monkeypatch.setattr(
            search_app, "fetch_allowed_doc_ids", lambda cookie: allowed
        )

    def test_passes_allowed_docs_to_search(self, client, monkeypatch):
        seen = {}

        def fake_search(conn, vec, top_k, allowed_docs=None):
            seen["allowed"] = allowed_docs
            return []

        self._auth_on(monkeypatch, {7, 3})
        monkeypatch.setattr(search_app, "make_embedder", lambda: self._Emb())
        monkeypatch.setattr(db, "connect", lambda: self._Conn())
        monkeypatch.setattr(db, "search", fake_search)

        client.get("/search", params={"q": "x"}, headers={"cookie": "sessionid=abc"})

        assert seen["allowed"] == [3, 7]

    def test_empty_allowed_skips_embedding(self, client, monkeypatch):
        self._auth_on(monkeypatch, set())

        def boom():
            raise AssertionError("must not embed when nothing is permitted")

        monkeypatch.setattr(search_app, "make_embedder", boom)

        resp = client.get(
            "/search", params={"q": "x"}, headers={"cookie": "sessionid=abc"}
        )

        assert resp.status_code == 200
        assert resp.json() == {"query": "x", "count": 0, "results": []}


class TestPipelinePermissionFilter:
    """The pipeline views must not expose documents a user cannot open."""

    def _auth_on(self, monkeypatch, allowed):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", True)
        monkeypatch.setattr(search_app, "session_is_valid", lambda cookie: True)
        monkeypatch.setattr(
            search_app, "fetch_allowed_doc_ids", lambda cookie: allowed
        )

    def test_status_hides_unpermitted_documents(self, client, monkeypatch):
        self._auth_on(monkeypatch, {1})
        monkeypatch.setattr(
            search_app.pipeline,
            "status",
            lambda: {
                "checked_at": "t",
                "error": None,
                "counts": {"ocr": 1, "title": 1, "queued": 0, "failed": 0, "done": 0},
                "averages": {},
                "documents": [
                    {"id": 1, "phase": "ocr"},
                    {"id": 2, "phase": "title"},
                ],
                "vision": None,
            },
        )

        body = client.get("/pipeline/status", headers={"cookie": "sessionid=a"}).json()

        assert [d["id"] for d in body["documents"]] == [1]
        assert body["counts"]["ocr"] == 1
        assert body["counts"]["title"] == 0

    def test_status_unfiltered_when_auth_off(self, client, monkeypatch):
        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", False)
        monkeypatch.setattr(
            search_app.pipeline,
            "status",
            lambda: {
                "checked_at": "t",
                "error": None,
                "counts": {"ocr": 1},
                "averages": {},
                "documents": [{"id": 1, "phase": "ocr"}, {"id": 2, "phase": "ocr"}],
                "vision": None,
            },
        )

        body = client.get("/pipeline/status").json()

        assert [d["id"] for d in body["documents"]] == [1, 2]

    def test_runs_hide_unpermitted_documents(self, client, monkeypatch):
        class Conn:
            def close(self):
                pass

        self._auth_on(monkeypatch, {1})
        monkeypatch.setattr(db, "connect", lambda: Conn())
        monkeypatch.setattr(
            db, "recent_runs", lambda conn, limit: [{"doc_id": 1}, {"doc_id": 2}]
        )

        body = client.get("/pipeline/runs", headers={"cookie": "sessionid=a"}).json()

        assert [r["doc_id"] for r in body["runs"]] == [1]

    def test_runs_unfiltered_when_auth_off(self, client, monkeypatch):
        class Conn:
            def close(self):
                pass

        monkeypatch.setattr(search_app, "REQUIRE_SESSION_AUTH", False)
        monkeypatch.setattr(db, "connect", lambda: Conn())
        monkeypatch.setattr(
            db, "recent_runs", lambda conn, limit: [{"doc_id": 1}, {"doc_id": 2}]
        )

        body = client.get("/pipeline/runs").json()

        assert [r["doc_id"] for r in body["runs"]] == [1, 2]

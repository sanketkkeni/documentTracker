"""Unit tests for indexer.py — chunking, fetching, and the indexing pass."""

import pytest

import db
import indexer


class TestChunkText:
    def test_empty_returns_empty_list(self):
        assert indexer.chunk_text("", 100, 10) == []

    def test_whitespace_only_returns_empty_list(self):
        assert indexer.chunk_text("   \n\t  ", 100, 10) == []

    def test_none_returns_empty_list(self):
        assert indexer.chunk_text(None, 100, 10) == []

    def test_collapses_internal_whitespace(self):
        assert indexer.chunk_text("a   b\n\nc", 100, 10) == ["a b c"]

    def test_short_text_single_chunk(self):
        assert indexer.chunk_text("hello", 100, 10) == ["hello"]

    def test_exact_size_single_chunk(self):
        text = "x" * 100
        assert indexer.chunk_text(text, 100, 10) == [text]

    def test_one_over_size_splits(self):
        text = "x" * 101
        chunks = indexer.chunk_text(text, 100, 10)
        assert len(chunks) == 2
        assert all(len(c) <= 100 for c in chunks)

    def test_overlap_is_applied(self):
        text = "".join(str(i % 10) for i in range(250))
        chunks = indexer.chunk_text(text, 100, 10)
        # step = 100 - 10 = 90
        assert chunks[0] == text[0:100]
        assert chunks[1] == text[90:190]
        assert chunks[2] == text[180:250]

    def test_zero_overlap_is_contiguous(self):
        text = "abcdefghij"
        chunks = indexer.chunk_text(text, 5, 0)
        assert chunks == ["abcde", "fghij"]

    def test_overlap_larger_than_size_does_not_hang(self):
        # step is clamped to >= 1
        chunks = indexer.chunk_text("x" * 20, 5, 99)
        assert len(chunks) == 20

    def test_covers_entire_text(self):
        text = " ".join(f"w{i}" for i in range(200))
        chunks = indexer.chunk_text(text, 50, 5)
        assert chunks[0].startswith("w0")
        assert chunks[-1].endswith("w199")


class TestFetchDocuments:
    def test_pages_until_next_is_null(self, monkeypatch):
        calls = []

        class Resp:
            def __init__(self, body):
                self._body = body

            def raise_for_status(self):
                pass

            def json(self):
                return self._body

        def fake_get(url, headers=None, timeout=None):
            calls.append(url)
            if "page=1" in url:
                return Resp(
                    {"results": [{"id": 1}], "next": "http://x/?page=2"},
                )
            return Resp({"results": [{"id": 2}], "next": None})

        monkeypatch.setattr(indexer.requests, "get", fake_get)
        docs = indexer.fetch_documents()

        assert [d["id"] for d in docs] == [1, 2]
        assert len(calls) == 2

    def test_stops_when_results_empty(self, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"results": [], "next": "http://x/?page=2"}

        monkeypatch.setattr(indexer.requests, "get", lambda *a, **k: Resp())
        assert indexer.fetch_documents() == []

    def test_sends_auth_header(self, monkeypatch):
        captured = {}

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"results": [], "next": None}

        def fake_get(url, headers=None, timeout=None):
            captured["headers"] = headers
            return Resp()

        monkeypatch.setattr(indexer, "PAPERLESS_API_TOKEN", "tok123")
        monkeypatch.setattr(indexer.requests, "get", fake_get)
        indexer.fetch_documents()

        assert captured["headers"] == {"Authorization": "Token tok123"}


class TestStatus:
    def test_status_is_a_copy(self):
        snap = indexer.status()
        snap["indexed"] = 999
        assert indexer.status().get("indexed") != 999


class FakeEmbedder:
    def __init__(self, dim=2):
        self.dim = dim
        self.seen = []

    def embed(self, texts):
        self.seen.extend(texts)
        return [[0.1] * self.dim for _ in texts]


@pytest.fixture()
def fake_backend(monkeypatch):
    """Stub out db + embedder so index_all runs without Postgres."""
    state = {
        "known": {},
        "docs": [],
        "deleted": [],
        "upserted": [],
        "chunks": {},
        "total": 0,
    }

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr(db, "connect", lambda: Conn())
    monkeypatch.setattr(db, "init_schema", lambda conn: None)
    monkeypatch.setattr(indexer, "_schema_ready", False)
    monkeypatch.setattr(
        db, "get_indexed_modified_map", lambda conn: dict(state["known"])
    )
    monkeypatch.setattr(
        db, "replace_document_chunks",
        lambda conn, doc_id, title, chunks, embs: state["chunks"].__setitem__(
            doc_id, (title, chunks, embs)
        ),
    )
    monkeypatch.setattr(
        db, "upsert_document",
        lambda conn, doc_id, title, modified: state["upserted"].append(
            (doc_id, title, modified)
        ),
    )
    monkeypatch.setattr(
        db, "delete_document",
        lambda conn, doc_id: state["deleted"].append(doc_id),
    )
    monkeypatch.setattr(db, "count_documents", lambda conn: state["total"])
    monkeypatch.setattr(indexer, "fetch_documents", lambda: list(state["docs"]))

    embedder = FakeEmbedder()
    monkeypatch.setattr(indexer, "make_embedder", lambda: embedder)

    return state, embedder


class TestIndexAll:
    def test_indexes_new_document(self, fake_backend):
        state, embedder = fake_backend
        state["docs"] = [
            {"id": 1, "title": "T", "content": "hello", "modified": "2026-01-01T00:00:00"},
        ]
        state["total"] = 1

        result = indexer.index_all()

        assert result["indexed"] == 1
        assert result["documents"] == 1
        assert state["upserted"][0][0] == 1
        assert 1 in state["chunks"]

    def test_skips_unchanged_document(self, fake_backend):
        state, _ = fake_backend
        state["docs"] = [
            {"id": 1, "title": "T", "content": "hello", "modified": "2026-01-01T00:00:00"},
        ]
        state["known"] = {1: "2026-01-01T00:00:00.000000"}

        result = indexer.index_all()

        assert result["indexed"] == 0
        assert state["upserted"] == []

    def test_force_reindexes_unchanged(self, fake_backend):
        state, _ = fake_backend
        state["docs"] = [
            {"id": 1, "title": "T", "content": "hello", "modified": "2026-01-01T00:00:00"},
        ]
        state["known"] = {1: "2026-01-01T00:00:00.000000"}

        result = indexer.index_all(force=True)

        assert result["indexed"] == 1

    def test_prunes_documents_deleted_from_paperless(self, fake_backend):
        state, _ = fake_backend
        state["docs"] = []
        state["known"] = {42: "2026-01-01T00:00:00.000000"}

        indexer.index_all()

        assert state["deleted"] == [42]

    def test_initialises_schema_once_per_process(self, fake_backend, monkeypatch):
        state, _ = fake_backend
        calls = {"n": 0}

        def counting(conn):
            calls["n"] += 1

        monkeypatch.setattr(db, "init_schema", counting)
        state["docs"] = []
        indexer.index_all()
        indexer.index_all()

        assert calls["n"] == 1

    def test_empty_content_removes_document(self, fake_backend):
        state, _ = fake_backend
        state["docs"] = [{"id": 3, "title": "", "content": "", "modified": None}]

        indexer.index_all()

        assert state["deleted"] == [3]
        assert state["upserted"] == []

    def test_records_error_without_raising(self, fake_backend, monkeypatch):
        state, _ = fake_backend

        def boom():
            raise RuntimeError("paperless down")

        monkeypatch.setattr(indexer, "fetch_documents", boom)

        result = indexer.index_all()

        assert "paperless down" in result["error"]

    def test_concurrent_run_is_skipped(self, fake_backend):
        state, _ = fake_backend
        # Simulate another pass holding the lock.
        indexer._lock.acquire()
        try:
            result = indexer.index_all()
        finally:
            indexer._lock.release()

        assert "error" in result or result["indexed"] == 0

    def test_lock_released_after_error(self, fake_backend, monkeypatch):
        def boom():
            raise RuntimeError("fail")

        monkeypatch.setattr(indexer, "fetch_documents", boom)
        indexer.index_all()

        # A second pass must be able to acquire the lock.
        assert indexer._lock.acquire(blocking=False) is True
        indexer._lock.release()

    def test_status_updated_after_pass(self, fake_backend):
        state, _ = fake_backend
        state["docs"] = [
            {"id": 1, "title": "T", "content": "hi", "modified": None},
        ]
        indexer.index_all()

        assert indexer.status()["at"] is not None
        assert indexer.status()["error"] is None


class TestBackgroundLoop:
    def test_run_forever_sleeps_between_passes(self, monkeypatch):
        passes = []

        def fake_index():
            passes.append(1)

        def fake_sleep(seconds):
            passes.append(("sleep", seconds))
            if len(passes) >= 4:
                raise KeyboardInterrupt

        monkeypatch.setattr(indexer, "index_all", fake_index)
        monkeypatch.setattr(indexer.time, "sleep", fake_sleep)
        monkeypatch.setattr(indexer, "INDEX_INTERVAL", 300)

        with pytest.raises(KeyboardInterrupt):
            indexer.run_forever()

        assert passes[0] == 1
        assert passes[1] == ("sleep", 300)

    def test_start_background_starts_daemon_thread(self, monkeypatch):
        started = {}

        class FakeThread:
            def __init__(self, target=None, daemon=None, name=None):
                started["target"] = target
                started["daemon"] = daemon
                started["name"] = name

            def start(self):
                started["started"] = True

        monkeypatch.setattr(indexer.threading, "Thread", FakeThread)
        indexer.start_background()

        assert started["started"] is True
        assert started["daemon"] is True
        assert started["name"] == "indexer"
        assert started["target"] is indexer.run_forever

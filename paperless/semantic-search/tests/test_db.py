"""Unit tests for db.py — timestamp normalization and chunk storage calls."""

from datetime import datetime, timedelta, timezone

import pytest

import db


class TestNormalizeModified:
    def test_none(self):
        assert db.normalize_modified(None) is None

    def test_offset_iso_string(self):
        # paperless-ngx returns this shape.
        assert (
            db.normalize_modified("2026-11-29T13:36:51.143366+05:30")
            == "2026-11-29T08:06:51.143366"
        )

    def test_z_suffix(self):
        assert db.normalize_modified("2026-11-29T08:06:51Z") == "2026-11-29T08:06:51.000000"

    def test_naive_iso_string_is_utc(self):
        assert db.normalize_modified("2026-11-29T08:06:51") == "2026-11-29T08:06:51.000000"

    def test_aware_datetime(self):
        dt = datetime(2026, 11, 29, 13, 36, 51, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        assert db.normalize_modified(dt) == "2026-11-29T08:06:51.000000"

    def test_naive_datetime_treated_as_utc(self):
        dt = datetime(2026, 11, 29, 8, 6, 51)
        assert db.normalize_modified(dt) == "2026-11-29T08:06:51.000000"

    def test_utc_datetime(self):
        dt = datetime(2026, 11, 29, 8, 6, 51, tzinfo=timezone.utc)
        assert db.normalize_modified(dt) == "2026-11-29T08:06:51.000000"

    def test_unparseable_string_passes_through(self):
        assert db.normalize_modified("not-a-date") == "not-a-date"

    def test_other_type_is_stringified(self):
        assert db.normalize_modified(12345) == "12345"

    def test_string_and_datetime_converge(self):
        """The whole point: both representations must compare equal."""
        from_str = db.normalize_modified("2026-11-29T13:36:51.143366+05:30")
        from_dt = db.normalize_modified(
            datetime(2026, 11, 29, 8, 6, 51, 143366, tzinfo=timezone.utc),
        )
        assert from_str == from_dt

    def test_different_instants_differ(self):
        a = db.normalize_modified("2026-11-29T08:06:51Z")
        b = db.normalize_modified("2026-11-29T08:06:52Z")
        assert a != b


class FakeCursor:
    def __init__(self, rows=None, rowcount=0):
        self.rows = rows or []
        self.executed = []
        self.rowcount = rowcount

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class TestGetIndexedModifiedMap:
    def test_normalizes_each_row(self):
        rows = [
            (1, "2026-11-29T13:36:51+05:30"),
            (2, datetime(2026, 11, 29, 8, 6, 51, tzinfo=timezone.utc)),
            (3, None),
        ]
        conn = FakeConn(FakeCursor(rows))
        result = db.get_indexed_modified_map(conn)

        assert result[1] == "2026-11-29T08:06:51.000000"
        assert result[2] == "2026-11-29T08:06:51.000000"
        assert result[3] is None

    def test_empty_table(self):
        conn = FakeConn(FakeCursor([]))
        assert db.get_indexed_modified_map(conn) == {}


class TestDeleteDocument:
    def test_deletes_chunks_then_document(self):
        cur = FakeCursor()
        db.delete_document(FakeConn(cur), 7)

        assert len(cur.executed) == 2
        assert "DELETE FROM chunks" in cur.executed[0][0]
        assert cur.executed[0][1] == (7,)
        assert "DELETE FROM documents" in cur.executed[1][0]
        assert cur.executed[1][1] == (7,)


class TestUpsertDocument:
    def test_upserts_with_conflict_clause(self):
        cur = FakeCursor()
        db.upsert_document(FakeConn(cur), 5, "Title", "2026-11-29T00:00:00")

        sql, params = cur.executed[0]
        assert "ON CONFLICT" in sql
        assert params == (5, "Title", "2026-11-29T00:00:00")


class TestCountDocuments:
    def test_returns_count(self):
        conn = FakeConn(FakeCursor([(42,)]))
        assert db.count_documents(conn) == 42


class TestSearch:
    def test_keeps_best_chunk_per_document(self):
        rows = [
            (1, "Doc One", "chunk a", 0.5),
            (1, "Doc One", "chunk b", 0.9),
            (2, "Doc Two", "chunk c", 0.7),
        ]
        conn = FakeConn(FakeCursor(rows))
        results = db.search(conn, [0.1, 0.2], top_k=10)

        assert [r["id"] for r in results] == [1, 2]
        assert results[0]["score"] == 0.9
        assert results[0]["snippet"] == "chunk b"

    def test_snippets_collapse_whitespace_and_truncate(self):
        long_text = "word " * 200
        conn = FakeConn(FakeCursor([(1, "T", long_text, 0.5)]))
        results = db.search(conn, [0.1], top_k=5)

        snippet = results[0]["snippet"]
        assert len(snippet) <= 300
        assert "  " not in snippet

    def test_handles_null_chunk_text(self):
        conn = FakeConn(FakeCursor([(1, "T", None, 0.5)]))
        results = db.search(conn, [0.1], top_k=5)
        assert results[0]["snippet"] == ""

    def test_empty_results(self):
        conn = FakeConn(FakeCursor([]))
        assert db.search(conn, [0.1], top_k=5) == []

    def test_sorted_descending(self):
        rows = [(1, "A", "x", 0.2), (2, "B", "y", 0.8), (3, "C", "z", 0.5)]
        conn = FakeConn(FakeCursor(rows))
        scores = [r["score"] for r in db.search(conn, [0.1], top_k=10)]
        assert scores == sorted(scores, reverse=True)

    def test_allowed_docs_restricts_the_query(self):
        cur = FakeCursor([])
        db.search(FakeConn(cur), [0.1], top_k=5, allowed_docs=[3, 7])

        sql, params = cur.executed[0]
        assert "paperless_doc_id = ANY(%s)" in sql
        # Placeholder order follows the SQL text: score, the ANY list, the
        # ORDER BY vector, then the limit.
        assert params == ([0.1], [3, 7], [0.1], 5)

    def test_no_filter_by_default(self):
        cur = FakeCursor([])
        db.search(FakeConn(cur), [0.1], top_k=5)

        sql, params = cur.executed[0]
        assert "ANY" not in sql
        assert params == ([0.1], [0.1], 5)


class TestUpsertRun:
    def test_refreshes_filenames_but_never_the_model(self):
        cur = FakeCursor()
        db.upsert_run(
            FakeConn(cur),
            {
                "job_id": "job-1",
                "paperless_doc_id": 51,
                "status": "completed",
                "llm_model": "gemini-3.6-flash",
                "api_key": 2,
                "source_file": "IMG20261118123819.jpg",
                "processed_file": "Marriage certificate.pdf",
                "ocr_started_at": "2026-11-29T21:26:40Z",
                "ocr_finished_at": "2026-11-29T21:29:08Z",
                "ocr_seconds": 148.0,
            },
        )

        sql, params = cur.executed[0]
        assert "INSERT INTO pipeline_runs" in sql
        # llm_model must not be overwritten by a later, staler snapshot...
        assert "DO UPDATE" in sql
        assert "llm_model = EXCLUDED" not in sql
        # ...but the file names are refreshed, since paperless renames on title.
        assert "source_file = COALESCE(EXCLUDED.source_file" in sql
        assert "processed_file = COALESCE(EXCLUDED.processed_file" in sql
        assert params == (
            "job-1",
            51,
            "completed",
            "gemini-3.6-flash",
            2,
            "IMG20261118123819.jpg",
            "Marriage certificate.pdf",
            "2026-11-29T21:26:40Z",
            "2026-11-29T21:29:08Z",
            148.0,
            "ocr",
        )

    def test_explicit_run_type_is_kept(self):
        cur = FakeCursor()
        db.upsert_run(
            FakeConn(cur),
            {"job_id": "job-x", "paperless_doc_id": 7, "run_type": "title"},
        )
        assert cur.executed[0][1][-1] == "title"

    def test_missing_optional_fields_become_none(self):
        cur = FakeCursor()
        db.upsert_run(
            FakeConn(cur), {"job_id": "job-2", "paperless_doc_id": 7}
        )
        assert cur.executed[0][1] == (
            "job-2",
            7,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "ocr",
        )


class TestUpsertTitleRun:
    def test_writes_a_title_row(self):
        cur = FakeCursor()
        db.upsert_title_run(
            FakeConn(cur),
            {
                "job_id": "job-1:title",
                "paperless_doc_id": 51,
                "status": "completed",
                "llm_model": "gemini-3.5-flash-lite",
                "api_key": 1,
                "source_file": "IMG20261118123819.jpg",
                "processed_file": "Marriage certificate.pdf",
                "title_finished_at": "2026-11-29T21:29:10Z",
                "title_seconds": 2.0,
            },
        )

        sql, params = cur.executed[0]
        assert "INSERT INTO pipeline_runs" in sql
        assert "run_type" in sql
        # The title fields are re-derived, so they are refreshed on re-poll.
        assert "title_seconds = EXCLUDED.title_seconds" in sql
        # The model/key are a snapshot: never overwritten with a staler value.
        assert "llm_model = COALESCE(EXCLUDED.llm_model" in sql
        assert "api_key = COALESCE(EXCLUDED.api_key" in sql
        assert params == (
            "job-1:title",
            51,
            "completed",
            "gemini-3.5-flash-lite",
            1,
            "IMG20261118123819.jpg",
            "Marriage certificate.pdf",
            "2026-11-29T21:29:10Z",
            2.0,
            "title",
        )

    def test_missing_optional_fields_become_none(self):
        cur = FakeCursor()
        db.upsert_title_run(FakeConn(cur), {"job_id": "j:t", "paperless_doc_id": 3})
        assert cur.executed[0][1] == (
            "j:t",
            3,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "title",
        )


class TestRecentRuns:
    ROWS = [
        (
            51,
            "Marriage certificate",
            "gemini-3.5-flash-lite",
            2,
            148.0,
            2.0,
            "completed",
            datetime(2026, 11, 29, 21, 29, 8, tzinfo=timezone.utc),
            datetime(2026, 11, 29, 21, 29, 10, tzinfo=timezone.utc),
            "IMG20261118123819.jpg",
            "Marriage certificate.pdf",
            "title",
        )
    ]

    def test_maps_rows_to_dicts(self):
        conn = FakeConn(FakeCursor(self.ROWS))
        runs = db.recent_runs(conn, limit=10)

        assert runs[0]["doc_id"] == 51
        assert runs[0]["title"] == "Marriage certificate"
        assert runs[0]["llm_model"] == "gemini-3.5-flash-lite"
        assert runs[0]["api_key"] == 2
        assert runs[0]["ocr_seconds"] == 148.0
        assert runs[0]["title_seconds"] == 2.0
        assert runs[0]["ocr_finished_at"] == "2026-11-29T21:29:08.000000"
        assert runs[0]["source_file"] == "IMG20261118123819.jpg"
        assert runs[0]["processed_file"] == "Marriage certificate.pdf"
        assert runs[0]["run_type"] == "title"

    def test_joins_documents_and_orders(self):
        cur = FakeCursor([])
        db.recent_runs(FakeConn(cur), limit=25)

        sql, params = cur.executed[0]
        assert "LEFT JOIN documents" in sql
        assert "ORDER BY" in sql and "DESC" in sql
        # Title rows have no OCR finish, so ordering must fall back to it.
        assert "COALESCE(r.title_finished_at, r.ocr_finished_at)" in sql
        assert params == (25,)

    def test_null_timestamps_are_none(self):
        rows = [(1, None, None, None, None, None, None, None, None, None, None, "ocr")]
        runs = db.recent_runs(FakeConn(FakeCursor(rows)))
        assert runs[0]["ocr_finished_at"] is None
        assert runs[0]["title_finished_at"] is None
        assert runs[0]["llm_model"] is None
        assert runs[0]["api_key"] is None
        assert runs[0]["source_file"] is None
        assert runs[0]["processed_file"] is None
        assert runs[0]["run_type"] == "ocr"

    def test_empty(self):
        assert db.recent_runs(FakeConn(FakeCursor([]))) == []


class TestInitSchema:
    def test_creates_extension_and_tables(self):
        cur = FakeCursor([])
        db.init_schema(FakeConn(cur))

        joined = " ".join(sql for sql, _ in cur.executed)
        assert "CREATE EXTENSION" in joined
        assert "CREATE TABLE IF NOT EXISTS chunks" in joined
        assert "CREATE TABLE IF NOT EXISTS documents" in joined
        assert "CREATE TABLE IF NOT EXISTS pipeline_runs" in joined
        assert "pipeline_runs_doc_idx" in joined
        # Columns added to an existing table need explicit ALTERs.
        assert "ADD COLUMN IF NOT EXISTS source_file" in joined
        assert "ADD COLUMN IF NOT EXISTS processed_file" in joined
        assert "ADD COLUMN IF NOT EXISTS run_type" in joined
        assert "ADD COLUMN IF NOT EXISTS llm_model" in joined
        assert "ADD COLUMN IF NOT EXISTS api_key" in joined
        assert "hnsw" in joined

    def test_renames_legacy_ocr_model_column(self):
        """ocr_model predates llm_model; existing rows keep their model."""
        cur = FakeCursor([])
        db.init_schema(FakeConn(cur))

        joined = " ".join(sql for sql, _ in cur.executed)
        assert "RENAME COLUMN ocr_model TO llm_model" in joined
        # The rename must be guarded, since RENAME has no IF EXISTS form.
        assert "information_schema.columns" in joined

    def test_recreates_table_on_dim_change(self, monkeypatch):
        monkeypatch.setattr(db, "EMBEDDING_DIM", 1536)
        # atttypmod reports an older/wrong dimension.
        cur = FakeCursor([(3072,)])
        db.init_schema(FakeConn(cur))

        joined = " ".join(sql for sql, _ in cur.executed)
        assert "DROP TABLE IF EXISTS chunks" in joined

    def test_keeps_table_when_dim_matches(self, monkeypatch):
        monkeypatch.setattr(db, "EMBEDDING_DIM", 1536)
        cur = FakeCursor([(1536,)])
        db.init_schema(FakeConn(cur))

        joined = " ".join(sql for sql, _ in cur.executed)
        assert "DROP TABLE" not in joined

    def test_creates_table_when_missing(self, monkeypatch):
        monkeypatch.setattr(db, "EMBEDDING_DIM", 1536)
        cur = FakeCursor([])  # no row -> table does not exist yet
        db.init_schema(FakeConn(cur))

        joined = " ".join(sql for sql, _ in cur.executed)
        assert "DROP TABLE" not in joined
        assert "CREATE TABLE IF NOT EXISTS chunks" in joined

    def test_rejects_dim_above_hnsw_limit(self, monkeypatch):
        monkeypatch.setattr(db, "EMBEDDING_DIM", 3072)
        with pytest.raises(ValueError, match="HNSW"):
            db.init_schema(FakeConn(FakeCursor([])))


class TestConnect:
    def test_retries_then_succeeds(self, monkeypatch):
        attempts = {"n": 0}

        class Conn:
            autocommit = False

        def fake_connect(dsn):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise db.psycopg2.OperationalError("not ready")
            return Conn()

        monkeypatch.setenv("PGVECTOR_DSN", "postgresql://x")
        monkeypatch.setattr(db.psycopg2, "connect", fake_connect)
        monkeypatch.setattr(db.time, "sleep", lambda _s: None)

        conn = db.connect(attempts=5, delay=0)
        assert attempts["n"] == 3
        assert conn.autocommit is True

    def test_raises_after_exhausting_attempts(self, monkeypatch):
        def always_fail(dsn):
            raise db.psycopg2.OperationalError("nope")

        monkeypatch.setenv("PGVECTOR_DSN", "postgresql://x")
        monkeypatch.setattr(db.psycopg2, "connect", always_fail)
        monkeypatch.setattr(db.time, "sleep", lambda _s: None)

        with pytest.raises(db.psycopg2.OperationalError):
            db.connect(attempts=3, delay=0)


class TestReplaceDocumentChunks:
    def test_deletes_then_bulk_inserts(self, monkeypatch):
        cur = FakeCursor()
        captured = {}

        def fake_execute_values(cur_arg, sql, rows):
            captured["sql"] = sql
            captured["rows"] = rows

        monkeypatch.setattr(db.psycopg2.extras, "execute_values", fake_execute_values)

        db.replace_document_chunks(
            FakeConn(cur),
            9,
            "Title",
            ["a", "b"],
            [[0.1], [0.2]],
        )

        assert cur.executed[0][0].startswith("DELETE FROM chunks")
        assert captured["rows"][0] == (9, "Title", 0, "a", [0.1])
        assert captured["rows"][1] == (9, "Title", 1, "b", [0.2])

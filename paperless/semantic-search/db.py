"""pgvector storage: schema, chunk upserts and similarity search."""

import logging
import os
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "1536"))

log = logging.getLogger("db")


def connect(attempts: int = 15, delay: float = 2.0):
    """Connect, retrying while Postgres finishes its first-boot init."""
    dsn = os.environ["PGVECTOR_DSN"]
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            conn = psycopg2.connect(dsn)
            conn.autocommit = True
            return conn
        except psycopg2.OperationalError as err:
            last_err = err
            if attempt == attempts:
                break
            log.info("vectordb not ready (attempt %d/%d), retrying", attempt, attempts)
            time.sleep(delay)
    raise last_err


def init_schema(conn) -> None:
    # pgvector's HNSW index refuses dimensions above 2000, so fail loudly here
    # rather than letting CREATE INDEX fail at startup.
    if EMBEDDING_DIM > 2000:
        raise ValueError(
            f"EMBEDDING_DIM={EMBEDDING_DIM} exceeds pgvector's HNSW limit of 2000. "
            "Use 1536."
        )
    with conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        # pgvector fixes the vector dimension at DDL time, so a changed
        # EMBEDDING_DIM means the old table must be rebuilt.
        cur.execute(
            """
            SELECT atttypmod FROM pg_attribute
            WHERE attrelid = to_regclass('chunks') AND attname = 'embedding';
            """
        )
        row = cur.fetchone()
        if row and row[0] != EMBEDDING_DIM:
            log.warning(
                "chunks.embedding dim changed (%s -> %s); recreating table",
                row[0],
                EMBEDDING_DIM,
            )
            cur.execute("DROP TABLE IF EXISTS chunks;")

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS chunks (
              id bigserial PRIMARY KEY,
              paperless_doc_id integer NOT NULL,
              title text,
              chunk_index integer,
              chunk_text text,
              embedding vector({EMBEDDING_DIM}),
              indexed_at timestamptz NOT NULL DEFAULT now()
            );
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS chunks_doc_idx ON chunks (paperless_doc_id);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS chunks_embedding_idx "
            "ON chunks USING hnsw (embedding vector_cosine_ops);"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS documents (
              paperless_doc_id integer PRIMARY KEY,
              title text,
              modified timestamptz,
              indexed_at timestamptz NOT NULL DEFAULT now()
            );
            """
        )
        # Durable OCR/title history. job_id is paperless-gpt's run id, so a
        # restart that re-reads the same runs inserts nothing new.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pipeline_runs (
              job_id text PRIMARY KEY,
              paperless_doc_id integer NOT NULL,
              status text,
              run_type text NOT NULL DEFAULT 'ocr',
              -- The model that actually served the run: the OCR model on 'ocr'
              -- rows, the title model on 'title' rows. Neither is knowable from
              -- paperless-gpt, which only reports its configured model.
              llm_model text,
              -- Which gemini.api key served it, 1-based (its line number).
              api_key integer,
              -- Where the document came from and where it ended up. Both are
              -- paperless-relative names, not absolute paths: the API exposes
              -- no full path, and the media roots differ per container.
              source_file text,
              processed_file text,
              ocr_started_at timestamptz,
              ocr_finished_at timestamptz,
              ocr_seconds double precision,
              title_finished_at timestamptz,
              title_seconds double precision,
              recorded_at timestamptz NOT NULL DEFAULT now()
            );
            """
        )
        # Columns added after the table first shipped; CREATE TABLE IF NOT EXISTS
        # above leaves an existing table alone, so add them explicitly.
        cur.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS source_file text;"
        )
        cur.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS processed_file text;"
        )
        # What kind of run the row records: 'ocr' or 'title'. Existing rows
        # predate separate title runs and are all OCR, which the default gives
        # them without a backfill.
        cur.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS run_type text "
            "NOT NULL DEFAULT 'ocr';"
        )
        # ocr_model was the old name for llm_model. RENAME COLUMN has no
        # IF EXISTS form, so guard it on a catalog lookup. Existing rows keep
        # their model; only the name changes.
        cur.execute(
            """
            DO $$
            BEGIN
              IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'pipeline_runs' AND column_name = 'ocr_model'
              ) AND NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'pipeline_runs' AND column_name = 'llm_model'
              ) THEN
                ALTER TABLE pipeline_runs RENAME COLUMN ocr_model TO llm_model;
              END IF;
            END $$;
            """
        )
        cur.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS llm_model text;"
        )
        cur.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS api_key integer;"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS pipeline_runs_doc_idx "
            "ON pipeline_runs (paperless_doc_id, ocr_finished_at DESC);"
        )


def normalize_modified(value) -> str | None:
    """Render a modified timestamp in one comparable UTC form.

    paperless-ngx returns an offset ISO string (e.g. 2026-11-29T13:36:51+05:30)
    while psycopg2 hands back an aware datetime. Without a common form the
    change check never matches and every document is re-embedded on each pass.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    return str(value)


def get_indexed_modified_map(conn) -> dict[int, str | None]:
    with conn.cursor() as cur:
        cur.execute("SELECT paperless_doc_id, modified FROM documents;")
        return {row[0]: normalize_modified(row[1]) for row in cur.fetchall()}


def replace_document_chunks(
    conn, doc_id: int, title: str, chunks: list[str], embeddings: list[list[float]]
) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM chunks WHERE paperless_doc_id = %s;", (doc_id,))
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO chunks
              (paperless_doc_id, title, chunk_index, chunk_text, embedding)
            VALUES %s
            """,
            [
                (doc_id, title, idx, text, emb)
                for idx, (text, emb) in enumerate(zip(chunks, embeddings))
            ],
        )


def upsert_document(conn, doc_id: int, title: str, modified) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO documents (paperless_doc_id, title, modified, indexed_at)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (paperless_doc_id) DO UPDATE
              SET title = EXCLUDED.title,
                  modified = EXCLUDED.modified,
                  indexed_at = now();
            """,
            (doc_id, title, modified),
        )


def delete_document(conn, doc_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM chunks WHERE paperless_doc_id = %s;", (doc_id,))
        cur.execute("DELETE FROM documents WHERE paperless_doc_id = %s;", (doc_id,))


def search(
    conn,
    query_embedding: list[float],
    top_k: int = 30,
    allowed_docs: list[int] | None = None,
) -> list[dict]:
    """Return best-scoring chunk per document, ordered by similarity.

    When `allowed_docs` is given, only those document ids are ranked. The caller
    passes the ids the requesting user is permitted to read, so a document the
    user cannot open can never surface a snippet here. `None` means "do not
    filter" (local development, where there is a single user).
    """
    if allowed_docs is None:
        where = ""
        params = (query_embedding, query_embedding, top_k)
    else:
        where = "AND paperless_doc_id = ANY(%s)"
        params = (query_embedding, allowed_docs, query_embedding, top_k)

    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT paperless_doc_id,
                   title,
                   chunk_text,
                   1 - (embedding <=> %s::vector) AS score
            FROM chunks
            WHERE 1 = 1
              {where}
            ORDER BY embedding <=> %s::vector
            LIMIT %s;
            """,
            params,
        )
        rows = cur.fetchall()

    best: dict[int, dict] = {}
    for doc_id, title, chunk_text, score in rows:
        if doc_id not in best or score > best[doc_id]["score"]:
            best[doc_id] = {
                "id": doc_id,
                "title": title,
                "score": float(score),
                "snippet": " ".join((chunk_text or "").split())[:300],
            }
    return sorted(best.values(), key=lambda r: r["score"], reverse=True)


def count_documents(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM documents;")
        return cur.fetchone()[0]


def upsert_run(conn, run: dict) -> None:
    """Record one OCR run. Never overwrites the model of an existing row.

    DO NOTHING rather than DO UPDATE for llm_model, on purpose: it is
    snapshotted from keypool's last_ocr at the moment the run is first seen as
    finished, and a later poll (or a restart re-reading history) could only
    write a staler or NULL value over it. `api_key` follows the same rule.

    The file names are the exception and *are* refreshed: paperless-ngx renames
    the processed file when it applies the new title, which happens after the
    run row first exists. Using COALESCE keeps a known value when the newer
    poll has none (e.g. the document has no archive yet).
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pipeline_runs
              (job_id, paperless_doc_id, status, llm_model, api_key, source_file,
               processed_file, ocr_started_at, ocr_finished_at, ocr_seconds,
               run_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (job_id) DO UPDATE
              SET source_file = COALESCE(EXCLUDED.source_file, pipeline_runs.source_file),
                  processed_file = COALESCE(EXCLUDED.processed_file, pipeline_runs.processed_file);
            """,
            (
                run["job_id"],
                run["paperless_doc_id"],
                run.get("status"),
                run.get("llm_model"),
                run.get("api_key"),
                run.get("source_file"),
                run.get("processed_file"),
                run.get("ocr_started_at"),
                run.get("ocr_finished_at"),
                run.get("ocr_seconds"),
                run.get("run_type") or "ocr",
            ),
        )


def upsert_title_run(conn, run: dict) -> None:
    """Record the title phase as its own `run_type='title'` row.

    paperless-gpt does not record the title call at all, so the duration is
    derived from the document's `modified` timestamp. Keeping it as a separate
    row (rather than columns on the OCR row) lets the history table show OCR
    and title as distinct runs, and leaves room for other run types later.

    `job_id` is the OCR job id with a `:title` suffix: it is stable across
    polls, so re-seeing the same document updates the same row instead of
    inserting duplicates. The title fields are refreshed on conflict because
    they are re-derived from `modified`; everything else is left alone.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pipeline_runs
              (job_id, paperless_doc_id, status, llm_model, api_key, source_file,
               processed_file, title_finished_at, title_seconds, run_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (job_id) DO UPDATE
              SET status = EXCLUDED.status,
                  title_finished_at = EXCLUDED.title_finished_at,
                  title_seconds = EXCLUDED.title_seconds,
                  llm_model = COALESCE(EXCLUDED.llm_model, pipeline_runs.llm_model),
                  api_key = COALESCE(EXCLUDED.api_key, pipeline_runs.api_key),
                  source_file = COALESCE(EXCLUDED.source_file, pipeline_runs.source_file),
                  processed_file = COALESCE(EXCLUDED.processed_file, pipeline_runs.processed_file);
            """,
            (
                run["job_id"],
                run["paperless_doc_id"],
                run.get("status"),
                run.get("llm_model"),
                run.get("api_key"),
                run.get("source_file"),
                run.get("processed_file"),
                run.get("title_finished_at"),
                run.get("title_seconds"),
                "title",
            ),
        )


def recent_runs(conn, limit: int = 50) -> list[dict]:
    """Newest recorded runs first, with the document title if it is indexed.

    OCR and title rows are separate now, so ordering on `ocr_finished_at` alone
    would bury a title row (which has no OCR timestamps) below every OCR row.
    Ordering on whichever phase finished is the run's real end time.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.paperless_doc_id,
                   d.title,
                   r.llm_model,
                   r.api_key,
                   r.ocr_seconds,
                   r.title_seconds,
                   r.status,
                   r.ocr_finished_at,
                   r.title_finished_at,
                   r.source_file,
                   r.processed_file,
                   r.run_type
            FROM pipeline_runs r
            LEFT JOIN documents d ON d.paperless_doc_id = r.paperless_doc_id
            ORDER BY COALESCE(r.title_finished_at, r.ocr_finished_at) DESC NULLS LAST,
                     r.recorded_at DESC
            LIMIT %s;
            """,
            (limit,),
        )
        rows = cur.fetchall()

    return [
        {
            "doc_id": row[0],
            "title": row[1],
            "llm_model": row[2],
            "api_key": row[3],
            "ocr_seconds": row[4],
            "title_seconds": row[5],
            "status": row[6],
            "ocr_finished_at": normalize_modified(row[7]),
            "title_finished_at": normalize_modified(row[8]),
            "source_file": row[9],
            "processed_file": row[10],
            "run_type": row[11],
        }
        for row in rows
    ]

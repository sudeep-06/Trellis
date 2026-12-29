# Background ingestion queue & PostgreSQL storage (Phase 3B)

Ingestion can be submitted asynchronously from the API (`POST /ingest`) or the
Streamlit Library tab, tracked via durable job records, and executed by Celery workers
against PostgreSQL and Qdrant. When `DATABASE_URL` and `REDIS_URL` are empty, the same
job code runs on a local daemon thread with an in-memory store (offline demos and tests).

## Components

| Component | Purpose |
| --- | --- |
| `src/entsearch/db.py` | `JobStore` interface, `PostgresJobStore` (versioned SQL migrations, connection pool), `MemoryJobStore` fallback |
| `src/entsearch/migrations/001_init.sql` | `ingest_jobs`, `documents`, `sparse_stats`, `schema_migrations` tables |
| `src/entsearch/jobs.py` | `JobManager` — creates durable jobs, dispatches to Celery or local runner, executes `ingest_paths`, `ingest_documents`, `rebuild_sparse_stats` |
| `src/entsearch/tasks.py` | Celery app + `entsearch.tasks.run_ingest_job` with retries for transient failures |
| `src/entsearch/ingest.py` | `ingest_documents()` incremental delete-then-upsert and `rebuild_sparse_stats()` |
| `src/entsearch/store.py` | `ChunkStore.delete_document()` and `acl` payload index |

## Running locally with Compose

```bash
cp .env.example .env
docker compose up --build app worker
# Optional JSON API:
docker compose --profile api up
```

Worker command:

```bash
celery -A entsearch.tasks.celery_app worker --loglevel=info --queues=ingest --concurrency=2
```

`app`, `api`, and `worker` all point at `QDRANT_URL=http://qdrant:6333`,
`DATABASE_URL=postgresql://trellis:trellis@postgres:5432/trellis`, and
`REDIS_URL=redis://redis:6379/0`. Migrations are applied automatically on the first
`PostgresJobStore` initialization under a transaction-level advisory lock, so multiple
processes starting at once cannot race.

## Job lifecycle

1. `POST /ingest` (multipart `files`, max 25 MiB/file, `.txt`/`.md`/`.markdown`/`.jsonl`)
   writes uploads to `UPLOAD_DIR` and calls `JobManager.submit_paths()` → `202` with a
   `job_id`. The UI Library tab does the same and shows a **Ingestion jobs** panel.
2. `JobManager` inserts a `queued` row in `ingest_jobs` and calls
   `celery_app.send_task("entsearch.tasks.run_ingest_job", args=[job_id], queue=ingest)`.
   Without a broker it starts a single daemon thread (or runs inline in tests).
3. The worker sets `status=running`, increments `attempts`, then calls `ingest()` for
   path jobs, `ingest_documents()` for incremental connector jobs, or
   `rebuild_sparse_stats()` for stats reconciliation.
4. Success stores `result` (documents, chunks, timing) and sets `status=succeeded`.
   Transient failures (`OSError`, `ConnectionError`, `TimeoutError`, `OpenRouterError`)
   requeue with exponential backoff up to `JOB_RETRY_MAX_RETRIES`; other failures set
   `status=failed` with `error`.
5. `GET /jobs/{job_id}` and `GET /jobs` return status, attempts, result and error.
   All job endpoints require authentication (the same OIDC JWT or static token as `/search`).

## Incremental documents & deletion

`ChunkStore.delete_document(doc_id)` deletes all Qdrant points whose `doc_id` payload
matches, with `wait=True`. `ingest_documents()` deletes before upserting, so shrinking
or emptying a document never leaves orphan chunks. Each document's metadata
(`content_hash`, `acl`, `chunk_count`, `status`) is recorded in `documents` and its BM25
`SparseStats` snapshot is persisted in `sparse_stats`.

Because `query_sparse_vector()` uses stateless blake2b term indices with weight 1.0,
incremental BM25 writes do not need a global vocabulary at query time. Term frequencies
from deleted documents can cause slight IDF drift; run a periodic
`JobManager.submit_stats_rebuild()` (e.g. via Celery beat or a cron job) to recompute
exact statistics by scrolling all chunks from Qdrant.

`--recreate` is intentionally rejected by `JobManager.submit_paths()` when
`DATABASE_URL` is set: deleting a live collection while API replicas serve queries
would cause outages. Use a versioned collection plus a Qdrant alias swap for full
rebuilds or embedding-model changes.

## Operational notes

- **Broker / result backend:** `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` override
  `REDIS_URL` if you use a separate Redis instance for results. On EKS use ElastiCache
  for Redis and RDS for PostgreSQL, with credentials from Secrets Manager.
- **Scaling:** `worker_prefetch_multiplier=1` and `task_acks_late=True` prevent one
  long embedding job from starving other tasks and ensure a crashed worker's task is
  redelivered. Scale the worker Deployment by `INGEST_QUEUE` depth and OpenRouter rate
  limits, not CPU alone.
- **Idempotency:** Qdrant point IDs are `uuid5(NS, f"{doc_id}:{index}")`; re-running a
  completed job is safe. Connector event deduplication by delivery ID arrives in 3C.
- **Embedded Qdrant limitation:** `QDRANT_LOCAL_PATH` is single-process. In local runner
  mode the API shares its `ChunkStore` with `JobManager`; in production always set
  `QDRANT_URL` (Compose Qdrant service or the EKS StatefulSet planned in 3D).

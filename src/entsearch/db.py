"""Durable state for ingestion jobs, document metadata and BM25 statistics.

With `DATABASE_URL` set, `PostgresJobStore` applies versioned SQL migrations from
`src/entsearch/migrations/` and stores everything in PostgreSQL. Without it,
`MemoryJobStore` keeps offline demos, the CLI and the test suite service-free.
"""

from __future__ import annotations

import copy
import json
import threading
import uuid
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .sparse import SparseStats

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

JOB_STATUSES = ("queued", "running", "succeeded", "failed")
DOCUMENT_STATUSES = ("active", "deleted", "failed")
PROVIDERS = ("slack", "github", "confluence", "gdrive")


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(slots=True)
class JobRecord:
    job_id: str
    kind: str
    status: str
    payload: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    attempts: int = 0
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "payload": self.payload,
            "result": self.result,
            "error": self.error,
            "attempts": self.attempts,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class DocumentRecord:
    doc_id: str
    source_type: str
    title: str
    content_hash: str
    acl: list[str]
    chunk_count: int
    status: str = "active"
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(slots=True)
class Installation:
    installation_id: str
    provider: str
    tenant_id: str = "default"
    encrypted_credentials: str = ""
    encrypted_webhook_secret: str | None = None
    cursor: str | None = None
    status: str = "active"
    last_error: str | None = None
    last_sync_at: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


class JobStore(ABC):
    @abstractmethod
    def create_job(self, kind: str, payload: dict[str, Any]) -> JobRecord: ...

    @abstractmethod
    def get_job(self, job_id: str) -> JobRecord | None: ...

    @abstractmethod
    def list_jobs(self, limit: int = 20) -> list[JobRecord]: ...

    @abstractmethod
    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        attempts: int | None = None,
        clear_error: bool = False,
    ) -> JobRecord | None: ...

    @abstractmethod
    def record_document(self, document: DocumentRecord) -> None: ...

    @abstractmethod
    def get_document(self, doc_id: str) -> DocumentRecord | None: ...

    @abstractmethod
    def get_active_documents(self) -> list[DocumentRecord]: ...

    @abstractmethod
    def get_ingest_stats(self) -> SparseStats: ...

    @abstractmethod
    def set_ingest_stats(self, stats: SparseStats) -> None: ...

    @abstractmethod
    def create_installation(self, installation: Installation) -> Installation: ...

    @abstractmethod
    def get_installation(self, installation_id: str) -> Installation | None: ...

    @abstractmethod
    def list_installations(self, provider: str | None = None) -> list[Installation]: ...

    @abstractmethod
    def update_installation(
        self,
        installation_id: str,
        *,
        encrypted_credentials: str | None = None,
        encrypted_webhook_secret: str | None = None,
        cursor: str | None = None,
        status: str | None = None,
        last_error: str | None = None,
        clear_error: bool = False,
        last_sync_at: str | None = None,
    ) -> Installation | None: ...

    @abstractmethod
    def record_webhook_delivery(
        self, delivery_id: str, provider: str, installation_id: str | None = None
    ) -> bool:
        """Return True if newly recorded, False for a duplicate delivery."""

    @abstractmethod
    def close(self) -> None: ...


class MemoryJobStore(JobStore):
    """In-process, non-durable store for offline demos and tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._documents: dict[str, DocumentRecord] = {}
        self._installations: dict[str, Installation] = {}
        self._deliveries: set[str] = set()
        self._stats = SparseStats()

    def create_job(self, kind: str, payload: dict[str, Any]) -> JobRecord:
        with self._lock:
            job = JobRecord(job_id=uuid.uuid4().hex, kind=kind, status="queued", payload=copy.deepcopy(payload))
            self._jobs[job.job_id] = job
            return copy.deepcopy(job)

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def list_jobs(self, limit: int = 20) -> list[JobRecord]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            return [copy.deepcopy(j) for j in jobs[:limit]]

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        attempts: int | None = None,
        clear_error: bool = False,
    ) -> JobRecord | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if status is not None:
                if status not in JOB_STATUSES:
                    raise ValueError(f"invalid job status: {status!r}")
                job.status = status
            if result is not None:
                job.result = copy.deepcopy(result)
            if clear_error:
                job.error = None
            elif error is not None:
                job.error = error
            if attempts is not None:
                job.attempts = attempts
            job.updated_at = _now()
            return copy.deepcopy(job)

    def record_document(self, document: DocumentRecord) -> None:
        with self._lock:
            self._documents[document.doc_id] = copy.deepcopy(document)

    def get_document(self, doc_id: str) -> DocumentRecord | None:
        with self._lock:
            doc = self._documents.get(doc_id)
            return copy.deepcopy(doc) if doc else None

    def get_active_documents(self) -> list[DocumentRecord]:
        with self._lock:
            return [copy.deepcopy(d) for d in self._documents.values() if d.status == "active"]

    def get_ingest_stats(self) -> SparseStats:
        with self._lock:
            return SparseStats(
                doc_count=self._stats.doc_count,
                total_length=self._stats.total_length,
                doc_freq=Counter(self._stats.doc_freq),
            )

    def set_ingest_stats(self, stats: SparseStats) -> None:
        with self._lock:
            self._stats = SparseStats(
                doc_count=stats.doc_count,
                total_length=stats.total_length,
                doc_freq=Counter(stats.doc_freq),
            )

    def create_installation(self, installation: Installation) -> Installation:
        with self._lock:
            record = copy.deepcopy(installation)
            self._installations[record.installation_id] = record
            return copy.deepcopy(record)

    def get_installation(self, installation_id: str) -> Installation | None:
        with self._lock:
            record = self._installations.get(installation_id)
            return copy.deepcopy(record) if record else None

    def list_installations(self, provider: str | None = None) -> list[Installation]:
        with self._lock:
            records = [
                copy.deepcopy(r)
                for r in self._installations.values()
                if provider is None or r.provider == provider
            ]
            return sorted(records, key=lambda r: r.created_at, reverse=True)

    def update_installation(
        self,
        installation_id: str,
        *,
        encrypted_credentials: str | None = None,
        encrypted_webhook_secret: str | None = None,
        cursor: str | None = None,
        status: str | None = None,
        last_error: str | None = None,
        clear_error: bool = False,
        last_sync_at: str | None = None,
    ) -> Installation | None:
        with self._lock:
            record = self._installations.get(installation_id)
            if record is None:
                return None
            if encrypted_credentials is not None:
                record.encrypted_credentials = encrypted_credentials
            if encrypted_webhook_secret is not None:
                record.encrypted_webhook_secret = encrypted_webhook_secret
            if cursor is not None:
                record.cursor = cursor
            if status is not None:
                record.status = status
            if clear_error:
                record.last_error = None
            elif last_error is not None:
                record.last_error = last_error
            if last_sync_at is not None:
                record.last_sync_at = last_sync_at
            record.updated_at = _now()
            return copy.deepcopy(record)

    def record_webhook_delivery(
        self, delivery_id: str, provider: str, installation_id: str | None = None
    ) -> bool:
        with self._lock:
            if delivery_id in self._deliveries:
                return False
            self._deliveries.add(delivery_id)
            return True

    def close(self) -> None:
        return None


class PostgresJobStore(JobStore):
    """PostgreSQL-backed store with versioned, transactional SQL migrations."""

    def __init__(self, database_url: str, *, min_size: int = 1, max_size: int = 8) -> None:
        from psycopg_pool import ConnectionPool

        self.pool = ConnectionPool(
            database_url, min_size=min_size, max_size=max_size, open=True
        )
        try:
            self.migrate()
        except Exception:
            self.pool.close()
            raise

    def migrate(self) -> None:
        from psycopg.rows import dict_row

        migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('trellis_schema_migrations'))")
            for path in migrations:
                version = path.stem
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (version,))
                    applied = cur.fetchone()
                    if applied is None:
                        cur.execute(path.read_text(encoding="utf-8"))
                        cur.execute(
                            "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
                        )
            conn.commit()

    def create_job(self, kind: str, payload: dict[str, Any]) -> JobRecord:
        from psycopg.rows import dict_row

        job_id = uuid.uuid4().hex
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "INSERT INTO ingest_jobs (job_id, kind, status, payload) "
                    "VALUES (%s, %s, 'queued', %s::jsonb) RETURNING *",
                    (job_id, kind, json.dumps(payload)),
                )
                row = cur.fetchone()
            conn.commit()
        return self._job_from_row(row)

    def get_job(self, job_id: str) -> JobRecord | None:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM ingest_jobs WHERE job_id = %s", (job_id,))
            row = cur.fetchone()
        return self._job_from_row(row) if row else None

    def list_jobs(self, limit: int = 20) -> list[JobRecord]:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT * FROM ingest_jobs ORDER BY created_at DESC LIMIT %s",
                (max(1, min(limit, 200)),),
            )
            rows = cur.fetchall()
        return [self._job_from_row(row) for row in rows]

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        attempts: int | None = None,
        clear_error: bool = False,
    ) -> JobRecord | None:
        from psycopg.rows import dict_row

        if status is not None and status not in JOB_STATUSES:
            raise ValueError(f"invalid job status: {status!r}")
        sets: list[str] = []
        values: list[Any] = []
        if status is not None:
            sets.append("status = %s")
            values.append(status)
        if result is not None:
            sets.append("result = %s::jsonb")
            values.append(json.dumps(result))
        if clear_error:
            sets.append("error = NULL")
        elif error is not None:
            sets.append("error = %s")
            values.append(error)
        if attempts is not None:
            sets.append("attempts = %s")
            values.append(attempts)
        if not sets:
            return self.get_job(job_id)
        sets.append("updated_at = now()")
        values.append(job_id)
        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    f"UPDATE ingest_jobs SET {', '.join(sets)} WHERE job_id = %s RETURNING *",
                    values,
                )
                row = cur.fetchone()
            conn.commit()
        return self._job_from_row(row) if row else None

    def record_document(self, document: DocumentRecord) -> None:
        payload = (
            document.doc_id,
            document.source_type,
            document.title,
            document.content_hash,
            json.dumps(document.acl),
            document.chunk_count,
            document.status,
        )
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO documents (doc_id, source_type, title, content_hash, acl, "
                    "chunk_count, status) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s) "
                    "ON CONFLICT (doc_id) DO UPDATE SET source_type = EXCLUDED.source_type, "
                    "title = EXCLUDED.title, content_hash = EXCLUDED.content_hash, "
                    "acl = EXCLUDED.acl, chunk_count = EXCLUDED.chunk_count, "
                    "status = EXCLUDED.status, updated_at = now()",
                    payload,
                )
            conn.commit()

    def get_document(self, doc_id: str) -> DocumentRecord | None:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM documents WHERE doc_id = %s", (doc_id,))
            row = cur.fetchone()
        return self._document_from_row(row) if row else None

    def get_active_documents(self) -> list[DocumentRecord]:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM documents WHERE status = 'active' ORDER BY doc_id")
            rows = cur.fetchall()
        return [self._document_from_row(row) for row in rows]

    def get_ingest_stats(self) -> SparseStats:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT doc_count, total_length, doc_freq FROM sparse_stats WHERE id = TRUE")
            row = cur.fetchone()
        if row is None:
            return SparseStats()
        freq = row["doc_freq"] or {}
        return SparseStats(
            doc_count=int(row["doc_count"]),
            total_length=int(row["total_length"]),
            doc_freq=Counter({str(k): int(v) for k, v in freq.items()}),
        )

    def set_ingest_stats(self, stats: SparseStats) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sparse_stats (id, doc_count, total_length, doc_freq, updated_at) "
                    "VALUES (TRUE, %s, %s, %s::jsonb, now()) "
                    "ON CONFLICT (id) DO UPDATE SET doc_count = EXCLUDED.doc_count, "
                    "total_length = EXCLUDED.total_length, doc_freq = EXCLUDED.doc_freq, "
                    "updated_at = now()",
                    (
                        stats.doc_count,
                        stats.total_length,
                        json.dumps(dict(stats.doc_freq)),
                    ),
                )
            conn.commit()

    def create_installation(self, installation: Installation) -> Installation:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "INSERT INTO connector_installations "
                "(installation_id, provider, tenant_id, encrypted_credentials, "
                "encrypted_webhook_secret, cursor, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (
                    installation.installation_id,
                    installation.provider,
                    installation.tenant_id,
                    installation.encrypted_credentials,
                    installation.encrypted_webhook_secret,
                    installation.cursor,
                    installation.status,
                ),
            )
            row = cur.fetchone()
            conn.commit()
        return self._installation_from_row(row)

    def get_installation(self, installation_id: str) -> Installation | None:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT * FROM connector_installations WHERE installation_id = %s",
                (installation_id,),
            )
            row = cur.fetchone()
        return self._installation_from_row(row) if row else None

    def list_installations(self, provider: str | None = None) -> list[Installation]:
        from psycopg.rows import dict_row

        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if provider:
                cur.execute(
                    "SELECT * FROM connector_installations WHERE provider = %s "
                    "ORDER BY created_at DESC",
                    (provider,),
                )
            else:
                cur.execute("SELECT * FROM connector_installations ORDER BY created_at DESC")
            rows = cur.fetchall()
        return [self._installation_from_row(row) for row in rows]

    def update_installation(
        self,
        installation_id: str,
        *,
        encrypted_credentials: str | None = None,
        encrypted_webhook_secret: str | None = None,
        cursor: str | None = None,
        status: str | None = None,
        last_error: str | None = None,
        clear_error: bool = False,
        last_sync_at: str | None = None,
    ) -> Installation | None:
        from psycopg.rows import dict_row

        sets: list[str] = []
        values: list[Any] = []
        for column, value in (
            ("encrypted_credentials", encrypted_credentials),
            ("encrypted_webhook_secret", encrypted_webhook_secret),
            ("cursor", cursor),
            ("status", status),
            ("last_error", last_error),
            ("last_sync_at", last_sync_at),
        ):
            if value is not None:
                sets.append(f"{column} = %s")
                values.append(value)
        if clear_error:
            sets.append("last_error = NULL")
        if not sets:
            return self.get_installation(installation_id)
        sets.append("updated_at = now()")
        values.append(installation_id)
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"UPDATE connector_installations SET {', '.join(sets)} "
                "WHERE installation_id = %s RETURNING *",
                values,
            )
            row = cur.fetchone()
            conn.commit()
        return self._installation_from_row(row) if row else None

    def record_webhook_delivery(
        self, delivery_id: str, provider: str, installation_id: str | None = None
    ) -> bool:
        with self.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO webhook_deliveries (delivery_id, provider, installation_id) "
                "VALUES (%s, %s, %s) ON CONFLICT (delivery_id) DO NOTHING",
                (delivery_id, provider, installation_id),
            )
            inserted = cur.rowcount == 1
            conn.commit()
        return inserted

    def close(self) -> None:
        self.pool.close()

    @staticmethod
    def _installation_from_row(row: dict[str, Any]) -> Installation:
        return Installation(
            installation_id=str(row["installation_id"]),
            provider=str(row["provider"]),
            tenant_id=str(row["tenant_id"] or "default"),
            encrypted_credentials=str(row["encrypted_credentials"] or ""),
            encrypted_webhook_secret=row.get("encrypted_webhook_secret"),
            cursor=row.get("cursor"),
            status=str(row["status"]),
            last_error=row.get("last_error"),
            last_sync_at=str(row["last_sync_at"]) if row.get("last_sync_at") else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _job_from_row(row: dict[str, Any]) -> JobRecord:
        return JobRecord(
            job_id=str(row["job_id"]),
            kind=str(row["kind"]),
            status=str(row["status"]),
            payload=row["payload"] or {},
            result=row["result"] or {},
            error=row.get("error"),
            attempts=int(row["attempts"] or 0),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _document_from_row(row: dict[str, Any]) -> DocumentRecord:
        return DocumentRecord(
            doc_id=str(row["doc_id"]),
            source_type=str(row["source_type"]),
            title=str(row["title"] or ""),
            content_hash=str(row["content_hash"] or ""),
            acl=[str(g) for g in (row["acl"] or [])],
            chunk_count=int(row["chunk_count"] or 0),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


_store_lock = threading.Lock()
_stores: dict[str, JobStore] = {}


def get_job_store(settings: Settings) -> JobStore:
    """Return a process-wide store for the configured database (or a memory store)."""
    key = settings.database_url.strip()
    with _store_lock:
        store = _stores.get(key)
        if store is None:
            store = PostgresJobStore(key) if key else MemoryJobStore()
            _stores[key] = store
        return store


def close_job_stores() -> None:
    """Close cached pools (used on shutdown and in tests)."""
    with _store_lock:
        for store in _stores.values():
            store.close()
        _stores.clear()

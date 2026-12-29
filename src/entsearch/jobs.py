"""Background ingestion jobs.

With `REDIS_URL` / `CELERY_BROKER_URL` configured, `JobManager` enqueues tasks on
Celery and workers execute them against PostgreSQL + Qdrant. Without a broker, a
single local daemon thread (or an inline call in tests) runs the same job code, so
local demos and the offline test suite need no external services.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .config import Settings
from .db import JobRecord, JobStore, get_job_store
from .ingest import ingest, ingest_documents, rebuild_sparse_stats
from .models import Document
from .store import ChunkStore


class JobManager:
    def __init__(
        self,
        settings: Settings,
        store: JobStore | None = None,
        celery_app: Any = None,
        qdrant_store: ChunkStore | None = None,
        connector_service_factory: Any = None,
    ) -> None:
        self.settings = settings
        self.store = store or get_job_store(settings)
        self._celery = celery_app
        # Embedded Qdrant is single-process: share the API's client in local runner mode.
        self._qdrant_store = qdrant_store
        self._connector_service_factory = connector_service_factory

    @property
    def celery_app(self) -> Any:
        if self._celery is None and (self.settings.celery_broker_url or self.settings.redis_url):
            from .tasks import celery_app

            self._celery = celery_app
        return self._celery

    @property
    def mode(self) -> str:
        return "celery" if self.celery_app is not None else "local"

    def submit(self, kind: str, payload: dict[str, Any], *, background: bool = True) -> JobRecord:
        """Create a durable job record, then enqueue or run it."""
        job = self.store.create_job(kind, payload)
        if self.celery_app is not None:
            self.celery_app.send_task(
                "entsearch.tasks.run_ingest_job",
                args=[job.job_id],
                queue=self.settings.ingest_queue,
            )
            return job
        if background:
            thread = threading.Thread(
                target=self.run_job,
                args=(job.job_id,),
                daemon=True,
                name=f"ingest-{job.job_id[:8]}",
            )
            thread.start()
        else:
            self.run_job(job.job_id)
        return self.store.get_job(job.job_id) or job

    def submit_paths(
        self,
        paths: list[str],
        *,
        recreate: bool = False,
        max_documents: int | None = None,
        background: bool = True,
    ) -> JobRecord:
        if recreate and self.settings.database_url:
            raise ValueError(
                "full collection recreate is unsafe with a live worker; "
                "use a versioned collection and alias swap instead"
            )
        return self.submit(
            "ingest_paths",
            {
                "paths": [str(p) for p in paths],
                "recreate": recreate,
                "max_documents": max_documents,
            },
            background=background,
        )

    def submit_documents(
        self, documents: list[dict[str, Any]], *, background: bool = True
    ) -> JobRecord:
        """Queue incremental document upserts/deletes (connector entry point)."""
        return self.submit("ingest_documents", {"documents": documents}, background=background)

    def submit_stats_rebuild(self, *, background: bool = True) -> JobRecord:
        return self.submit("rebuild_sparse_stats", {}, background=background)

    def run_job(self, job_id: str, *, record_failure: bool = True) -> dict[str, Any]:
        """Execute a job by ID (called by the Celery worker or the local runner)."""
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"unknown job: {job_id}")
        current = self.store.update_job(
            job_id, status="running", attempts=job.attempts + 1, clear_error=True
        )
        assert current is not None
        try:
            result = self._execute(current)
        except Exception as exc:
            if record_failure:
                self.store.update_job(job_id, status="failed", error=str(exc))
            raise
        self.store.update_job(job_id, status="succeeded", result=result, clear_error=True)
        return result

    def _execute(self, job: JobRecord) -> dict[str, Any]:
        owns_store = self._qdrant_store is None
        store = self._qdrant_store or ChunkStore(self.settings)
        try:
            if job.kind == "ingest_paths":
                paths = [Path(p) for p in job.payload.get("paths") or []]
                if not paths:
                    raise ValueError("ingest_paths job has no paths")
                return ingest(
                    paths,
                    self.settings,
                    recreate=bool(job.payload.get("recreate")),
                    max_documents=job.payload.get("max_documents"),
                    store=store,
                    job_store=self.store,
                )
            if job.kind == "ingest_documents":
                docs = [Document(**row) for row in job.payload.get("documents") or []]
                if not docs:
                    raise ValueError("ingest_documents job has no documents")
                return ingest_documents(docs, self.settings, store, job_store=self.store)
            if job.kind == "rebuild_sparse_stats":
                stats = rebuild_sparse_stats(store)
                self.store.set_ingest_stats(stats)
                return {"doc_count": stats.doc_count, "unique_terms": len(stats.doc_freq)}
            if job.kind == "connector_backfill":
                from .connectors.service import ConnectorService

                # Nested document jobs reuse this job's Qdrant client (embedded mode locks the dir).
                previous_store = self._qdrant_store
                self._qdrant_store = store
                service = (
                    self._connector_service_factory(self)
                    if self._connector_service_factory is not None
                    else ConnectorService(self, background=False)
                )
                try:
                    return service.run_backfill(
                        job.payload["installation_id"],
                        source_id=job.payload.get("source_id"),
                        limit=job.payload.get("limit"),
                    )
                finally:
                    service.close()
                    self._qdrant_store = previous_store
            raise ValueError(f"unknown job kind: {job.kind!r}")
        finally:
            if owns_store:
                store.close()


_job_managers: dict[str, JobManager] = {}


def get_job_manager(settings: Settings) -> JobManager:
    key = (settings.database_url, settings.redis_url, settings.celery_broker_url)
    manager = _job_managers.get(key)
    if manager is None:
        manager = JobManager(settings)
        _job_managers[key] = manager
    return manager

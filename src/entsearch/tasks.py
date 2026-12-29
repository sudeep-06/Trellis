"""Celery application and background ingestion tasks.

Start a worker with:
    celery -A entsearch.tasks.celery_app worker --loglevel=info --queues=ingest
"""

from __future__ import annotations

from celery import Celery
from celery.exceptions import MaxRetriesExceededError

from .config import get_settings
from .jobs import JobManager
from .openrouter import OpenRouterError

RETRYABLE_ERRORS = (OSError, ConnectionError, TimeoutError, OpenRouterError)


def create_celery_app(settings=None) -> Celery:
    settings = settings or get_settings()
    broker = settings.celery_broker_url or settings.redis_url or "memory://"
    backend = settings.celery_result_backend or settings.redis_url or "cache+memory://"
    app = Celery("trellis", broker=broker, backend=backend)
    app.conf.update(
        task_default_queue=settings.ingest_queue,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        worker_send_task_events=False,
        task_send_sent_event=False,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_time_limit=settings.job_timeout_s,
        task_soft_time_limit=max(1, settings.job_timeout_s - 30),
    )
    return app


celery_app = create_celery_app()


@celery_app.task(
    name="entsearch.tasks.run_ingest_job",
    bind=True,
    max_retries=get_settings().job_retry_max_retries,
)
def run_ingest_job(self, job_id: str) -> dict:
    """Run one durable ingestion job, retrying transient failures with backoff."""
    settings = get_settings()
    manager = JobManager(settings)
    try:
        return manager.run_job(job_id, record_failure=False)
    except RETRYABLE_ERRORS as exc:
        manager.store.update_job(job_id, status="queued", error=str(exc))
        try:
            raise self.retry(exc=exc, countdown=min(60, 2 ** self.request.retries)) from exc
        except MaxRetriesExceededError:
            manager.store.update_job(job_id, status="failed", error=str(exc))
            raise
    except Exception as exc:
        manager.store.update_job(job_id, status="failed", error=str(exc))
        raise

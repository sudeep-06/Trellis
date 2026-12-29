"""Background ingestion jobs: durable state, incremental Qdrant writes, API and Celery wiring."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from entsearch import api, db, tasks, ui
from entsearch.config import Settings
from entsearch.db import DocumentRecord, JobRecord, MemoryJobStore
from entsearch.ingest import ingest_documents
from entsearch.jobs import JobManager
from entsearch.models import Document
from entsearch.store import ChunkStore

ROOT = Path(__file__).resolve().parents[1]


def make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "openrouter_api_key": "",
        "embedding_provider": "hashing",
        "rerank_provider": "lexical",
        "generation_provider": "extractive",
        "qdrant_url": "",
        "qdrant_local_path": str(tmp_path / "qdrant"),
        "qdrant_collection": "jobs_test",
        "upload_dir": str(tmp_path / "uploads"),
        "access_tokens": "tok=dev:group:all",
        "allow_anonymous": False,
        "auth_mode": "tokens",
        "access_policy_path": str(ROOT / "config" / "access_policy.json"),
        "chunk_size": 160,
        "chunk_overlap": 0,
        "upsert_batch_size": 8,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def corpus(tmp_path: Path, name: str, rows: list[dict]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return path


def wait_for_job(store, job_id: str, timeout: float = 10.0) -> JobRecord:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = store.get_job(job_id)
        if job and job.status in {"succeeded", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish in {timeout}s")


def test_memory_job_store_crud() -> None:
    store = MemoryJobStore()
    first = store.create_job("ingest_paths", {"paths": ["a.jsonl"]})
    second = store.create_job("rebuild_sparse_stats", {})
    assert store.get_job(first.job_id).payload == {"paths": ["a.jsonl"]}
    assert [j.job_id for j in store.list_jobs()] == [second.job_id, first.job_id]
    assert len(store.list_jobs(limit=1)) == 1

    updated = store.update_job(first.job_id, status="running", attempts=1, clear_error=True)
    assert updated.status == "running" and updated.attempts == 1
    assert store.update_job(first.job_id, status="succeeded", result={"chunks": 3}).result == {"chunks": 3}
    assert store.update_job("missing", status="failed") is None
    with pytest.raises(ValueError, match="invalid job status"):
        store.update_job(first.job_id, status="bogus")

    store.record_document(
        DocumentRecord("d1", "github", "Title", "abc", ["group:engineering"], 3)
    )
    assert store.get_document("d1").chunk_count == 3
    store.record_document(
        DocumentRecord("d1", "github", "Title", "def", ["group:engineering"], 0, status="deleted")
    )
    assert store.get_active_documents() == []

    from entsearch.sparse import SparseStats

    stats = SparseStats(doc_count=2, total_length=10)
    stats.doc_freq.update({"shard": 2, "rollback": 1})
    store.set_ingest_stats(stats)
    loaded = store.get_ingest_stats()
    assert loaded.doc_count == 2 and loaded.doc_freq["shard"] == 2


def test_job_manager_ingest_paths_inline(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    store = MemoryJobStore()
    path = corpus(
        tmp_path,
        "docs.jsonl",
        [
            {
                "doc_id": "dsid_" + "a" * 32,
                "source_type": "github",
                "title": "Shard routing",
                "content": "The shard routing table was stale on the canary fleet. " * 8,
            }
        ],
    )
    manager = JobManager(settings, store=store)
    assert manager.mode == "local"
    job = manager.submit_paths([str(path)], background=False)
    assert job.status == "succeeded"
    assert job.result["documents"] == 1
    assert job.result["chunks"] >= 1
    assert job.attempts == 1
    assert store.get_document("dsid_" + "a" * 32).chunk_count == job.result["chunks"]
    assert store.get_ingest_stats().doc_count == job.result["chunks"]


def test_incremental_upsert_and_delete_leave_no_orphan_chunks(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    store = MemoryJobStore()
    chunk_store = ChunkStore(settings)
    doc_id = "dsid_" + "b" * 32
    long_text = "\n\n".join(f"Paragraph {i} describes canary shard routing and rollback." for i in range(12))
    short_text = "Short update: the canary is healthy."

    summary = ingest_documents(
        [Document(doc_id=doc_id, source_type="github", title="Runbook", content=long_text)],
        settings,
        chunk_store,
        job_store=store,
    )
    assert summary["chunks"] >= 3
    assert chunk_store.count() == summary["chunks"]

    # Replacing with a shorter document removes the stale chunk points.
    ingest_documents(
        [Document(doc_id=doc_id, source_type="github", title="Runbook", content=short_text)],
        settings,
        chunk_store,
        job_store=store,
    )
    assert chunk_store.count() == 1
    assert len(chunk_store.get_document(doc_id)) == 1
    assert store.get_document(doc_id).chunk_count == 1

    # An empty document deletes the document entirely.
    result = ingest_documents(
        [Document(doc_id=doc_id, source_type="github", title="Runbook", content="")],
        settings,
        chunk_store,
        job_store=store,
    )
    assert result["deleted"] == 1
    assert chunk_store.count() == 0
    assert store.get_document(doc_id).status == "deleted"
    chunk_store.close()


def test_stats_rebuild_job(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    store = MemoryJobStore()
    manager = JobManager(settings, store=store)
    path = corpus(
        tmp_path,
        "docs.jsonl",
        [
            {
                "doc_id": "dsid_" + "c" * 32,
                "source_type": "confluence",
                "title": "Holiday calendar",
                "content": "Offices close on 25 December and 1 January every year.",
            }
        ],
    )
    manager.submit_paths([str(path)], background=False)
    store.set_ingest_stats(db.SparseStats())  # simulate lost/drifted stats
    job = manager.submit_stats_rebuild(background=False)
    assert job.status == "succeeded"
    assert job.result["doc_count"] == 1
    assert job.result["unique_terms"] > 0
    assert store.get_ingest_stats().doc_count == 1


def test_recreate_rejected_with_postgres(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, database_url="postgresql://localhost/trellis")
    manager = JobManager(settings, store=MemoryJobStore())
    with pytest.raises(ValueError, match="recreate is unsafe"):
        manager.submit_paths(["data/sample_docs.jsonl"], recreate=True, background=False)


class _FakeCursor:
    def __init__(self, log: list, rows: list[dict] | None = None) -> None:
        self.log = log
        self.rows = rows or []

    def execute(self, sql: str, params=None) -> None:
        self.log.append((sql, params))
        self._one = self.rows[0] if self.rows else None

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeConnection:
    def __init__(self, log: list) -> None:
        self.log = log

    def cursor(self, **kwargs):
        return _FakeCursor(self.log)

    def commit(self) -> None:
        self.log.append(("COMMIT", None))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakePool:
    def __init__(self, log: list) -> None:
        self.log = log

    def connection(self):
        return _FakeConnection(self.log)

    def close(self) -> None:
        return None


def test_postgres_migration_runner_applies_sql_once() -> None:
    log: list = []
    store = object.__new__(db.PostgresJobStore)
    store.pool = _FakePool(log)
    store.migrate()
    sqls = [sql for sql, _ in log]
    assert any("pg_advisory_xact_lock" in sql for sql in sqls)
    assert any("CREATE TABLE IF NOT EXISTS ingest_jobs" in sql for sql in sqls)
    assert any("CREATE TABLE IF NOT EXISTS sparse_stats" in sql for sql in sqls)
    assert ("INSERT INTO schema_migrations (version) VALUES (%s)", ("001_init",)) in log
    assert ("COMMIT", None) in log


def test_celery_app_and_task_enqueue(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path, redis_url="redis://localhost:6379/0", ingest_queue="ingest"
    )
    app = tasks.create_celery_app(settings)
    assert app.conf.broker_url == "redis://localhost:6379/0"
    assert app.conf.task_default_queue == "ingest"
    assert app.conf.task_acks_late is True
    assert app.conf.task_reject_on_worker_lost is True
    assert app.conf.worker_prefetch_multiplier == 1

    sent: list[dict] = []

    class FakeCelery:
        def send_task(self, name, args=None, queue=None):
            sent.append({"name": name, "args": args, "queue": queue})

    manager = JobManager(settings, store=MemoryJobStore(), celery_app=FakeCelery())
    assert manager.mode == "celery"
    path = corpus(
        tmp_path,
        "docs.jsonl",
        [{"doc_id": "dsid_" + "d" * 32, "source_type": "github", "title": "T", "content": "Body"}],
    )
    job = manager.submit_paths([str(path)], background=False)
    assert job.status == "queued"
    assert sent == [
        {
            "name": "entsearch.tasks.run_ingest_job",
            "args": [job.job_id],
            "queue": "ingest",
        }
    ]


def test_api_ingest_and_jobs(tmp_path: Path, monkeypatch) -> None:
    settings = make_settings(tmp_path)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    with TestClient(api.create_app()) as client:
        health = client.get("/health").json()
        assert health["queue"] == {"mode": "local", "queue": "ingest", "database": "memory"}
        assert "/ingest" in client.get("/").json()["endpoints"]

        content = json.dumps(
            {
                "doc_id": "dsid_" + "f" * 32,
                "source_type": "github",
                "title": "Canary rollback",
                "content": "Rollback pins the routing table version and drains the canary fleet.",
            }
        ).encode()
        headers = {"Authorization": "Bearer tok"}
        assert client.post("/ingest", files=[("files", ("doc.jsonl", content, "application/json"))]).status_code == 401
        assert client.post("/ingest", files=[("files", ("doc.exe", content))], headers=headers).status_code == 400
        assert client.post("/ingest", files=[("files", ("doc.jsonl", b""))], headers=headers).status_code == 400

        res = client.post(
            "/ingest", files=[("files", ("doc.jsonl", content, "application/json"))], headers=headers
        )
        assert res.status_code == 202
        job_id = res.json()["job_id"]
        assert res.json()["status"] in {"queued", "running", "succeeded"}

        store = db.get_job_store(settings)
        done = wait_for_job(store, job_id)
        assert done.status == "succeeded"
        assert done.result["documents"] == 1

        job_res = client.get(f"/jobs/{job_id}", headers=headers)
        assert job_res.status_code == 200
        assert job_res.json()["status"] == "succeeded"
        assert job_id in {j["job_id"] for j in client.get("/jobs", headers=headers).json()}
        assert client.get("/jobs/missing", headers=headers).status_code == 404
        assert client.get("/jobs", headers={}).status_code == 401

        search = client.post("/search", json={"query": "canary rollback"}, headers=headers)
        assert search.status_code == 200
        assert {r["doc_id"] for r in search.json()["results"]} == {"dsid_" + "f" * 32}


def test_ui_job_history_panel(monkeypatch) -> None:
    store = MemoryJobStore()
    job = store.create_job("ingest_paths", {"paths": ["doc.jsonl"]})
    store.update_job(job.job_id, status="succeeded", result={"documents": 2, "chunks": 5})
    monkeypatch.setattr(ui, "get_job_manager", lambda s: JobManager(s, store=store))
    script = """
from entsearch import ui
from entsearch.config import Settings
ui._job_history(Settings(_env_file=None, database_url="", redis_url="", celery_broker_url=""))
"""
    at = AppTest.from_string(script).run()
    assert not at.exception
    assert any("Ingestion jobs" in m.value for m in at.markdown)
    assert any(job.job_id[:8] in h.value and "succeeded" in h.value for h in at.html)

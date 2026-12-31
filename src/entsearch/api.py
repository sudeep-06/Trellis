"""FastAPI service.

Both endpoints are sync `def` on purpose: FastAPI runs them in a worker thread, so a
blocking embedding or rerank call does not stall the event loop, and one process can
serve concurrent requests.

The user-facing interface is the Streamlit app (`streamlit_app.py`); this API is the
programmatic surface for integrations.
"""

from __future__ import annotations

import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .access import ADMIN, Principal, parse_access_tokens
from .config import get_settings
from .connectors.base import ConnectorError
from .jobs import JobManager
from .loaders import TEXT_SUFFIXES
from .models import RetrievedChunk
from .oidc import AuthError, OidcConfig, OidcVerifier, extract_bearer
from .openrouter import OpenRouterError
from .service import SearchService

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
UPLOAD_FILES = File(...)
CONNECTOR_BODY = Body(...)
BACKFILL_BODY = Body(default={})

VERSION = "0.2.0"


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    mode: Literal["keyword", "semantic", "hybrid"] | None = None
    top_k: int = Field(default=8, ge=1, le=50)
    source_types: list[str] | None = Field(default=None, max_length=20)
    rerank: bool = True


class ChunkOut(BaseModel):
    chunk_id: str
    doc_id: str
    title: str
    source_type: str
    text: str
    score: float
    rerank_score: float | None = None
    chunk_index: int = 0


class CitationOut(BaseModel):
    marker: int
    doc_id: str
    title: str
    source_type: str
    snippet: str


class SearchResponse(BaseModel):
    query: str
    mode: str
    results: list[ChunkOut]
    latency_ms: dict[str, float]


class DocumentResponse(BaseModel):
    doc_id: str
    title: str
    source_type: str
    text: str
    chunks: int


class AnswerResponse(BaseModel):
    question: str
    answer: str
    citations: list[CitationOut]
    contexts: list[ChunkOut]
    unverified: bool
    refused: bool
    access_restricted: bool = False
    latency_ms: dict[str, float]
    total_latency_ms: float
    model: str
    mode: str
    usage: dict[str, float] = Field(default_factory=dict)


class JobOut(BaseModel):
    job_id: str
    kind: str
    status: str
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    attempts: int = 0
    created_at: str
    updated_at: str


def _chunk_out(chunk: RetrievedChunk) -> ChunkOut:
    return ChunkOut(
        chunk_id=chunk.chunk_id,
        doc_id=chunk.doc_id,
        title=chunk.title,
        source_type=chunk.source_type,
        text=chunk.text,
        score=round(chunk.score, 6),
        rerank_score=chunk.rerank_score,
        chunk_index=chunk.chunk_index,
    )


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = get_settings()
        mode = settings.active_auth_mode
        # A malformed token/OIDC config must stop startup, not fail open at request time.
        app.state.tokens = parse_access_tokens(settings.access_tokens) if mode == "tokens" else {}
        app.state.oidc = OidcVerifier(OidcConfig.from_settings(settings)) if mode == "oidc" else None
        if app.state.oidc is not None:
            app.state.oidc.warmup()
        app.state.service = SearchService(settings)
        app.state.job_manager = JobManager(settings, qdrant_store=app.state.service.store)
        yield
        app.state.service.close()
        if app.state.oidc is not None:
            app.state.oidc.close()

    app = FastAPI(
        title="Trellis API",
        description="Cited question answering over company documents (OpenRouter, OpenAI, Google, Anthropic, or custom OpenAI-compatible APIs).",
        version=VERSION,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
        )
        return response

    @app.exception_handler(OpenRouterError)
    async def openrouter_error_handler(request: Request, exc: OpenRouterError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    def service(request: Request) -> SearchService:
        return request.app.state.service

    def principal(request: Request) -> Principal:
        """Resolve the caller from a Keycloak JWT (oidc) or a static token (tokens)."""
        settings = service(request).settings
        if settings.active_auth_mode == "oidc":
            verifier: OidcVerifier | None = getattr(request.app.state, "oidc", None)
            if verifier is None:
                raise HTTPException(status_code=401, detail="OIDC is not initialized")
            token = extract_bearer(request.headers.get("authorization", ""))
            if not token:
                raise HTTPException(
                    status_code=401,
                    detail="missing bearer token",
                    headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
                )
            try:
                return verifier.verify(token)
            except AuthError:
                raise HTTPException(
                    status_code=401,
                    detail="invalid or expired token",
                    headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
                ) from None

        tokens: dict[str, Principal] = getattr(request.app.state, "tokens", {})
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        token = token or request.headers.get("x-api-key", "").strip()

        if tokens:
            if not token:
                raise HTTPException(
                    status_code=401,
                    detail="missing bearer token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            resolved = next(
                (principal for known, principal in tokens.items() if secrets.compare_digest(known, token)),
                None,
            )
            if resolved is None:
                raise HTTPException(
                    status_code=401,
                    detail="invalid token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return resolved
        if settings.allow_anonymous:
            return ADMIN
        raise HTTPException(
            status_code=401,
            detail="access tokens are required and none are configured",
            headers={"WWW-Authenticate": "Bearer"},
        )

    def require_index(svc: SearchService) -> None:
        if not svc.store.count():
            raise HTTPException(status_code=503, detail="index is empty: run `entsearch ingest` first")

    def require_admin(request: Request) -> Principal:
        caller = principal(request)
        if not caller.sees_everything:
            raise HTTPException(status_code=403, detail="admin access required")
        return caller

    def connector_service(request: Request):
        from .connectors import CredentialCipher
        from .connectors.service import ConnectorService

        try:
            cipher = CredentialCipher.from_settings(service(request).settings)
        except ConnectorError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        return ConnectorService(
            request.app.state.job_manager, settings=service(request).settings, cipher=cipher
        )

    @app.get("/")
    def root() -> dict:
        return {
            "service": "Trellis API",
            "version": VERSION,
            "docs": "/docs",
            "health": "/health",
            "endpoints": [
                "/search",
                "/answer",
                "/documents/{doc_id}",
                "/ingest",
                "/jobs",
                "/jobs/{job_id}",
                "/webhooks/{provider}",
                "/connectors",
                "/connectors/{provider}/backfill",
                "/health",
            ],
        }

    @app.get("/health")
    def health(request: Request) -> dict:
        payload = service(request).health()
        settings = service(request).settings
        payload["queue"] = {
            "mode": request.app.state.job_manager.mode,
            "queue": settings.ingest_queue,
            "database": "postgres" if settings.database_url else "memory",
        }
        return payload

    @app.post("/ingest", status_code=202, response_model=JobOut)
    def ingest_files(request: Request, files: list[UploadFile] = UPLOAD_FILES) -> JobOut:
        """Queue uploaded text/Markdown/JSONL files for background ingestion."""
        svc = service(request)
        principal(request)
        settings = svc.settings
        upload_dir = Path(settings.upload_dir)
        upload_dir.mkdir(parents=True, exist_ok=True)
        paths: list[str] = []
        for uploaded in files:
            name = Path(uploaded.filename or "").name
            if Path(name).suffix.lower() not in (TEXT_SUFFIXES | {".jsonl"}):
                raise HTTPException(status_code=400, detail=f"unsupported file type: {name!r}")
            raw = uploaded.file.read(MAX_UPLOAD_BYTES + 1)
            if len(raw) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail=f"file too large: {name}")
            if not raw:
                continue
            destination = upload_dir / name
            destination.write_bytes(raw)
            paths.append(str(destination))
        if not paths:
            raise HTTPException(status_code=400, detail="no supported files were uploaded")
        job = request.app.state.job_manager.submit_paths(paths, background=True)
        return JobOut(**job.to_dict())

    @app.get("/jobs", response_model=list[JobOut])
    def list_jobs(request: Request, limit: int = 20) -> list[JobOut]:
        principal(request)
        jobs = request.app.state.job_manager.store.list_jobs(limit=limit)
        return [JobOut(**job.to_dict()) for job in jobs]

    @app.get("/jobs/{job_id}", response_model=JobOut)
    def get_job(job_id: str, request: Request) -> JobOut:
        principal(request)
        job = request.app.state.job_manager.store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return JobOut(**job.to_dict())

    @app.post("/webhooks/{provider}")
    async def webhook(provider: str, request: Request):
        """Signed provider webhook. Authenticated by the provider's signature, not a Trellis token."""
        body = await request.body()
        try:
            result = connector_service(request).handle_webhook(
                provider, dict(request.headers), body
            )
        except ConnectorError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        if result.ack:
            return JSONResponse({"challenge": result.ack})
        if not result.job_id and not result.documents and not result.deleted_ids:
            return JSONResponse({"status": "duplicate"})
        return JSONResponse(
            {"status": "ok", "job_id": result.job_id, "documents": len(result.documents)},
            status_code=202,
        )

    @app.get("/connectors")
    def list_connectors(request: Request) -> list[dict]:
        require_admin(request)
        svc = connector_service(request)
        return [
            {
                "installation_id": inst.installation_id,
                "provider": inst.provider,
                "tenant_id": inst.tenant_id,
                "status": inst.status,
                "cursor": inst.cursor,
                "last_sync_at": inst.last_sync_at,
                "last_error": inst.last_error,
            }
            for inst in svc.store.list_installations()
        ]

    @app.post("/connectors/{provider}", status_code=201)
    def install_connector(provider: str, request: Request, payload: dict = CONNECTOR_BODY) -> dict:
        require_admin(request)
        svc = connector_service(request)
        try:
            inst = svc.install(
                provider,
                credentials=payload.get("credentials") or {},
                installation_id=payload.get("installation_id"),
                webhook_secret=payload.get("webhook_secret"),
                tenant_id=str(payload.get("tenant_id") or "default"),
                cursor=payload.get("cursor"),
            )
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {
            "installation_id": inst.installation_id,
            "provider": inst.provider,
            "status": inst.status,
        }

    @app.post("/connectors/{provider}/backfill", status_code=202)
    def backfill_connector(
        provider: str, request: Request, payload: dict = BACKFILL_BODY
    ) -> dict:
        require_admin(request)
        svc = connector_service(request)
        installation_id = payload.get("installation_id") or f"{provider}:{payload.get('team_id') or ''}"
        try:
            return svc.start_backfill(installation_id, source_id=payload.get("source_id"))
        except ConnectorError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @app.get("/documents/{doc_id}", response_model=DocumentResponse)
    def document(doc_id: str, request: Request) -> DocumentResponse:
        """Full text of one document, for a source panel."""
        svc = service(request)
        caller = principal(request)
        chunks = svc.store.get_document(doc_id)
        # 404 for both missing and forbidden: a caller must not learn that a document exists.
        if not chunks or not caller.can_read(chunks[0].acl):
            raise HTTPException(status_code=404, detail="document not found")
        return DocumentResponse(
            doc_id=doc_id,
            title=chunks[0].title,
            source_type=chunks[0].source_type,
            text="\n\n".join(chunk.text for chunk in chunks),
            chunks=len(chunks),
        )

    @app.post("/search", response_model=SearchResponse)
    def search(payload: SearchRequest, request: Request) -> SearchResponse:
        svc = service(request)
        caller = principal(request)
        require_index(svc)
        chunks, timings = svc.search(
            payload.query,
            mode=payload.mode,
            top_k=payload.top_k,
            source_types=payload.source_types,
            rerank=payload.rerank,
            principal=caller,
        )
        return SearchResponse(
            query=payload.query,
            mode=payload.mode or svc.settings.retrieval_mode,
            results=[_chunk_out(c) for c in chunks],
            latency_ms=timings,
        )

    @app.post("/answer", response_model=AnswerResponse)
    def answer(payload: SearchRequest, request: Request) -> AnswerResponse:
        svc = service(request)
        caller = principal(request)
        require_index(svc)
        start = time.perf_counter()
        result = svc.answer(
            payload.query,
            mode=payload.mode,
            top_k=payload.top_k,
            source_types=payload.source_types,
            rerank=payload.rerank,
            principal=caller,
        )
        result.latency_ms["total_ms"] = round((time.perf_counter() - start) * 1000, 2)
        return AnswerResponse(
            question=result.question,
            answer=result.answer,
            citations=[
                CitationOut(
                    marker=c.marker,
                    doc_id=c.doc_id,
                    title=c.title,
                    source_type=c.source_type,
                    snippet=c.snippet,
                )
                for c in result.citations
            ],
            contexts=[_chunk_out(c) for c in result.contexts],
            unverified=result.unverified,
            refused=result.refused,
            access_restricted=result.access_restricted,
            latency_ms=result.latency_ms,
            total_latency_ms=result.total_latency_ms,
            model=result.model,
            mode=result.mode,
            usage=result.usage,
        )

    return app


app = create_app()

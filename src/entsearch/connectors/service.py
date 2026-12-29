"""Orchestration for connector installations, signed webhooks, dedupe and backfill."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping

from ..config import Settings
from ..db import Installation
from ..jobs import JobManager
from . import CONNECTORS, CredentialCipher, OAuthClient, get_connector
from .base import ConnectorDocument, ConnectorError, WebhookResult


class ConnectorService:
    def __init__(
        self,
        job_manager: JobManager,
        *,
        settings: Settings | None = None,
        cipher: CredentialCipher | None = None,
        oauth: OAuthClient | None = None,
        background: bool = True,
    ) -> None:
        self.job_manager = job_manager
        self.settings = settings or job_manager.settings
        self.store = job_manager.store
        self.cipher = cipher or CredentialCipher.from_settings(self.settings)
        self.oauth = oauth or OAuthClient()
        self.background = background

    def close(self) -> None:
        self.oauth.close()

    def _connector(self, provider: str):
        return get_connector(
            provider,
            replay_window_s=self.settings.webhook_replay_window_s,
            http_client=self.oauth.http_client,
        )

    def _decrypt(self, installation: Installation) -> dict:
        creds = json.loads(
            self.cipher.decrypt(
                installation.encrypted_credentials,
                provider=installation.provider,
                installation_id=installation.installation_id,
            )
        )
        if installation.encrypted_webhook_secret:
            creds["webhook_secret"] = self.cipher.decrypt(
                installation.encrypted_webhook_secret,
                provider=installation.provider,
                installation_id=installation.installation_id,
            )
        return creds

    def _encrypt_credentials(
        self, provider: str, installation_id: str, credentials: dict, webhook_secret: str | None
    ) -> tuple[str, str | None]:
        encrypted = self.cipher.encrypt(
            json.dumps(credentials), provider=provider, installation_id=installation_id
        )
        encrypted_secret = (
            self.cipher.encrypt(webhook_secret, provider=provider, installation_id=installation_id)
            if webhook_secret
            else None
        )
        return encrypted, encrypted_secret

    def install(
        self,
        provider: str,
        credentials: dict,
        *,
        installation_id: str | None = None,
        webhook_secret: str | None = None,
        tenant_id: str = "default",
        cursor: str | None = None,
    ) -> Installation:
        if provider not in CONNECTORS:
            raise ConnectorError(f"unknown connector provider: {provider!r}")
        ident = installation_id or f"{provider}:{secrets.token_hex(8)}"
        encrypted, encrypted_secret = self._encrypt_credentials(
            provider, ident, credentials, webhook_secret
        )
        return self.store.create_installation(
            Installation(
                installation_id=ident,
                provider=provider,
                tenant_id=tenant_id,
                encrypted_credentials=encrypted,
                encrypted_webhook_secret=encrypted_secret,
                cursor=cursor,
            )
        )

    @staticmethod
    def _installation_id(provider: str, headers: Mapping[str, str], body: bytes) -> str:
        h = {k.lower(): v for k, v in headers.items()}
        explicit = h.get("x-trellis-installation")
        if explicit:
            return explicit
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            payload = {}
        if provider == "slack":
            return f"slack:{payload.get('team_id') or ''}"
        if provider == "github":
            installation = payload.get("installation") or {}
            return f"github:{installation.get('id') or ''}"
        if provider == "confluence":
            header = h.get("authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            if token:
                import jwt

                try:
                    claims = jwt.decode(token, options={"verify_signature": False})
                    return f"confluence:{claims.get('iss') or ''}"
                except jwt.PyJWTError as exc:
                    raise ConnectorError("invalid Confluence webhook JWT") from exc
            return "confluence:"
        if provider == "gdrive":
            return f"gdrive:{h.get('x-goog-channel-id') or ''}"
        raise ConnectorError(f"unknown connector provider: {provider!r}")

    def _valid_token(self, installation: Installation, credentials: dict) -> dict:
        token, updated = self.oauth.valid_access_token(installation.provider, credentials)
        updated["access_token"] = token
        if updated != credentials:
            encrypted, _ = self._encrypt_credentials(
                installation.provider, installation.installation_id, updated, None
            )
            self.store.update_installation(
                installation.installation_id, encrypted_credentials=encrypted
            )
        return updated

    def _tombstones_for_sources(self, provider: str, sources: list[str]) -> list[ConnectorDocument]:
        """Revoke every active indexed doc touched by a channel/repo/space permission change."""
        if not sources:
            return []
        source_set = set(sources)
        return [
            ConnectorDocument(doc_id=doc.doc_id, source_type=provider, deleted=True)
            for doc in self.store.get_active_documents()
            if doc.source_type == provider and (source_set & set(doc.acl))
        ]

    def handle_webhook(
        self, provider: str, headers: Mapping[str, str], body: bytes
    ) -> WebhookResult:
        if provider not in CONNECTORS:
            raise ConnectorError(f"unknown connector provider: {provider!r}")
        installation_id = self._installation_id(provider, headers, body)
        installation = self.store.get_installation(installation_id)
        if installation is None or installation.provider != provider:
            raise ConnectorError(f"no active {provider} installation for {installation_id!r}")
        if installation.status != "active":
            raise ConnectorError(f"{provider} installation is {installation.status}")
        credentials = self._decrypt(installation)
        connector = self._connector(provider)
        # Verify the provider's signature before any OAuth network call or dedupe write.
        connector.verify_webhook(headers, body, credentials)
        credentials = self._valid_token(installation, credentials)
        result = connector.parse_webhook(headers, body, credentials)
        if result.delivery_id and not self.store.record_webhook_delivery(
            result.delivery_id, provider, installation.installation_id
        ):
            result.documents = []
            result.deleted_ids = []
            result.acl_refresh_sources = []
            result.ack = ""
            return result

        tombstones = [ConnectorDocument(doc_id=did, source_type=provider, deleted=True) for did in result.deleted_ids]
        revocations = self._tombstones_for_sources(provider, result.acl_refresh_sources)
        documents = result.documents + tombstones + revocations
        if documents:
            job = self.job_manager.submit_documents(
                [doc.to_payload() for doc in documents], background=self.background
            )
            result.job_id = job.job_id
        if result.acl_refresh_sources:
            for source in dict.fromkeys(result.acl_refresh_sources):
                self.start_backfill(installation.installation_id, source_id=source)
        if result.cursor:
            self.store.update_installation(installation.installation_id, cursor=result.cursor)
        return result

    def start_backfill(
        self, installation_id: str, *, source_id: str | None = None
    ) -> dict:
        installation = self.store.get_installation(installation_id)
        if installation is None:
            raise ConnectorError(f"unknown installation: {installation_id!r}")
        job = self.job_manager.submit(
            "connector_backfill",
            {"installation_id": installation_id, "source_id": source_id},
            background=self.background,
        )
        return {"job_id": job.job_id, "status": job.status}

    def run_backfill(
        self, installation_id: str, *, source_id: str | None = None, limit: int | None = None
    ) -> dict:
        """Stream a full sync into batched incremental ingestion jobs."""
        installation = self.store.get_installation(installation_id)
        if installation is None:
            raise ConnectorError(f"unknown installation: {installation_id!r}")
        connector = self._connector(installation.provider)
        credentials = self._valid_token(installation, self._decrypt(installation))
        chunk_size = max(1, self.settings.connector_backfill_chunk_size)
        batch: list[dict] = []
        documents = 0
        for doc in connector.backfill(installation, credentials, limit=limit, source_id=source_id):
            batch.append(doc.to_payload())
            documents += 1
            if len(batch) >= chunk_size:
                self.job_manager.submit_documents(batch, background=False)
                batch = []
        if batch:
            self.job_manager.submit_documents(batch, background=False)
        from ..db import _now

        self.store.update_installation(
            installation_id, status="active", clear_error=True, last_sync_at=_now()
        )
        return {"installation_id": installation_id, "documents": documents, "source_id": source_id}

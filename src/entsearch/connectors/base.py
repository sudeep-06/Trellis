"""Shared types and the connector contract for real-time data ingestion."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..db import Installation


class ConnectorError(ValueError):
    """Raised for invalid webhooks, missing credentials or provider API failures."""


@dataclass(slots=True)
class ConnectorDocument:
    """One indexed unit from an external system (or a tombstone when `deleted`)."""

    doc_id: str
    source_type: str
    title: str = ""
    content: str = ""
    acl: list[str] = field(default_factory=list)
    external_id: str = ""
    url: str = ""
    author: str = ""
    updated_at: str = ""
    deleted: bool = False

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()[:24]

    def to_payload(self) -> dict:
        """JSON-safe document payload understood by `ingest_documents`."""
        return {
            "doc_id": self.doc_id,
            "source_type": self.source_type,
            "title": self.title,
            "content": self.content,
            "allowed_groups": list(self.acl),
        }


@dataclass(slots=True)
class WebhookResult:
    documents: list[ConnectorDocument] = field(default_factory=list)
    deleted_ids: list[str] = field(default_factory=list)
    # Source-level sync hints (e.g. a Slack channel archived, GitHub repo made private).
    acl_refresh_sources: list[str] = field(default_factory=list)
    ack: str = ""
    delivery_id: str = ""
    cursor: str | None = None
    job_id: str = ""


class ConnectorBase(ABC):
    provider: str

    def __init__(self, *, replay_window_s: int = 300, http_client=None) -> None:
        self.replay_window_s = replay_window_s
        self._http = http_client
        self._owns_http = http_client is None

    def close(self) -> None:
        if self._owns_http and self._http is not None:
            self._http.close()

    def request(
        self,
        method: str,
        url: str,
        *,
        token: str = "",
        headers: dict[str, str] | None = None,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> httpx.Response:
        """Make an authenticated provider API call, translating HTTP errors."""
        if self._http is None:
            self._http = httpx.Client(timeout=15.0)
        hdrs = {"Accept": "application/json"}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if headers:
            hdrs.update(headers)
        try:
            response = self._http.request(method, url, headers=hdrs, params=params, json=json_body)
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            raise ConnectorError(f"{self.provider} API request failed: {exc}") from exc

    def get_json(self, url: str, *, token: str = "", params: dict | None = None) -> Any:
        data = self.request("GET", url, token=token, params=params).json()
        if not isinstance(data, (dict, list)):
            raise ConnectorError(f"{self.provider} API returned an unexpected JSON response")
        return data

    @abstractmethod
    def verify_webhook(
        self, headers: Mapping[str, str], body: bytes, credentials: dict
    ) -> None:
        """Verify the provider's webhook signature; raise ConnectorError on failure."""

    @abstractmethod
    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, credentials: dict
    ) -> WebhookResult:
        """Verify and interpret one webhook delivery into documents/deletions."""

    @abstractmethod
    def backfill(
        self,
        installation: Installation,
        credentials: dict,
        *,
        limit: int | None = None,
        source_id: str | None = None,
    ) -> Iterator[ConnectorDocument]:
        """Stream the initial/full corpus for an installation."""

    @abstractmethod
    def refresh_acl(
        self, installation: Installation, credentials: dict, source_id: str
    ) -> Iterator[ConnectorDocument]:
        """Re-emit documents after a permission or visibility change."""

    @staticmethod
    def lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
        return {k.lower(): v for k, v in headers.items()}

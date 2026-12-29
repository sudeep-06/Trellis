"""Confluence connector: Atlassian Connect JWT webhooks + OAuth 2.0 (3LO) backfill."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator, Mapping
from html.parser import HTMLParser

import jwt

from ..db import Installation
from .base import ConnectorBase, ConnectorDocument, ConnectorError, WebhookResult


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip())


def html_to_text(raw: str) -> str:
    parser = _TextExtractor()
    parser.feed(raw or "")
    parser.close()
    return parser.text()


class ConfluenceConnector(ConnectorBase):
    provider = "confluence"

    def _base(self, credentials: dict) -> str:
        cloud_id = credentials.get("cloud_id")
        if cloud_id:
            return f"https://api.atlassian.com/ex/confluence/{cloud_id}"
        site = str(credentials.get("base_url") or "").rstrip("/")
        if not site:
            raise ConnectorError("Confluence credentials need cloud_id or base_url")
        return site

    def verify_webhook(self, headers: Mapping[str, str], body: bytes, credentials: dict) -> None:
        h = self.lower_headers(headers)
        secret = credentials.get("webhook_secret") or ""
        if not secret:
            raise ConnectorError("Confluence webhook secret is not configured")
        header = h.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            raise ConnectorError("Confluence webhook is missing a signed JWT")
        try:
            claims = jwt.decode(
                token,
                secret,
                algorithms=["HS256"],
                leeway=min(30, self.replay_window_s),
                options={"require": ["exp"]},
            )
        except jwt.PyJWTError as exc:
            raise ConnectorError(f"invalid Confluence webhook JWT: {exc}") from exc
        client_key = credentials.get("client_key")
        if client_key and claims.get("iss") != client_key:
            raise ConnectorError("Confluence webhook JWT issuer mismatch")
        if claims.get("qsh"):
            method = str(h.get("x-forwarded-method") or "POST")
            path = str(h.get("x-forwarded-path") or "/webhooks/confluence")
            query = str(h.get("x-forwarded-query") or "")
            expected_qsh = hashlib.sha256(f"{method}\n{path}\n{query}".encode()).hexdigest()
            if not hmac.compare_digest(expected_qsh, str(claims["qsh"])):
                raise ConnectorError("Confluence webhook JWT qsh mismatch")

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, credentials: dict
    ) -> WebhookResult:
        self.verify_webhook(headers, body, credentials)
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise ConnectorError("Confluence webhook body is not JSON") from exc
        event = str(payload.get("event") or payload.get("webhookEvent") or "")
        page = payload.get("page") or payload.get("content") or {}
        page_id = str(page.get("id") or "")
        space_key = str((payload.get("space") or {}).get("key") or "")
        delivery_id = "confluence:" + hashlib.sha256(body).hexdigest()[:24]
        token = str(credentials.get("access_token") or "")
        result = WebhookResult(delivery_id=delivery_id)
        if event.startswith("page_"):
            if event.endswith(("trashed", "deleted")):
                if page_id:
                    result.deleted_ids.append(f"confluence:{page_id}")
            elif event.endswith(("created", "updated", "restored")) and page_id:
                result.documents.append(self._page_doc(token, credentials, page_id))
        elif event.startswith("space_") and space_key:
            result.acl_refresh_sources.append(f"space:{space_key}")
        return result

    def _page_acl(self, token: str, credentials: dict, page_id: str, space_key: str) -> list[str]:
        acl = [f"space:{space_key}"] if space_key else []
        permissions = self.get_json(
            f"{self._base(credentials)}/rest/api/content/{page_id}/permission",
            token=token,
            params={"expand": "subjects"},
        )
        found_restriction = False
        for entry in permissions.get("results", []):
            if entry.get("type") != "View":
                continue
            subjects = entry.get("subjects") or {}
            for group in (subjects.get("group") or {}).get("results", []):
                if group.get("name"):
                    acl.append(f"group:{group['name']}")
                    found_restriction = True
            for user in (subjects.get("user") or {}).get("results", []):
                if user.get("email"):
                    acl.append(f"user:{user['email']}")
                    found_restriction = True
        if not found_restriction:
            acl.append("group:all")
        return sorted(set(acl))

    def _page_doc(self, token: str, credentials: dict, page_id: str) -> ConnectorDocument:
        base = self._base(credentials)
        page = self.get_json(
            f"{base}/wiki/api/v2/pages/{page_id}",
            token=token,
            params={"body-format": "storage"},
        )
        space_id = str(page.get("spaceId") or "")
        space_key = ""
        if space_id:
            space = self.get_json(f"{base}/wiki/api/v2/spaces/{space_id}", token=token)
            space_key = str(space.get("key") or "")
        body = (page.get("body") or {}).get("storage") or {}
        content = html_to_text(str(body.get("value") or ""))
        title = str(page.get("title") or page_id)
        return ConnectorDocument(
            doc_id=f"confluence:{page_id}",
            source_type="confluence",
            title=f"{space_key}: {title}" if space_key else title,
            content=f"# {title}\n\n{content}".strip(),
            acl=self._page_acl(token, credentials, page_id, space_key),
            external_id=page_id,
            url=str(page.get("_links", {}).get("webui") or ""),
            updated_at=str(page.get("version", {}).get("createdAt") or ""),
        )

    def backfill(
        self,
        installation: Installation,
        credentials: dict,
        *,
        limit: int | None = None,
        source_id: str | None = None,
    ) -> Iterator[ConnectorDocument]:
        token = str(credentials.get("access_token") or "")
        base = self._base(credentials)
        wanted_key = source_id.removeprefix("space:") if source_id else None
        cursor = ""
        while True:
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = self.get_json(f"{base}/wiki/api/v2/spaces", token=token, params=params)
            for space in data.get("results", []):
                key = str(space.get("key") or "")
                if wanted_key and key != wanted_key:
                    continue
                page_cursor = ""
                while True:
                    page_params = {"limit": 100}
                    if page_cursor:
                        page_params["cursor"] = page_cursor
                    pages = self.get_json(
                        f"{base}/wiki/api/v2/spaces/{space['id']}/pages",
                        token=token,
                        params=page_params,
                    )
                    for page in pages.get("results", []):
                        yield self._page_doc(token, credentials, str(page["id"]))
                        if limit is not None:
                            return
                    links = pages.get("_links") or {}
                    page_cursor = str(links.get("next") or "")
                    if not page_cursor:
                        break
            links = data.get("_links") or {}
            cursor = str(links.get("next") or "")
            if not cursor:
                break

    def refresh_acl(
        self, installation: Installation, credentials: dict, source_id: str
    ) -> Iterator[ConnectorDocument]:
        yield from self.backfill(installation, credentials, source_id=source_id)

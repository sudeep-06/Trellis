"""Google Drive connector: push-channel webhooks + changes.list + OAuth 2.0 backfill."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Iterator, Mapping

from ..db import Installation
from .base import ConnectorBase, ConnectorDocument, ConnectorError, WebhookResult

API = "https://www.googleapis.com/drive/v3"
EXPORTABLE = {
    "application/vnd.google-apps.document",
    "application/vnd.google-apps.spreadsheet",
    "application/vnd.google-apps.presentation",
}
FILE_FIELDS = "id,name,mimeType,parents,modifiedTime,webViewLink,owners,permissions,trashed"


class GoogleDriveConnector(ConnectorBase):
    provider = "gdrive"

    def verify_webhook(self, headers: Mapping[str, str], body: bytes, credentials: dict) -> None:
        h = self.lower_headers(headers)
        expected = credentials.get("channel_token") or ""
        token = h.get("x-goog-channel-token") or ""
        if not expected or not token or not hmac_equal(expected, token):
            raise ConnectorError("Google Drive webhook channel token mismatch")
        channel_id = credentials.get("channel_id")
        if channel_id and h.get("x-goog-channel-id") != channel_id:
            raise ConnectorError("Google Drive webhook channel id mismatch")

    def _permissions_acl(self, permissions: list[dict]) -> list[str]:
        groups: set[str] = set()
        for perm in permissions:
            if perm.get("role") in {"owner", "organizer"}:
                kind = perm.get("type")
                if kind == "user" and perm.get("emailAddress"):
                    groups.add(f"user:{perm['emailAddress']}")
                elif kind == "group" and perm.get("emailAddress"):
                    groups.add(f"group:{perm['emailAddress']}")
                continue
            kind = perm.get("type")
            if kind == "anyone":
                groups.add("group:all")
            elif kind == "domain" and perm.get("domain"):
                groups.add(f"domain:{perm['domain']}")
            elif kind == "group" and perm.get("emailAddress"):
                groups.add(f"group:{perm['emailAddress']}")
            elif kind == "user" and perm.get("emailAddress"):
                groups.add(f"user:{perm['emailAddress']}")
        return sorted(groups)

    def _file_text(self, token: str, file_id: str, mime: str) -> str:
        if mime in EXPORTABLE:
            response = self.request(
                "GET", f"{API}/files/{file_id}/export", token=token, params={"mimeType": "text/plain"}
            )
        elif mime.startswith("text/") or mime in {"application/json", "application/xml"}:
            response = self.request("GET", f"{API}/files/{file_id}", token=token, params={"alt": "media"})
        else:
            return ""
        return response.text.strip()

    def _file_doc(self, token: str, file_id: str) -> ConnectorDocument | None:
        meta = self.get_json(
            f"{API}/files/{file_id}", token=token, params={"fields": FILE_FIELDS}
        )
        if meta.get("trashed"):
            return None
        mime = str(meta.get("mimeType") or "")
        content = self._file_text(token, file_id, mime)
        if not content:
            return None
        title = str(meta.get("name") or file_id)
        acl = self._permissions_acl(meta.get("permissions") or [])
        return ConnectorDocument(
            doc_id=f"gdrive:{file_id}",
            source_type="gdrive",
            title=title,
            content=f"# {title}\n\n{content}".strip(),
            acl=acl,
            external_id=file_id,
            url=str(meta.get("webViewLink") or ""),
            author=str((meta.get("owners") or [{}])[0].get("emailAddress") or ""),
            updated_at=str(meta.get("modifiedTime") or ""),
        )

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, credentials: dict
    ) -> WebhookResult:
        self.verify_webhook(headers, body, credentials)
        h = self.lower_headers(headers)
        token = str(credentials.get("access_token") or "")
        cursor = str(credentials.get("cursor") or "")
        data = self.get_json(
            f"{API}/changes",
            token=token,
            params={"pageToken": cursor, "pageSize": 100, "fields": "nextPageToken,changes"},
        )
        result = WebhookResult(
            delivery_id="gdrive:"
            + str(
                h.get("x-goog-message-number")
                or hashlib.sha256(body + cursor.encode()).hexdigest()[:24]
            ),
            cursor=data.get("nextPageToken"),
        )
        for change in data.get("changes", []):
            file_id = str((change.get("file") or {}).get("id") or "")
            if not file_id:
                continue
            if change.get("removed") or (change.get("file") or {}).get("trashed"):
                result.deleted_ids.append(f"gdrive:{file_id}")
                continue
            # A permission change can revoke or grant access even when the file text is unchanged.
            doc = self._file_doc(token, file_id)
            if doc is not None:
                result.documents.append(doc)
        return result

    def backfill(
        self,
        installation: Installation,
        credentials: dict,
        *,
        limit: int | None = None,
        source_id: str | None = None,
    ) -> Iterator[ConnectorDocument]:
        token = str(credentials.get("access_token") or "")
        target = source_id.removeprefix("file:") if source_id else None
        if target:
            doc = self._file_doc(token, target)
            if doc is not None:
                yield doc
            return
        page_token = ""
        while True:
            params = {
                "q": "trashed = false",
                "pageSize": 100,
                "fields": "nextPageToken,files(id,name,mimeType)",
            }
            if page_token:
                params["pageToken"] = page_token
            data = self.get_json(f"{API}/files", token=token, params=params)
            for item in data.get("files", []):
                mime = str(item.get("mimeType") or "")
                if mime not in EXPORTABLE and not mime.startswith("text/") and mime not in {
                    "application/json",
                    "application/xml",
                }:
                    continue
                doc = self._file_doc(token, str(item["id"]))
                if doc is not None:
                    yield doc
                    if limit is not None:
                        return
            page_token = str(data.get("nextPageToken") or "")
            if not page_token:
                break

    def refresh_acl(
        self, installation: Installation, credentials: dict, source_id: str
    ) -> Iterator[ConnectorDocument]:
        yield from self.backfill(installation, credentials, source_id=source_id)


def hmac_equal(expected: str, actual: str) -> bool:
    import hmac

    return hmac.compare_digest(expected.encode("utf-8"), actual.encode("utf-8"))


def new_channel_token() -> str:
    return secrets.token_urlsafe(24)

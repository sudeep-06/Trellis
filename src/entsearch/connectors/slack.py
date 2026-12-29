"""Slack connector: Events API webhooks + OAuth v2 backfill."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Iterator, Mapping

from ..db import Installation
from .base import ConnectorBase, ConnectorDocument, ConnectorError, WebhookResult

API = "https://slack.com/api"


class SlackConnector(ConnectorBase):
    provider = "slack"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._channel_cache: dict[str, dict] = {}

    def verify_webhook(self, headers: Mapping[str, str], body: bytes, credentials: dict) -> None:
        h = self.lower_headers(headers)
        secret = credentials.get("webhook_secret") or ""
        if not secret:
            raise ConnectorError("Slack webhook secret is not configured")
        signature = h.get("x-slack-signature", "")
        timestamp = h.get("x-slack-request-timestamp", "")
        if not signature or not timestamp:
            raise ConnectorError("Slack webhook is missing signature headers")
        try:
            ts = int(timestamp)
        except ValueError as exc:
            raise ConnectorError("Slack webhook has an invalid timestamp") from exc
        if abs(time.time() - ts) > self.replay_window_s:
            raise ConnectorError("Slack webhook timestamp is outside the replay window")
        base = f"v0:{ts}:".encode() + body
        expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise ConnectorError("Slack webhook signature mismatch")

    def _api(self, method: str, token: str, params: dict | None = None) -> dict:
        data = self.get_json(f"{API}/{method}", token=token, params=params)
        if data.get("ok") is False:
            raise ConnectorError(f"Slack API {method} error: {data.get('error', 'unknown')}")
        return data

    def _channel_info(self, token: str, channel_id: str) -> dict:
        cached = self._channel_cache.get(channel_id)
        if cached is not None:
            return cached
        info = self._api("conversations.info", token, {"channel": channel_id}).get("channel", {})
        self._channel_cache[channel_id] = info
        return info

    def _channel_acl(self, token: str, channel_id: str) -> list[str]:
        info = self._channel_info(token, channel_id)
        if info.get("is_private"):
            return [f"channel:{channel_id}"]
        return ["group:all"]

    def _message_doc(
        self, token: str, channel_id: str, message: dict, acl: list[str] | None = None
    ) -> ConnectorDocument:
        ts = str(message.get("ts") or "")
        channel_name = self._channel_info(token, channel_id).get("name", channel_id)
        text = str(message.get("text") or "")
        author = str(message.get("user") or message.get("username") or "")
        title = f"#{channel_name} · {author or 'message'} · {ts}"
        return ConnectorDocument(
            doc_id=f"slack:{channel_id}:{ts}",
            source_type="slack",
            title=title,
            content=f"#{channel_name} | {author} | {ts}\n{text}",
            acl=acl if acl is not None else self._channel_acl(token, channel_id),
            external_id=f"{channel_id}:{ts}",
            url=f"https://slack.com/archives/{channel_id}/p{ts.replace('.', '')}",
            author=author,
            updated_at=ts,
        )

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, credentials: dict
    ) -> WebhookResult:
        self.verify_webhook(headers, body, credentials)
        h = self.lower_headers(headers)
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise ConnectorError("Slack webhook body is not JSON") from exc
        delivery_id = "slack:" + str(
            payload.get("event_id") or f"{h.get('x-slack-request-timestamp', '')}:{h.get('x-slack-signature', '')[:24]}"
        )
        if payload.get("type") == "url_verification":
            return WebhookResult(ack=str(payload.get("challenge") or ""), delivery_id=delivery_id)
        event = payload.get("event") or {}
        kind = event.get("type")
        token = str(credentials.get("access_token") or "")
        channel_id = str(event.get("channel") or "")
        result = WebhookResult(delivery_id=delivery_id)
        if kind == "message":
            subtype = event.get("subtype")
            if subtype == "message_deleted":
                deleted_ts = str(event.get("deleted_ts") or "")
                if channel_id and deleted_ts:
                    result.deleted_ids.append(f"slack:{channel_id}:{deleted_ts}")
                return result
            if subtype not in (None, "thread_broadcast") or event.get("bot_id"):
                return result
            if channel_id and event.get("ts"):
                result.documents.append(self._message_doc(token, channel_id, event))
        elif kind in {"channel_deleted", "channel_archive"} and channel_id:
            result.acl_refresh_sources.append(f"channel:{channel_id}")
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
        wanted_channel = source_id.removeprefix("channel:") if source_id else None
        cursor = ""
        channels: list[str] = []
        while True:
            params = {"types": "public_channel,private_channel", "limit": "200"}
            if cursor:
                params["cursor"] = cursor
            data = self._api("conversations.list", token, params)
            for channel in data.get("channels", []):
                cid = str(channel.get("id") or "")
                if cid and (wanted_channel is None or cid == wanted_channel):
                    channels.append(cid)
            cursor = str((data.get("response_metadata") or {}).get("next_cursor") or "")
            if not cursor:
                break
        for channel_id in channels:
            acl = self._channel_acl(token, channel_id)
            history_cursor = ""
            while True:
                params = {"channel": channel_id, "limit": "200"}
                if history_cursor:
                    params["cursor"] = history_cursor
                data = self._api("conversations.history", token, params)
                for message in data.get("messages", []):
                    ts = str(message.get("ts") or "")
                    if message.get("thread_ts") and message["thread_ts"] != ts:
                        continue  # fetched with replies below
                    yield self._message_doc(token, channel_id, message, acl=acl)
                    if limit is not None:
                        return
                    if int(message.get("reply_count") or 0) > 0:
                        replies = self._api(
                            "conversations.replies",
                            token,
                            {"channel": channel_id, "ts": message["thread_ts"] or ts},
                        )
                        for reply in replies.get("messages", [])[1:]:
                            yield self._message_doc(token, channel_id, reply, acl=acl)
                            if limit is not None:
                                return
                history_cursor = str((data.get("response_metadata") or {}).get("next_cursor") or "")
                if not history_cursor:
                    break

    def refresh_acl(
        self, installation: Installation, credentials: dict, source_id: str
    ) -> Iterator[ConnectorDocument]:
        yield from self.backfill(installation, credentials, source_id=source_id)

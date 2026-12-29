"""Real connectors: encryption, OAuth, webhook signatures, dedupe, ACL sync and backfill."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from functools import lru_cache
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from entsearch import api
from entsearch.config import Settings
from entsearch.connectors import CredentialCipher, OAuthClient, github_app_jwt
from entsearch.connectors.base import ConnectorError
from entsearch.connectors.confluence import ConfluenceConnector, html_to_text
from entsearch.connectors.gdrive import GoogleDriveConnector
from entsearch.connectors.github import GitHubConnector
from entsearch.connectors.service import ConnectorService
from entsearch.connectors.slack import SlackConnector
from entsearch.db import MemoryJobStore
from entsearch.jobs import JobManager
from entsearch.store import ChunkStore

ISSUER = "https://idp.example.com/realms/trellis"
KEY = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
SLACK_SECRET = "slack-signing-secret"
GITHUB_SECRET = "github-webhook-secret"
CONFLUENCE_SECRET = "atlassian-connect-secret-32-bytes-long"
DRIVE_CHANNEL_TOKEN = "drive-channel-token"


@lru_cache
def app_private_key() -> str:
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


GITHUB_CREDS = {"app_id": "1", "private_key": app_private_key(), "installation_id": "1"}


def make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "openrouter_api_key": "",
        "embedding_provider": "hashing",
        "rerank_provider": "lexical",
        "generation_provider": "extractive",
        "qdrant_url": "",
        "qdrant_local_path": str(tmp_path / "qdrant"),
        "qdrant_collection": "connectors_test",
        "access_tokens": "admin=admin:group:all;eng=eng:group:engineering;team=team:team:platform",
        "allow_anonymous": False,
        "auth_mode": "tokens",
        "connector_encryption_key": KEY,
        "webhook_replay_window_s": 300,
        "chunk_size": 600,
        "chunk_overlap": 0,
        "access_policy_path": str(Path(__file__).resolve().parents[1] / "config" / "access_policy.json"),
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def slack_headers(body: bytes, *, ts: int | None = None, secret: str = SLACK_SECRET) -> dict[str, str]:
    timestamp = str(int(time.time()) if ts is None else ts)
    signature = "v0=" + hmac.new(
        secret.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256
    ).hexdigest()
    return {
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": signature,
        "Content-Type": "application/json",
    }


def github_headers(body: bytes, *, secret: str = GITHUB_SECRET, event: str = "issues") -> dict[str, str]:
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {
        "X-Hub-Signature-256": signature,
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": "delivery-" + hashlib.sha256(body).hexdigest()[:12],
        "Content-Type": "application/json",
    }


def confluence_headers(body: bytes, *, secret: str = CONFLUENCE_SECRET, expired: bool = False) -> dict[str, str]:
    now = int(time.time())
    method, path, query = "POST", "/webhooks/confluence", ""
    qsh = hashlib.sha256(f"{method}\n{path}\n{query}".encode()).hexdigest()
    claims = {
        "iss": "client-key-1",
        "exp": now - 100 if expired else now + 300,
        "qsh": qsh,
        "jti": hashlib.sha256(body).hexdigest()[:16],
    }
    token = jwt.encode(claims, secret, algorithm="HS256")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def provider_transport(state: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path.endswith(("/oauth.v2.access", "/oauth/token")):
            return httpx.Response(
                200,
                json={
                    "access_token": "oauth-access",
                    "refresh_token": "oauth-refresh",
                    "expires_in": 3600,
                    "ok": True,
                    "authed_user": {"access_token": "oauth-access"},
                },
            )
        # Slack
        if path.endswith("/conversations.info"):
            return httpx.Response(
                200, json={"ok": True, "channel": {"id": "C1", "name": "eng", "is_private": True}}
            )
        if path.endswith("/conversations.list"):
            return httpx.Response(200, json={"ok": True, "channels": state.get("slack_channels", [])})
        if path.endswith("/conversations.history"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        {"ts": "1700000000.000100", "text": "Shard routing was stale.", "user": "U1"}
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
        if path.endswith("/conversations.replies"):
            return httpx.Response(200, json={"ok": True, "messages": []})
        # GitHub
        if path.endswith("/app/installations/1/access_tokens"):
            return httpx.Response(200, json={"token": "ghs-installation-token", "expires_at": "2099-01-01T00:00:00Z"})
        if path == "/repos/acme/private":
            return httpx.Response(200, json={"full_name": "acme/private", "private": True})
        if path.endswith("/graphql"):
            return httpx.Response(200, json={"data": {"repository": {"teams": {"nodes": [{"slug": "platform"}]}}}})
        if path == "/repos/acme/private/issues/812":
            return httpx.Response(200, json={"number": 812, "title": "Reroute shards", "body": "Fix stale table", "html_url": "https://github.com/acme/private/issues/812"})
        if path == "/repos/acme/private/issues/812/comments":
            return httpx.Response(200, json=[{"body": "Shipped behind a flag", "user": {"login": "dev"}}])
        if path == "/repos/acme/private/releases/12":
            return httpx.Response(200, json={"id": 12, "tag_name": "v1.2", "name": "Release 1.2", "body": "Notes"})
        if path == "/installation/repositories":
            repos = state.get("github_repos", [{"full_name": "acme/private"}])
            return httpx.Response(200, json={"repositories": repos, "has_more": False})
        if path == "/repos/acme/private/issues":
            return httpx.Response(200, json=[{"number": 812, "title": "Reroute shards"}])
        if path == "/repos/acme/private/releases":
            return httpx.Response(200, json=[{"id": 12, "tag_name": "v1.2"}])
        # Confluence
        if path.endswith("/wiki/api/v2/pages/100"):
            return httpx.Response(200, json={"id": "100", "title": "Deploy notes", "spaceId": "7", "body": {"storage": {"value": "<p>Use the canary lock</p><p>before rollback.</p>"}}})
        if path.endswith("/wiki/api/v2/spaces/7"):
            return httpx.Response(200, json={"id": "7", "key": "ENG"})
        if path.endswith("/rest/api/content/100/permission"):
            return httpx.Response(200, json={"results": [{"type": "View", "subjects": {"group": {"results": [{"name": "engineering"}]}}}]})
        if path.endswith("/wiki/api/v2/spaces"):
            return httpx.Response(200, json={"results": [{"id": "7", "key": "ENG"}], "_links": {}})
        if path.endswith("/wiki/api/v2/spaces/7/pages"):
            return httpx.Response(200, json={"results": [{"id": "100"}], "_links": {}})
        # Google Drive
        if path.endswith("/drive/v3/changes"):
            return httpx.Response(200, json=state.get("drive_changes", {"nextPageToken": "token-2", "changes": []}))
        if path.endswith("/drive/v3/files") and params.get("alt") == "media":
            return httpx.Response(200, text="Drive file body about canary rollback.")
        if path.endswith("/export"):
            return httpx.Response(200, text="Google Doc body about canary rollback.")
        if path == "/drive/v3/files/file-1" or path == "/drive/v3/files/file-2":
            file_id = path.rsplit("/", 1)[-1]
            if params.get("alt") == "media":
                return httpx.Response(200, text="Drive file body")
            return httpx.Response(
                200,
                json={
                    "id": file_id,
                    "name": "Runbook",
                    "mimeType": "text/plain" if file_id == "file-1" else "image/png",
                    "trashed": False,
                    "permissions": [{"type": "anyone"}, {"type": "user", "emailAddress": "alice@corp.com"}],
                },
            )
        if path == "/drive/v3/files":
            return httpx.Response(200, json={"files": [{"id": "file-1", "name": "Runbook", "mimeType": "text/plain"}]})
        return httpx.Response(404, json={"error": f"unhandled {path}"})

    return httpx.MockTransport(handler)


def make_service(settings: Settings, state: dict | None = None, *, background: bool = False, store=None, qdrant_store=None):
    transport = provider_transport(state or {})
    oauth = OAuthClient(transport=transport)
    cipher = CredentialCipher.from_settings(settings)
    factory = lambda manager: ConnectorService(
        manager, settings=settings, cipher=cipher, oauth=oauth, background=False
    )
    manager = JobManager(
        settings,
        store=store or MemoryJobStore(),
        qdrant_store=qdrant_store,
        connector_service_factory=factory,
    )
    service = factory(manager)
    return service, manager, oauth


def test_credential_cipher_roundtrip_and_fail_closed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    cipher = CredentialCipher.from_settings(settings)
    token = '{"access_token": "secret"}'
    blob = cipher.encrypt(token, provider="github", installation_id="github:1")
    assert blob != token
    assert cipher.decrypt(blob, provider="github", installation_id="github:1") == token
    with pytest.raises(ConnectorError, match="decrypt"):
        cipher.decrypt(blob, provider="slack", installation_id="github:1")
    with pytest.raises(ConnectorError, match="decrypt"):
        cipher.decrypt(blob, provider="github", installation_id="github:2")

    with pytest.raises(ConnectorError, match="required"):
        CredentialCipher.from_settings(make_settings(tmp_path, connector_encryption_key=""))
    key_file = tmp_path / "key.txt"
    key_file.write_text(KEY, encoding="utf-8")
    assert CredentialCipher.from_settings(
        make_settings(tmp_path, connector_encryption_key="", connector_encryption_key_file=str(key_file))
    ).decrypt(blob, provider="github", installation_id="github:1") == token


def test_slack_signature_challenge_message_and_delete() -> None:
    client = httpx.Client(transport=provider_transport({}))
    connector = SlackConnector(http_client=client)
    creds = {"webhook_secret": SLACK_SECRET, "access_token": "xoxb"}
    challenge = json.dumps({"type": "url_verification", "challenge": "challenge-token"}).encode()
    assert connector.parse_webhook(slack_headers(challenge), challenge, creds).ack == "challenge-token"

    bad = slack_headers(challenge, secret="wrong")
    with pytest.raises(ConnectorError, match="signature"):
        connector.verify_webhook(bad, challenge, creds)
    with pytest.raises(ConnectorError, match="replay window"):
        connector.verify_webhook(slack_headers(challenge, ts=int(time.time()) - 999), challenge, creds)

    event = json.dumps(
        {
            "event_id": "Ev1",
            "team_id": "T1",
            "event": {
                "type": "message",
                "channel": "C1",
                "ts": "1700000000.000100",
                "text": "Shard routing was stale.",
                "user": "U1",
            },
        }
    ).encode()
    result = connector.parse_webhook(slack_headers(event), event, creds)
    assert result.delivery_id == "slack:Ev1"
    assert len(result.documents) == 1
    doc = result.documents[0]
    assert doc.doc_id == "slack:C1:1700000000.000100"
    assert doc.acl == ["channel:C1"]
    assert "Shard routing was stale." in doc.content

    deleted = json.dumps(
        {
            "event_id": "Ev2",
            "team_id": "T1",
            "event": {"type": "message", "subtype": "message_deleted", "channel": "C1", "deleted_ts": "1700000000.000100"},
        }
    ).encode()
    assert connector.parse_webhook(slack_headers(deleted), deleted, creds).deleted_ids == [
        "slack:C1:1700000000.000100"
    ]
    archived = json.dumps(
        {"event_id": "Ev3", "team_id": "T1", "event": {"type": "channel_archive", "channel": "C1"}}
    ).encode()
    assert connector.parse_webhook(slack_headers(archived), archived, creds).acl_refresh_sources == [
        "channel:C1"
    ]
    client.close()


def test_github_signature_issue_release_and_app_jwt() -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    claims = jwt.decode(github_app_jwt(123, pem), private.public_key(), algorithms=["RS256"])
    assert claims["iss"] == "123" and claims["exp"] - claims["iat"] == 600

    state: dict = {}
    client = httpx.Client(transport=provider_transport(state))
    connector = GitHubConnector(http_client=client)
    creds = {"webhook_secret": GITHUB_SECRET, "access_token": "ghs"}
    payload = json.dumps(
        {
            "action": "opened",
            "installation": {"id": 1},
            "repository": {"full_name": "acme/private"},
            "issue": {"number": 812},
        }
    ).encode()
    with pytest.raises(ConnectorError, match="signature mismatch"):
        connector.parse_webhook(github_headers(payload, secret="wrong"), payload, creds)

    result = connector.parse_webhook(github_headers(payload), payload, creds)
    assert result.delivery_id.startswith("github:delivery-")
    assert len(result.documents) == 1
    doc = result.documents[0]
    assert doc.doc_id == "github:acme/private:issue/812"
    assert doc.acl == ["repo:acme/private", "team:platform"]
    assert "Shipped behind a flag" in doc.content

    deleted = json.dumps(
        {
            "action": "deleted",
            "installation": {"id": 1},
            "repository": {"full_name": "acme/private"},
            "issue": {"number": 812},
        }
    ).encode()
    assert connector.parse_webhook(github_headers(deleted), deleted, creds).deleted_ids == [
        "github:acme/private:issue/812"
    ]
    privacy = json.dumps(
        {"action": "privacy_changed", "installation": {"id": 1}, "repository": {"full_name": "acme/private"}}
    ).encode()
    assert connector.parse_webhook(
        github_headers(privacy, event="repository"), privacy, creds
    ).acl_refresh_sources == ["repo:acme/private"]
    client.close()


def test_confluence_jwt_and_page_restrictions() -> None:
    assert html_to_text("<p>Use the <b>canary lock</b></p><p>before rollback.</p>") == (
        "Use the canary lock\nbefore rollback."
    )
    client = httpx.Client(transport=provider_transport({}))
    connector = ConfluenceConnector(http_client=client)
    creds = {
        "webhook_secret": CONFLUENCE_SECRET,
        "access_token": "atlassian-token",
        "client_key": "client-key-1",
        "cloud_id": "cloud-1",
    }
    payload = json.dumps(
        {"event": "page_updated", "page": {"id": "100"}, "space": {"key": "ENG"}}
    ).encode()
    with pytest.raises(ConnectorError, match="invalid Confluence webhook JWT"):
        connector.parse_webhook(confluence_headers(payload, expired=True), payload, creds)
    with pytest.raises(ConnectorError, match="issuer mismatch"):
        connector.parse_webhook(
            confluence_headers(payload, secret=CONFLUENCE_SECRET), payload, {**creds, "client_key": "other"}
        )
    result = connector.parse_webhook(confluence_headers(payload), payload, creds)
    assert result.documents[0].doc_id == "confluence:100"
    assert result.documents[0].acl == ["group:engineering", "space:ENG"]
    assert "Use the canary lock" in result.documents[0].content

    trashed = json.dumps({"event": "page_trashed", "page": {"id": "100"}}).encode()
    assert connector.parse_webhook(confluence_headers(trashed), trashed, creds).deleted_ids == [
        "confluence:100"
    ]
    client.close()


def test_gdrive_channel_token_changes_and_acl() -> None:
    state = {
        "drive_changes": {
            "nextPageToken": "token-3",
            "changes": [
                {"file": {"id": "file-1"}, "changeType": "file"},
                {"file": {"id": "file-2"}, "removed": True},
            ],
        }
    }
    client = httpx.Client(transport=provider_transport(state))
    connector = GoogleDriveConnector(http_client=client)
    creds = {
        "channel_token": DRIVE_CHANNEL_TOKEN,
        "channel_id": "chan-1",
        "access_token": "drive-token",
        "cursor": "token-1",
    }
    headers = {
        "X-Goog-Channel-Token": DRIVE_CHANNEL_TOKEN,
        "X-Goog-Channel-ID": "chan-1",
        "X-Goog-Message-Number": "42",
    }
    with pytest.raises(ConnectorError, match="channel token"):
        connector.parse_webhook({**headers, "X-Goog-Channel-Token": "bad"}, b"", creds)
    result = connector.parse_webhook(headers, b"", creds)
    assert result.cursor == "token-3"
    assert result.delivery_id == "gdrive:42"
    assert [d.doc_id for d in result.documents] == ["gdrive:file-1"]
    assert result.documents[0].acl == ["group:all", "user:alice@corp.com"]
    assert result.deleted_ids == ["gdrive:file-2"]
    client.close()


def test_connector_service_dedupe_and_qdrant_acl(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    service, manager, _ = make_service(settings)
    try:
        inst = service.install(
            "github",
            installation_id="github:1",
            credentials=GITHUB_CREDS,
            webhook_secret=GITHUB_SECRET,
        )
        assert inst.encrypted_credentials != "garbage"
        assert GITHUB_SECRET not in inst.encrypted_credentials

        payload = json.dumps(
            {
                "action": "opened",
                "installation": {"id": 1},
                "repository": {"full_name": "acme/private"},
                "issue": {"number": 812},
            }
        ).encode()
        headers = github_headers(payload)
        # Invalid signature must be rejected before the delivery ID is consumed.
        with pytest.raises(ConnectorError, match="signature"):
            service.handle_webhook("github", github_headers(payload, secret="wrong"), payload)

        result = service.handle_webhook("github", headers, payload)
        assert result.documents[0].acl == ["repo:acme/private", "team:platform"]
        assert manager.store.get_job(result.job_id).status == "succeeded"
        store = ChunkStore(settings)
        chunks = store.get_document("github:acme/private:issue/812")
        assert chunks and "Shipped behind a flag" in chunks[0].text
        assert set(chunks[0].acl) == {"repo:acme/private", "team:platform"}

        jobs_before = len(manager.store.list_jobs())
        duplicate = service.handle_webhook("github", headers, payload)
        assert duplicate.job_id == ""
        assert len(manager.store.list_jobs()) == jobs_before
        store.close()
    finally:
        service.close()


def test_acl_revocation_tombstones_documents(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    state: dict = {"github_repos": []}  # deleted repo is no longer in the installation
    store = ChunkStore(settings)
    service, manager, _ = make_service(settings, state=state, qdrant_store=store)
    try:
        service.install(
            "github",
            installation_id="github:1",
            credentials=GITHUB_CREDS,
            webhook_secret=GITHUB_SECRET,
        )
        ingest_documents_from = __import__("entsearch.ingest", fromlist=["ingest_documents"]).ingest_documents
        ingest_documents_from(
            [__import__("entsearch.models", fromlist=["Document"]).Document(
                doc_id="github:acme/private:issue/1",
                source_type="github",
                title="Old issue",
                content="Sensitive private repo content about shard routing.",
                allowed_groups=["repo:acme/private"],
            )],
            settings,
            store,
            job_store=manager.store,
        )
        assert store.count() == 1
        payload = json.dumps(
            {"action": "deleted", "installation": {"id": 1}, "repository": {"full_name": "acme/private"}}
        ).encode()
        result = service.handle_webhook("github", github_headers(payload, event="repository"), payload)
        assert store.count() == 0
        assert manager.store.get_document("github:acme/private:issue/1").status == "deleted"
        assert result.job_id
    finally:
        service.close()


def test_connector_backfill_job(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    service, manager, _ = make_service(settings)
    try:
        inst = service.install(
            "github",
            installation_id="github:1",
            credentials=GITHUB_CREDS,
            webhook_secret=GITHUB_SECRET,
        )
        job = manager.submit(
            "connector_backfill", {"installation_id": inst.installation_id, "limit": 1}, background=False
        )
        assert job.status == "succeeded"
        assert job.result["documents"] == 1
        assert manager.store.get_installation(inst.installation_id).last_sync_at
        store = ChunkStore(settings)
        assert store.count() >= 1
        store.close()
    finally:
        service.close()


def test_api_webhooks_and_admin_connector_endpoints(tmp_path: Path, monkeypatch) -> None:
    settings = make_settings(tmp_path)
    state: dict = {}
    transport = provider_transport(state)
    oauth = OAuthClient(transport=transport)

    def make_connector_service(manager, *, settings=None, cipher=None, background=True):
        settings = settings or manager.settings
        return ConnectorService(
            manager,
            settings=settings,
            cipher=cipher or CredentialCipher.from_settings(settings),
            oauth=oauth,
            background=False,
        )

    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr("entsearch.connectors.service.ConnectorService", make_connector_service)
    with TestClient(api.create_app()) as client:
        admin = {"Authorization": "Bearer admin"}
        eng = {"Authorization": "Bearer eng"}

        assert client.get("/connectors").status_code == 401
        assert client.get("/connectors", headers=eng).status_code == 403
        assert client.get("/connectors", headers=admin).json() == []

        slack_install = client.post(
            "/connectors/slack",
            headers=admin,
            json={
                "installation_id": "slack:T1",
                "credentials": {"access_token": "xoxb", "team_id": "T1"},
                "webhook_secret": SLACK_SECRET,
            },
        )
        assert slack_install.status_code == 201

        challenge = json.dumps(
            {"type": "url_verification", "challenge": "abc", "team_id": "T1"}
        ).encode()
        assert client.post("/webhooks/slack", content=challenge, headers=slack_headers(challenge)).json() == {
            "challenge": "abc"
        }
        assert client.post("/webhooks/slack", content=challenge, headers=slack_headers(challenge, secret="bad")).status_code == 401
        assert client.post("/webhooks/unknown", content=b"{}").status_code == 401

        res = client.post(
            "/connectors/github",
            headers=admin,
            json={
                "installation_id": "github:1",
                "credentials": GITHUB_CREDS,
                "webhook_secret": GITHUB_SECRET,
            },
        )
        assert res.status_code == 201 and res.json()["installation_id"] == "github:1"
        listed = client.get("/connectors", headers=admin).json()
        assert len(listed) == 2
        assert all("credentials" not in inst and "webhook_secret" not in inst for inst in listed)

        backfill = client.post("/connectors/github/backfill", headers=admin, json={"installation_id": "github:1"})
        assert backfill.status_code == 202
        job = client.get(f"/jobs/{backfill.json()['job_id']}", headers=admin).json()
        assert job["status"] == "succeeded" and job["result"]["documents"] >= 1

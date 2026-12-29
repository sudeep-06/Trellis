# Real data connectors (Phase 3C)

Trellis replaces static JSONL corpora with signed webhooks + OAuth-backed backfill for
Slack, GitHub, Confluence and Google Drive. Every connector emits `ConnectorDocument`
objects whose `acl` list uses the same namespaced groups as Keycloak JWT claims (see
[docs/keycloak.md](keycloak.md)), and all writes go through the durable ingestion queue
(see [docs/ingestion-queue.md](ingestion-queue.md)).

## Prerequisites

Set a 32-byte encryption key (base64url or hex) via `CONNECTOR_ENCRYPTION_KEY`, or mount
a KMS-decrypted key file and set `CONNECTOR_ENCRYPTION_KEY_FILE`. OAuth refresh tokens,
access tokens, GitHub App private keys and webhook signing secrets are stored encrypted
with AES-256-GCM and AAD bound to `provider:installation_id`. Missing key = fail closed
(`503` on connector endpoints).

Register an installation (admin token required):

```bash
curl -X POST https://api.example.com/connectors/github \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{
    "installation_id": "github:12345",
    "credentials": {"app_id": "...", "private_key": "...", "installation_id": "12345"},
    "webhook_secret": "...",
    "tenant_id": "default"
  }'
```

`GET /connectors` lists installation metadata only — never credentials or secrets.
`POST /connectors/{provider}/backfill` queues a `connector_backfill` job.

## Provider setup

| Provider | Auth | Webhook verification | ACL groups |
| --- | --- | --- | --- |
| **slack** | OAuth v2 (`channels:history`, `groups:history`, `users:read`) | `v0=<hmac-sha256>` of `v0:{timestamp}:{raw_body}` with `X-Slack-Request-Timestamp` replay window | `channel:<id>` for private channels, `group:all` for public |
| **github** | GitHub App (RS256 app JWT → installation access token) | `X-Hub-Signature-256=sha256=<hmac-sha256>` with `X-GitHub-Delivery` | `group:all` for public repos; `repo:<owner>/<name>` + `team:<slug>` from repository teams for private repos |
| **confluence** | Atlassian OAuth 2.0 (3LO) | Atlassian Connect HS256 JWT in `Authorization: Bearer` with `exp`, `iss`, optional `qsh` | `space:<key>` + `group:<name>` / `user:<email>` from page view restrictions, or `group:all` when unrestricted |
| **gdrive** | OAuth 2.0 (`drive.readonly`) | `X-Goog-Channel-Token` constant-time compare + channel ID from `changes.watch` | `group:all` (anyone), `domain:<domain>`, `group:<email>`, `user:<email>` from effective Drive permissions |

### Slack

Subscribe to `message.channels`, `message.groups`, `channel_archive`, `channel_deleted`
and `url_verification`. `message_deleted` emits a tombstone for `slack:<channel>:<ts>`.
Channel archive/delete revokes all indexed docs in that channel and queues a backfill.
Backfill uses `conversations.list`, `conversations.history` and `conversations.replies`
to index threads.

### GitHub

Install a GitHub App with Issues, Pull Requests, Contents, Metadata and Webhooks
permissions. Subscribe to `issues`, `pull_request`, `issue_comment`, `release` and
`repository`. Documents are `github:<owner>/<repo>:issue/<number>` (issue/PR body plus
comments) and `github:<owner>/<repo>:release/<tag>`. `repository.privacy_changed`,
`renamed`, `transferred` and `deleted` trigger ACL revocation plus backfill.

### Confluence

Create an Atlassian Connect descriptor with webhooks for `page_created`,
`page_updated`, `page_trashed`, `page_restored` and `space_*`, or configure Confluence
Cloud webhooks with a shared secret. Import the shared secret as `webhook_secret` and
the client key as `client_key` in `credentials`, plus `cloud_id` (or `base_url`) and
OAuth 2.0 `refresh_token`, `client_id`, `client_secret`. Storage XHTML is converted to
plain text; view restrictions are read from `/rest/api/content/{id}/permission`.
Because Cloud webhooks do not reliably cover every permission change, schedule a
periodic space backfill.

### Google Drive

Complete OAuth 2.0 with `drive.readonly`, then register a push channel with
`changes.watch` (store the generated `channel_token` and `channel_id` in `credentials`
and pass `channel_token` as `webhook_secret`). Webhooks contain no payload; Trellis
calls `changes.list(startPageToken=cursor)` to obtain authoritative file/permission
changes and persists `nextPageToken` in `connector_installations.cursor`. Google Docs,
Sheets, Slides and plain text/JSON files are exported via `files.export` / `alt=media`;
binary files are skipped. Re-register the push channel before its Google expiration.

## Security & reliability

- **Signature first:** every webhook is verified against the provider secret before any
  delivery ID is consumed or OAuth token refresh happens (`401` on failure).
- **Replay protection:** Slack timestamps are checked against `WEBHOOK_REPLAY_WINDOW_S`;
  Confluence JWT `exp` uses a 30s leeway.
- **Delivery dedupe:** `webhook_deliveries.delivery_id` is a primary key (unique index
  in Postgres), so replays return `{"status": "duplicate"}` without enqueueing a job.
- **Permission revocation:** channel/repo/space changes emit tombstones for all active
  documents in `documents` whose `acl` intersects the changed source, followed by a
  `connector_backfill` job. Token refresh rotates encrypted refresh tokens in place.
- **Offline tests:** `tests/test_connectors.py` signs real webhooks and drives all four
  connectors through `httpx.MockTransport` with no external network calls.

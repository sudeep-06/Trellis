"""GitHub App connector: signed webhooks, installation tokens and permission-aware backfill."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator, Mapping

from ..db import Installation
from .base import ConnectorBase, ConnectorDocument, ConnectorError, WebhookResult

API = "https://api.github.com"


class GitHubConnector(ConnectorBase):
    provider = "github"

    def verify_webhook(self, headers: Mapping[str, str], body: bytes, credentials: dict) -> None:
        h = self.lower_headers(headers)
        secret = credentials.get("webhook_secret") or ""
        if not secret:
            raise ConnectorError("GitHub webhook secret is not configured")
        signature = h.get("x-hub-signature-256", "")
        if not signature.startswith("sha256="):
            raise ConnectorError("GitHub webhook is missing X-Hub-Signature-256")
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise ConnectorError("GitHub webhook signature mismatch")

    def _repo_acl(self, token: str, owner: str, repo: str) -> list[str]:
        info = self.get_json(f"{API}/repos/{owner}/{repo}", token=token)
        if not info.get("private"):
            return ["group:all"]
        acl = [f"repo:{owner}/{repo}"]
        try:
            response = self.request(
                "POST",
                f"{API}/graphql",
                token=token,
                json_body={
                    "query": "query($owner:String!,$name:String!){repository(owner:$owner,name:$name)"
                    "{teams(first:100){nodes{slug}}}}",
                    "variables": {"owner": owner, "name": repo},
                },
            )
            teams = (
                (response.json().get("data") or {}).get("repository") or {}
            ).get("teams", {}).get("nodes", [])
            acl.extend(f"team:{t['slug']}" for t in teams if isinstance(t, dict) and t.get("slug"))
        except (ConnectorError, ValueError, AttributeError):
            pass  # fail closed: private repo stays restricted to repo:<name>
        return sorted(set(acl))

    @staticmethod
    def _repo_from_payload(payload: dict) -> tuple[str, str]:
        repo = payload.get("repository") or {}
        full_name = str(repo.get("full_name") or "")
        owner, _, name = full_name.partition("/")
        if not owner or not name:
            raise ConnectorError("GitHub webhook has no repository full_name")
        return owner, name

    def _issue_doc(
        self, token: str, owner: str, repo: str, number: int, acl: list[str] | None = None
    ) -> ConnectorDocument:
        url = f"{API}/repos/{owner}/{repo}/issues/{number}"
        issue = self.get_json(url, token=token)
        comments = self.get_json(f"{url}/comments", token=token, params={"per_page": 100})
        acl = acl if acl is not None else self._repo_acl(token, owner, repo)
        parts = [f"#{issue.get('title') or number}", str(issue.get("body") or "")]
        comment_list = comments if isinstance(comments, list) else comments.get("items", [])
        for comment in comment_list:
            author = (comment.get("user") or {}).get("login", "unknown")
            parts.append(f"\n{author} commented:\n{comment.get('body') or ''}")
        return ConnectorDocument(
            doc_id=f"github:{owner}/{repo}:issue/{number}",
            source_type="github",
            title=f"{owner}/{repo} #{number}: {issue.get('title') or ''}",
            content="\n".join(part for part in parts if part).strip(),
            acl=acl,
            external_id=f"{owner}/{repo}/issues/{number}",
            url=str(issue.get("html_url") or ""),
            author=str((issue.get("user") or {}).get("login") or ""),
            updated_at=str(issue.get("updated_at") or ""),
        )

    def _release_doc(
        self, token: str, owner: str, repo: str, release_id: int, acl: list[str] | None = None
    ) -> ConnectorDocument:
        release = self.get_json(f"{API}/repos/{owner}/{repo}/releases/{release_id}", token=token)
        acl = acl if acl is not None else self._repo_acl(token, owner, repo)
        tag = str(release.get("tag_name") or release_id)
        return ConnectorDocument(
            doc_id=f"github:{owner}/{repo}:release/{tag}",
            source_type="github",
            title=f"{owner}/{repo} release {tag}: {release.get('name') or ''}",
            content=f"# {release.get('name') or tag}\n{release.get('body') or ''}".strip(),
            acl=acl,
            external_id=f"{owner}/{repo}/releases/{release_id}",
            url=str(release.get("html_url") or ""),
            updated_at=str(release.get("published_at") or release.get("created_at") or ""),
        )

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, credentials: dict
    ) -> WebhookResult:
        self.verify_webhook(headers, body, credentials)
        h = self.lower_headers(headers)
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise ConnectorError("GitHub webhook body is not JSON") from exc
        delivery = str(h.get("x-github-delivery") or hashlib.sha256(body).hexdigest()[:24])
        event = str(h.get("x-github-event") or "")
        action = str(payload.get("action") or "")
        token = str(credentials.get("access_token") or "")
        result = WebhookResult(delivery_id=f"github:{delivery}")
        owner, repo = self._repo_from_payload(payload)
        if event in {"issues", "pull_request"}:
            issue = payload.get("issue") or payload.get("pull_request") or {}
            number = issue.get("number")
            if action in {"deleted", "transferred"} and number:
                result.deleted_ids.append(f"github:{owner}/{repo}:issue/{number}")
            elif number and action in {"opened", "edited", "reopened", "closed", "synchronize"}:
                result.documents.append(self._issue_doc(token, owner, repo, int(number)))
        elif event == "issue_comment":
            number = (payload.get("issue") or {}).get("number")
            if number:
                result.documents.append(self._issue_doc(token, owner, repo, int(number)))
        elif event == "release":
            release = payload.get("release") or {}
            tag = str(release.get("tag_name") or "")
            if action == "deleted" and tag:
                result.deleted_ids.append(f"github:{owner}/{repo}:release/{tag}")
            elif release.get("id") and action in {"published", "edited"}:
                result.documents.append(
                    self._release_doc(token, owner, repo, int(release["id"]))
                )
        elif event == "repository":
            if action == "deleted":
                result.acl_refresh_sources.append(f"repo:{owner}/{repo}")
            elif action in {"privacy_changed", "renamed", "transferred"}:
                result.acl_refresh_sources.append(f"repo:{owner}/{repo}")
                new_name = str((payload.get("repository") or {}).get("full_name") or "")
                if new_name and new_name != f"{owner}/{repo}":
                    result.acl_refresh_sources.append(f"repo:{new_name}")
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
        wanted_repo = source_id.removeprefix("repo:") if source_id else None
        page = 1
        while True:
            data = self.get_json(
                f"{API}/installation/repositories",
                token=token,
                params={"per_page": 100, "page": page},
            )
            repos = data.get("repositories", [])
            for repo in repos:
                full_name = str(repo.get("full_name") or "")
                if not full_name or (wanted_repo and full_name != wanted_repo):
                    continue
                owner, _, name = full_name.partition("/")
                acl = self._repo_acl(token, owner, name)
                issues = self.get_json(
                    f"{API}/repos/{owner}/{name}/issues",
                    token=token,
                    params={"state": "all", "per_page": 100},
                )
                for issue in issues if isinstance(issues, list) else []:
                    if issue.get("pull_request"):
                        continue
                    yield self._issue_doc(token, owner, name, int(issue["number"]), acl=acl)
                    if limit is not None:
                        return
                releases = self.get_json(
                    f"{API}/repos/{owner}/{name}/releases",
                    token=token,
                    params={"per_page": 100},
                )
                for release in releases if isinstance(releases, list) else []:
                    yield self._release_doc(token, owner, name, int(release["id"]), acl=acl)
                    if limit is not None:
                        return
            if not data.get("has_more") or limit is not None:
                break
            page += 1

    def refresh_acl(
        self, installation: Installation, credentials: dict, source_id: str
    ) -> Iterator[ConnectorDocument]:
        yield from self.backfill(installation, credentials, source_id=source_id)

"""OAuth 2.0 token refresh and GitHub App installation tokens."""

from __future__ import annotations

import time
from dataclasses import dataclass

import httpx
import jwt

from .base import ConnectorError

TOKEN_ENDPOINTS = {
    "slack": "https://slack.com/api/oauth.v2.access",
    "confluence": "https://auth.atlassian.com/oauth/token",
    "gdrive": "https://oauth2.googleapis.com/token",
}
GITHUB_API = "https://api.github.com"


@dataclass(slots=True)
class OAuthToken:
    access_token: str
    refresh_token: str = ""
    expires_at: float = 0.0
    scope: str = ""
    token_type: str = "Bearer"

    def expired(self, skew_s: int = 60) -> bool:
        return self.expires_at > 0 and time.time() + skew_s >= self.expires_at


def github_app_jwt(app_id: str | int, private_key_pem: str) -> str:
    """Short-lived RS256 JWT proving GitHub App identity (max 10 minutes)."""
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": str(app_id)},
        private_key_pem,
        algorithm="RS256",
    )


class OAuthClient:
    def __init__(self, transport: httpx.BaseTransport | None = None, timeout: float = 15.0) -> None:
        self._client = httpx.Client(transport=transport, timeout=timeout)

    @property
    def http_client(self) -> httpx.Client:
        return self._client

    def close(self) -> None:
        self._client.close()

    def _post_token(self, url: str, form: dict[str, str], provider: str) -> dict:
        try:
            response = self._client.post(url, data=form)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ConnectorError(f"{provider} OAuth token request failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise ConnectorError(f"{provider} OAuth token response is not an object")
        if provider == "slack" and payload.get("ok") is False:
            raise ConnectorError(f"Slack OAuth error: {payload.get('error', 'unknown')}")
        if provider != "slack" and payload.get("error"):
            raise ConnectorError(f"{provider} OAuth error: {payload['error']}")
        return payload

    def refresh(self, provider: str, credentials: dict) -> OAuthToken:
        endpoint = TOKEN_ENDPOINTS.get(provider)
        if not endpoint:
            raise ConnectorError(f"OAuth refresh is not supported for {provider!r}")
        refresh_token = credentials.get("refresh_token") or ""
        if not refresh_token:
            raise ConnectorError(f"{provider} credentials have no refresh_token")
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": credentials.get("client_id") or "",
            "client_secret": credentials.get("client_secret") or "",
        }
        payload = self._post_token(endpoint, form, provider)
        access = payload.get("access_token") or (payload.get("authed_user") or {}).get("access_token")
        if not access:
            raise ConnectorError(f"{provider} OAuth refresh returned no access_token")
        expires_in = float(payload.get("expires_in") or 3600)
        return OAuthToken(
            access_token=str(access),
            refresh_token=str(payload.get("refresh_token") or refresh_token),
            expires_at=time.time() + expires_in,
            scope=str(payload.get("scope") or ""),
        )

    def exchange_code(self, provider: str, code: str, credentials: dict) -> OAuthToken:
        """Complete the OAuth authorization-code flow during connector installation."""
        endpoint = TOKEN_ENDPOINTS.get(provider)
        if not endpoint:
            raise ConnectorError(f"OAuth code exchange is not supported for {provider!r}")
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": credentials.get("redirect_uri") or "",
            "client_id": credentials.get("client_id") or "",
            "client_secret": credentials.get("client_secret") or "",
        }
        payload = self._post_token(endpoint, form, provider)
        access = payload.get("access_token") or (payload.get("authed_user") or {}).get("access_token")
        if not access:
            raise ConnectorError(f"{provider} OAuth exchange returned no access_token")
        expires_in = float(payload.get("expires_in") or 3600)
        return OAuthToken(
            access_token=str(access),
            refresh_token=str(payload.get("refresh_token") or ""),
            expires_at=time.time() + expires_in,
            scope=str(payload.get("scope") or ""),
        )

    def github_installation_token(self, credentials: dict) -> OAuthToken:
        app_id = credentials.get("app_id")
        private_key = credentials.get("private_key")
        installation_id = credentials.get("installation_id") or credentials.get("app_installation_id")
        if not app_id or not private_key or not installation_id:
            raise ConnectorError("GitHub App requires app_id, private_key and installation_id")
        token = github_app_jwt(app_id, private_key)
        url = f"{GITHUB_API}/app/installations/{installation_id}/access_tokens"
        try:
            response = self._client.post(
                url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ConnectorError(f"GitHub installation token request failed: {exc}") from exc
        expires_at = time.time() + 3500
        if payload.get("expires_at"):
            from datetime import datetime

            try:
                expires_at = datetime.fromisoformat(payload["expires_at"]).timestamp()
            except ValueError:
                pass
        return OAuthToken(
            access_token=str(payload["token"]),
            expires_at=expires_at,
        )

    def valid_access_token(self, provider: str, credentials: dict) -> tuple[str, dict]:
        """Return (access_token, possibly_updated_credentials) for an installation."""
        if provider == "github":
            token = self.github_installation_token(credentials)
            return token.access_token, credentials
        expires_at = float(credentials.get("expires_at") or 0)
        access = str(credentials.get("access_token") or "")
        if access and not (expires_at > 0 and time.time() + 60 >= expires_at):
            return access, credentials
        token = self.refresh(provider, credentials)
        updated = dict(credentials)
        updated["access_token"] = token.access_token
        updated["refresh_token"] = token.refresh_token
        updated["expires_at"] = str(token.expires_at)
        if token.scope:
            updated["scope"] = token.scope
        return token.access_token, updated

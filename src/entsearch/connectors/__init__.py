"""Real-time data connectors for Slack, GitHub, Confluence and Google Drive."""

from __future__ import annotations

from .base import ConnectorBase, ConnectorDocument, ConnectorError, WebhookResult
from .confluence import ConfluenceConnector
from .crypto import CredentialCipher
from .gdrive import GoogleDriveConnector
from .github import GitHubConnector
from .oauth import OAuthClient, OAuthToken, github_app_jwt
from .slack import SlackConnector

CONNECTORS: dict[str, type[ConnectorBase]] = {
    "slack": SlackConnector,
    "github": GitHubConnector,
    "confluence": ConfluenceConnector,
    "gdrive": GoogleDriveConnector,
}


def get_connector(provider: str, **kwargs) -> ConnectorBase:
    cls = CONNECTORS.get(provider)
    if cls is None:
        raise ConnectorError(f"unknown connector provider: {provider!r}")
    return cls(**kwargs)


__all__ = [
    "CONNECTORS",
    "ConfluenceConnector",
    "ConnectorBase",
    "ConnectorDocument",
    "ConnectorError",
    "CredentialCipher",
    "GitHubConnector",
    "GoogleDriveConnector",
    "OAuthClient",
    "OAuthToken",
    "SlackConnector",
    "WebhookResult",
    "get_connector",
    "github_app_jwt",
]

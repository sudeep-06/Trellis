"""Envelope encryption for connector OAuth tokens and webhook secrets.

AES-256-GCM with random 96-bit nonce and AAD bound to `provider:installation_id`, so
an encrypted credential blob cannot be moved between installations or providers.
"""

from __future__ import annotations

import base64
import binascii
import secrets
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..config import Settings
from .base import ConnectorError

AAD_PREFIX = b"trellis:connector:v1"


def _decode_key(raw: str) -> bytes:
    value = raw.strip()
    try:
        key = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if len(key) != 32:
            key = bytes.fromhex(value)
    except (binascii.Error, ValueError) as exc:
        raise ConnectorError("CONNECTOR_ENCRYPTION_KEY must be 32 bytes in base64url or hex") from exc
    if len(key) != 32:
        raise ConnectorError("CONNECTOR_ENCRYPTION_KEY must be 32 bytes in base64url or hex")
    return key


class CredentialCipher:
    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ConnectorError("encryption key must be 32 bytes")
        self._aes = AESGCM(key)

    @classmethod
    def from_settings(cls, settings: Settings) -> CredentialCipher:
        raw = settings.connector_encryption_key.strip()
        if not raw and settings.connector_encryption_key_file.strip():
            path = Path(settings.connector_encryption_key_file)
            if not path.is_file():
                raise ConnectorError(f"connector encryption key file not found: {path}")
            raw = path.read_text(encoding="utf-8")
        if not raw:
            raise ConnectorError(
                "CONNECTOR_ENCRYPTION_KEY (or CONNECTOR_ENCRYPTION_KEY_FILE) is required"
            )
        return cls(_decode_key(raw))

    @staticmethod
    def _aad(provider: str, installation_id: str) -> bytes:
        return AAD_PREFIX + b":" + f"{provider}:{installation_id}".encode()

    def encrypt(self, plaintext: str, *, provider: str, installation_id: str) -> str:
        nonce = secrets.token_bytes(12)
        ciphertext = self._aes.encrypt(
            nonce, plaintext.encode("utf-8"), self._aad(provider, installation_id)
        )
        return base64.urlsafe_b64encode(nonce + ciphertext).rstrip(b"=").decode("ascii")

    def decrypt(self, blob: str, *, provider: str, installation_id: str) -> str:
        try:
            raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
            plaintext = self._aes.decrypt(
                raw[:12], raw[12:], self._aad(provider, installation_id)
            )
        except Exception as exc:
            raise ConnectorError("could not decrypt connector credentials") from exc
        return plaintext.decode("utf-8")

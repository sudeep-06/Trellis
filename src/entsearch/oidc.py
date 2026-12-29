"""OIDC authentication for the API and the Streamlit workspace.

Keycloak brokers SAML 2.0 / external OIDC identity providers and issues JWTs that
Trellis verifies directly. Groups and roles in the token become `Principal.groups`,
which feed the existing two-layer Qdrant ACL enforcement (`Principal.store_groups`
and `Principal.can_read`). The app therefore never has to parse SAML XML.

Two modes:
  - `AUTH_MODE=oidc`: verify RS256/ES256/PS256 JWTs against the issuer's JWKS, and
    sign users into the Streamlit UI with Authorization Code + PKCE. Fail closed.
  - `AUTH_MODE=tokens`: static `ACCESS_TOKENS` for local development, CLI and evals.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from .access import ALL_GROUPS, Principal
from .config import Settings


class AuthError(ValueError):
    """Raised for invalid OIDC configuration, tokens or authorization-code exchanges."""


@dataclass(slots=True)
class OidcConfig:
    issuer: str
    audience: str
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    scope: str = "openid profile email"
    jwks_url: str = ""
    authorization_endpoint: str = ""
    token_endpoint: str = ""
    groups_claim: str = "groups"
    admin_role: str = "trellis:admin"
    algorithms: tuple[str, ...] = ("RS256",)
    leeway_s: int = 30
    jwks_cache_ttl_s: int = 300
    state_ttl_s: int = 300

    @classmethod
    def from_settings(cls, settings: Settings) -> OidcConfig:
        if settings.active_auth_mode != "oidc":
            raise AuthError("OIDC is not enabled (set AUTH_MODE=oidc)")
        issuer = settings.oidc_issuer.strip().rstrip("/")
        audience = settings.oidc_audience.strip()
        local_dev = issuer.startswith(("http://localhost", "http://127.0.0.1"))
        if not issuer.startswith("https://") and not local_dev:
            raise AuthError("OIDC_ISSUER must be an https:// URL (or http://localhost for local dev)")
        if not audience:
            raise AuthError("OIDC_AUDIENCE is required in oidc mode")
        algorithms = tuple(a.strip() for a in settings.oidc_algorithms.split(",") if a.strip())
        if not algorithms or any(not (a.startswith(("RS", "ES", "PS"))) for a in algorithms):
            raise AuthError("OIDC_ALGORITHMS must contain only asymmetric algorithms (RS/ES/PS)")
        if settings.oidc_leeway_s < 0 or settings.oidc_state_ttl_s <= 0:
            raise AuthError("OIDC_LEEWAY_S and OIDC_STATE_TTL_S must be valid durations")
        return cls(
            issuer=issuer,
            audience=audience,
            client_id=settings.oidc_client_id.strip(),
            client_secret=settings.oidc_client_secret.strip(),
            redirect_uri=settings.oidc_redirect_uri.strip(),
            scope=settings.oidc_scope.strip() or "openid profile email",
            jwks_url=settings.oidc_jwks_url.strip(),
            authorization_endpoint=settings.oidc_authorization_endpoint.strip(),
            token_endpoint=settings.oidc_token_endpoint.strip(),
            groups_claim=settings.oidc_groups_claim.strip() or "groups",
            admin_role=settings.oidc_admin_role.strip(),
            algorithms=algorithms,
            leeway_s=settings.oidc_leeway_s,
            jwks_cache_ttl_s=max(1, settings.oidc_jwks_cache_ttl_s),
            state_ttl_s=settings.oidc_state_ttl_s,
        )


@dataclass(slots=True)
class AuthRequest:
    """State for one in-flight authorization-code + PKCE login."""

    state: str
    nonce: str
    code_verifier: str
    url: str
    issued_at: float


@dataclass(slots=True)
class LoginResult:
    principal: Principal
    id_token: str
    access_token: str
    expires_at: float


def extract_bearer(header: str) -> str:
    """Pull the token from `Authorization: Bearer <token>` without leaking it in errors."""
    value = (header or "").strip()
    if not value.lower().startswith("bearer "):
        return ""
    return value[7:].strip()


def _random_urlsafe(nbytes: int) -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(nbytes)).rstrip(b"=").decode("ascii")


def _pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _claim_path(claims: dict[str, Any], path: str) -> Any:
    node: Any = claims
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _public_key(jwk: dict[str, Any], algorithm: str) -> Any:
    if jwk.get("use") not in (None, "sig"):
        raise AuthError("signing key is not marked for signatures")
    if jwk.get("alg") not in (None, algorithm):
        raise AuthError("signing key algorithm does not match the token")
    if algorithm.startswith(("RS", "PS")):
        return jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
    if algorithm.startswith("ES"):
        return jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk))
    raise AuthError(f"unsupported token algorithm: {algorithm}")


class OidcVerifier:
    """Verify JWT signatures, standard claims and group mappings against an OIDC issuer."""

    def __init__(self, config: OidcConfig, transport: httpx.BaseTransport | None = None) -> None:
        self.config = config
        self._client = httpx.Client(transport=transport, timeout=10.0)
        self._metadata: dict[str, Any] | None = None
        self._jwks: dict[str, dict[str, Any]] = {}
        self._jwks_fetched_at: float = 0.0

    def close(self) -> None:
        self._client.close()

    def post_form(self, url: str, form: dict[str, str]) -> dict[str, Any]:
        try:
            response = self._client.post(url, data=form)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AuthError(f"OIDC token exchange failed: {exc}") from exc
        if not isinstance(data, dict):
            raise AuthError("OIDC token response is not a JSON object")
        return data

    def warmup(self) -> None:
        """Validate discovery and JWKS at startup so bad configuration fails closed."""
        self.discover()
        self._keys()

    def _get_json(self, url: str, label: str) -> dict[str, Any]:
        try:
            response = self._client.get(url)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AuthError(f"could not load {label} from {url}: {exc}") from exc
        if not isinstance(data, dict):
            raise AuthError(f"{label} response is not a JSON object")
        return data

    def discover(self) -> dict[str, Any]:
        """Fetch OIDC discovery metadata once; explicit settings take precedence."""
        if self._metadata is not None:
            return self._metadata
        data = self._get_json(f"{self.config.issuer}/.well-known/openid-configuration", "OIDC metadata")
        issuer = str(data.get("issuer", "")).rstrip("/")
        if issuer != self.config.issuer:
            raise AuthError(f"OIDC metadata issuer mismatch: {issuer!r} != {self.config.issuer!r}")
        self._metadata = {
            "jwks_uri": self.config.jwks_url or data.get("jwks_uri", ""),
            "authorization_endpoint": self.config.authorization_endpoint
            or data.get("authorization_endpoint", ""),
            "token_endpoint": self.config.token_endpoint or data.get("token_endpoint", ""),
        }
        if not self._metadata["jwks_uri"]:
            raise AuthError("OIDC metadata is missing jwks_uri")
        return self._metadata

    def _keys(self, *, refresh: bool = False) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        if (
            not refresh
            and self._jwks
            and now - self._jwks_fetched_at < self.config.jwks_cache_ttl_s
        ):
            return self._jwks
        metadata = self.discover()
        data = self._get_json(metadata["jwks_uri"], "JWKS")
        keys = data.get("keys")
        if not isinstance(keys, list):
            raise AuthError("JWKS response has no keys")
        by_kid = {
            str(key["kid"]): key
            for key in keys
            if isinstance(key, dict) and key.get("kid") and key.get("kty")
        }
        if not by_kid:
            raise AuthError("JWKS response has no usable signing keys")
        self._jwks = by_kid
        self._jwks_fetched_at = now
        return by_kid

    def _signing_key(self, kid: str) -> dict[str, Any]:
        key = self._keys().get(kid)
        if key is None:
            key = self._keys(refresh=True).get(kid)
        if key is None:
            raise AuthError("unknown JWT signing key (kid)")
        return key

    def _groups(self, claims: dict[str, Any]) -> frozenset[str]:
        raw = _claim_path(claims, self.config.groups_claim)
        values: Iterable[Any] = raw if isinstance(raw, list) else (raw,) if isinstance(raw, str) else ()
        groups = {g.strip() for g in values if isinstance(g, str) and g.strip()}
        # Keycloak emits realm roles under realm_access.roles via the default `roles` scope.
        roles = _claim_path(claims, "realm_access.roles")
        if isinstance(roles, list):
            groups.update(r.strip() for r in roles if isinstance(r, str) and r.strip())
        scope = str(claims.get("scope") or "")
        if self.config.admin_role and (
            self.config.admin_role in groups or self.config.admin_role in scope.split()
        ):
            groups.add(ALL_GROUPS)
        return frozenset(groups)

    def verify(
        self,
        token: str,
        *,
        audience: str | None = None,
        expected_nonce: str | None = None,
        require_nonce: bool = False,
    ) -> Principal:
        """Verify a JWT and map its subject and groups to a `Principal`."""
        if not token:
            raise AuthError("missing token")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("malformed JWT header") from exc
        algorithm = str(header.get("alg", ""))
        if algorithm not in self.config.algorithms:
            raise AuthError(f"unsupported JWT algorithm: {algorithm or 'none'}")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AuthError("JWT is missing a key id")
        key = _public_key(self._signing_key(kid), algorithm)
        expected_audience = audience or self.config.audience
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[algorithm],
                issuer=self.config.issuer,
                audience=expected_audience,
                leeway=self.config.leeway_s,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(f"invalid JWT: {exc}") from exc

        subject = str(claims.get("sub", "")).strip()
        if not subject:
            raise AuthError("JWT is missing a subject")
        if (
            self.config.client_id
            and claims.get("azp")
            and claims["azp"] != self.config.client_id
            and expected_audience != self.config.client_id
        ):
            raise AuthError("JWT authorized party does not match the client")
        nonce = claims.get("nonce")
        if require_nonce and not nonce:
            raise AuthError("ID token is missing a nonce")
        if expected_nonce is not None and nonce != expected_nonce:
            raise AuthError("ID token nonce mismatch")
        return Principal(subject=subject, groups=self._groups(claims))


class OidcLoginFlow:
    """Authorization Code + PKCE for the Streamlit UI (no implicit flow, no client secret needed)."""

    def __init__(self, verifier: OidcVerifier) -> None:
        self.verifier = verifier

    def authorization_request(
        self, *, scope: str | None = None, issued_at: float | None = None
    ) -> AuthRequest:
        config = self.verifier.config
        if not config.client_id:
            raise AuthError("OIDC_CLIENT_ID is required for UI sign-in")
        if not config.redirect_uri:
            raise AuthError("OIDC_REDIRECT_URI is required for UI sign-in")
        metadata = self.verifier.discover()
        if not metadata["authorization_endpoint"]:
            raise AuthError("OIDC metadata is missing authorization_endpoint")
        state = _random_urlsafe(24)
        nonce = _random_urlsafe(24)
        code_verifier = _random_urlsafe(32)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": config.client_id,
                "redirect_uri": config.redirect_uri,
                "scope": scope or config.scope,
                "state": state,
                "nonce": nonce,
                "code_challenge": _pkce_challenge(code_verifier),
                "code_challenge_method": "S256",
            }
        )
        return AuthRequest(
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            url=f"{metadata['authorization_endpoint']}?{query}",
            issued_at=time.time() if issued_at is None else issued_at,
        )

    def exchange(
        self,
        code: str,
        state: str,
        expected: AuthRequest,
        *,
        issued_at: float | None = None,
    ) -> LoginResult:
        config = self.verifier.config
        now = time.time() if issued_at is None else issued_at
        if now - expected.issued_at > config.state_ttl_s:
            raise AuthError("sign-in request expired; please try again")
        if not code or not secrets.compare_digest(expected.state, state or ""):
            raise AuthError("invalid sign-in state")
        metadata = self.verifier.discover()
        if not metadata["token_endpoint"]:
            raise AuthError("OIDC metadata is missing token_endpoint")
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.redirect_uri,
            "client_id": config.client_id,
            "code_verifier": expected.code_verifier,
        }
        if config.client_secret:
            form["client_secret"] = config.client_secret
        payload = self.verifier.post_form(metadata["token_endpoint"], form)
        id_token = str(payload.get("id_token") or "")
        if not id_token:
            raise AuthError("OIDC token endpoint did not return an ID token")
        principal = self.verifier.verify(
            id_token,
            audience=config.client_id or config.audience,
            expected_nonce=expected.nonce,
            require_nonce=True,
        )
        try:
            expires_at = float(
                jwt.decode(id_token, options={"verify_signature": False}).get("exp", 0)
            )
        except jwt.PyJWTError as exc:
            raise AuthError("invalid ID token claims") from exc
        return LoginResult(
            principal=principal,
            id_token=id_token,
            access_token=str(payload.get("access_token") or ""),
            expires_at=expires_at,
        )

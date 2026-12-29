"""Keycloak / OIDC authentication: JWT verification, PKCE login, and ACL integration."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from entsearch import api, oidc, ui
from entsearch.access import ALL_GROUPS, Principal
from entsearch.config import Settings
from entsearch.ingest import ingest
from entsearch.store import ChunkStore

ISSUER = "https://idp.example.com/realms/trellis"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"
AUTH_URL = f"{ISSUER}/protocol/openid-connect/auth"
TOKEN_URL = f"{ISSUER}/protocol/openid-connect/token"
REDIRECT_URI = "https://trellis.example.com/?view=workspace"


@pytest.fixture(scope="module")
def keys() -> tuple[rsa.RSAPrivateKey, dict, rsa.RSAPrivateKey, dict]:
    first = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    second = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk1 = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(first.public_key()))
    jwk1.update({"kid": "key-1", "use": "sig", "alg": "RS256"})
    jwk2 = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(second.public_key()))
    jwk2.update({"kid": "key-2", "use": "sig", "alg": "RS256"})
    return first, jwk1, second, jwk2


@pytest.fixture
def idp(monkeypatch, keys):
    private, jwk1, _, _ = keys
    state = {"jwks": [jwk1], "token_calls": [], "id_token": None, "nonce": None, "groups": None}
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "jwks_uri": JWKS_URL,
                    "authorization_endpoint": AUTH_URL,
                    "token_endpoint": TOKEN_URL,
                },
            )
        if request.url.path.endswith("/certs"):
            return httpx.Response(200, json={"keys": state["jwks"]})
        if request.url.path.endswith("/token"):
            form = parse_qs(request.content.decode())
            state["token_calls"].append(form)
            now = int(time.time())
            claims = {
                "iss": ISSUER,
                "aud": "trellis-ui",
                "sub": "user-42",
                "exp": now + 3600,
                "iat": now,
                "nonce": state["nonce"],
                "groups": state["groups"] or ["group:engineering"],
            }
            token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "key-1"})
            return httpx.Response(200, json={"id_token": token, "access_token": "opaque"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        oidc.httpx,
        "Client",
        lambda *args, **kwargs: real_client(transport=transport, timeout=10.0),
    )
    return state


def make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "openrouter_api_key": "",
        "embedding_provider": "hashing",
        "rerank_provider": "lexical",
        "generation_provider": "extractive",
        "qdrant_url": "",
        "qdrant_local_path": str(tmp_path / "qdrant"),
        "qdrant_collection": "oidc_test",
        "access_tokens": "",
        "allow_anonymous": False,
        "auth_mode": "oidc",
        "oidc_issuer": ISSUER,
        "oidc_audience": "trellis",
        "oidc_client_id": "trellis-ui",
        "oidc_redirect_uri": REDIRECT_URI,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def make_token(
    private: rsa.RSAPrivateKey,
    claims: dict | None = None,
    *,
    kid: str = "key-1",
    algorithm: str = "RS256",
) -> str:
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "aud": "trellis",
        "sub": "alice@corp.com",
        "exp": now + 600,
        "iat": now,
        "groups": ["group:engineering", "channel:C123"],
    }
    if claims:
        payload.update(claims)
    return jwt.encode(payload, private, algorithm=algorithm, headers={"kid": kid})


def test_oidc_config_validation_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(oidc.AuthError, match="https://"):
        oidc.OidcConfig.from_settings(make_settings(tmp_path, oidc_issuer="http://idp.local"))
    with pytest.raises(oidc.AuthError, match="OIDC_AUDIENCE"):
        oidc.OidcConfig.from_settings(make_settings(tmp_path, oidc_audience=""))
    with pytest.raises(oidc.AuthError, match="asymmetric"):
        oidc.OidcConfig.from_settings(make_settings(tmp_path, oidc_algorithms="HS256"))
    with pytest.raises(ValueError, match="auth_mode"):
        _ = make_settings(tmp_path, auth_mode="magic").active_auth_mode
    with pytest.raises(oidc.AuthError, match="not enabled"):
        oidc.OidcConfig.from_settings(make_settings(tmp_path, auth_mode="tokens"))


def test_discovery_and_warmup_cache(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": JWKS_URL})
        return httpx.Response(
            200, json={"keys": [{"kid": "key-1", "kty": "RSA", "n": "abc", "e": "AQAB"}]}
        )

    real_client = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        oidc.httpx, "Client", lambda *a, **kw: real_client(transport=transport)
    )
    verifier = oidc.OidcVerifier(oidc.OidcConfig.from_settings(make_settings(tmp_path)))
    verifier.warmup()
    verifier.warmup()
    assert calls == ["/realms/trellis/.well-known/openid-configuration", "/realms/trellis/protocol/openid-connect/certs"]
    verifier.close()


def test_verify_groups_and_admin_role(idp, keys, tmp_path: Path) -> None:
    private, *_ = keys
    verifier = oidc.OidcVerifier(oidc.OidcConfig.from_settings(make_settings(tmp_path)))
    principal = verifier.verify(make_token(private))
    assert principal.subject == "alice@corp.com"
    assert principal.groups == frozenset({"group:engineering", "channel:C123"})
    assert principal.sees_everything is False

    admin = verifier.verify(
        make_token(private, {"scope": "openid trellis:admin", "groups": []})
    )
    assert admin.sees_everything is True
    assert ALL_GROUPS in admin.groups
    verifier.close()


def test_verify_custom_groups_claim(idp, keys, tmp_path: Path) -> None:
    private, *_ = keys
    verifier = oidc.OidcVerifier(
        oidc.OidcConfig.from_settings(
            make_settings(tmp_path, oidc_groups_claim="realm_access.roles")
        )
    )
    principal = verifier.verify(
        make_token(private, {"realm_access": {"roles": ["group:sales"]}, "groups": ["group:all"]})
    )
    assert principal.groups == frozenset({"group:sales"})
    verifier.close()


@pytest.mark.parametrize(
    "claims,message",
    [
        ({"exp": int(time.time()) - 100}, "invalid JWT"),
        ({"iss": "https://other.example.com"}, "invalid JWT"),
        ({"aud": "other-service"}, "invalid JWT"),
        ({"sub": ""}, "missing a subject"),
        ({"azp": "other-client"}, "authorized party"),
    ],
)
def test_rejects_bad_claims(idp, keys, tmp_path: Path, claims, message) -> None:
    private, *_ = keys
    verifier = oidc.OidcVerifier(oidc.OidcConfig.from_settings(make_settings(tmp_path)))
    with pytest.raises(oidc.AuthError, match=message):
        verifier.verify(make_token(private, claims))
    verifier.close()


def test_rejects_tampered_and_malformed_tokens(idp, keys, tmp_path: Path) -> None:
    private, *_ = keys
    verifier = oidc.OidcVerifier(oidc.OidcConfig.from_settings(make_settings(tmp_path)))
    token = make_token(private)
    with pytest.raises(oidc.AuthError, match="invalid JWT"):
        verifier.verify(token[:-3] + "AAA")
    with pytest.raises(oidc.AuthError, match="unsupported JWT algorithm"):
        verifier.verify(
            jwt.encode({"sub": "x", "aud": "trellis", "iss": ISSUER, "exp": 9999999999},
                       "a" * 32, algorithm="HS256", headers={"kid": "key-1"})
        )
    with pytest.raises(oidc.AuthError, match="key id"):
        verifier.verify(jwt.encode({"sub": "x"}, private, algorithm="RS256"))
    with pytest.raises(oidc.AuthError, match="unknown JWT signing key"):
        verifier.verify(make_token(private, kid="key-unknown"))
    with pytest.raises(oidc.AuthError, match="missing token"):
        verifier.verify("")
    verifier.close()


def test_jwks_rotation(idp, keys, tmp_path: Path) -> None:
    _, jwk1, private2, jwk2 = keys
    verifier = oidc.OidcVerifier(oidc.OidcConfig.from_settings(make_settings(tmp_path)))
    verifier.warmup()
    idp["jwks"] = [jwk1, jwk2]
    token = make_token(private2, {"sub": "rotated-user"}, kid="key-2")
    assert verifier.verify(token).subject == "rotated-user"
    verifier.close()


def test_pkce_login_flow(idp, tmp_path: Path) -> None:
    verifier = oidc.OidcVerifier(oidc.OidcConfig.from_settings(make_settings(tmp_path)))
    flow = oidc.OidcLoginFlow(verifier)
    request = flow.authorization_request()
    query = parse_qs(urlparse(request.url).query)
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["trellis-ui"]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == [request.state]
    assert query["nonce"] == [request.nonce]
    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(request.code_verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert query["code_challenge"] == [expected_challenge]

    idp["nonce"] = request.nonce
    result = flow.exchange("auth-code", request.state, request)
    assert result.principal == Principal(
        subject="user-42", groups=frozenset({"group:engineering"})
    )
    assert result.expires_at > time.time()
    form = idp["token_calls"][-1]
    assert form["code_verifier"] == [request.code_verifier]
    assert form["grant_type"] == ["authorization_code"]

    with pytest.raises(oidc.AuthError, match="invalid sign-in state"):
        flow.exchange("auth-code", "wrong-state", request)
    with pytest.raises(oidc.AuthError, match="expired"):
        flow.exchange("auth-code", request.state, request, issued_at=request.issued_at + 9999)
    verifier.close()


def test_pkce_requires_configured_client_and_redirect(idp, tmp_path: Path) -> None:
    verifier = oidc.OidcVerifier(
        oidc.OidcConfig.from_settings(make_settings(tmp_path, oidc_client_id=""))
    )
    with pytest.raises(oidc.AuthError, match="OIDC_CLIENT_ID"):
        oidc.OidcLoginFlow(verifier).authorization_request()
    verifier.close()


def test_api_oidc_mode_enforces_acl(idp, keys, tmp_path: Path, monkeypatch) -> None:
    private = keys[0]
    settings = make_settings(tmp_path)
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps({"default_groups": ["group:all"], "source_type_groups": {"github": ["group:engineering"]}}),
        encoding="utf-8",
    )
    settings.access_policy_path = str(policy)
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "doc_id": "dsid_" + "e" * 32,
                        "source_type": "github",
                        "title": "Engineering runbook",
                        "content": "Canary rollback uses the deploy lock and pins shard routing.",
                    }
                ),
                json.dumps(
                    {
                        "doc_id": "dsid_" + "p" * 32,
                        "source_type": "confluence",
                        "title": "Holiday calendar",
                        "content": "Offices close on 25 December and 1 January.",
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )
    ingest([corpus], settings)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    with TestClient(api.create_app()) as client:
        assert client.get("/health").json()["access_control"]["auth_mode"] == "oidc"

        eng_token = make_token(private, {"groups": ["group:engineering"]})
        sales_token = make_token(private, {"groups": ["group:sales"]})
        res = client.post("/search", json={"query": "canary rollback"}, headers={"Authorization": f"Bearer {eng_token}"})
        assert res.status_code == 200
        assert {r["doc_id"] for r in res.json()["results"]} == {"dsid_" + "e" * 32}

        res = client.post("/search", json={"query": "canary rollback"}, headers={"Authorization": f"Bearer {sales_token}"})
        assert res.status_code == 200
        # Sales sees the public Confluence doc but never the engineering GitHub doc.
        assert {r["doc_id"] for r in res.json()["results"]} == {"dsid_" + "p" * 32}
        assert client.get("/documents/dsid_" + "e" * 32, headers={"Authorization": f"Bearer {sales_token}"}).status_code == 404

        assert client.post("/search", json={"query": "canary"}).status_code == 401
        assert client.post("/search", json={"query": "canary"}, headers={"Authorization": "Bearer garbage"}).status_code == 401
        expired = make_token(private, {"exp": int(time.time()) - 60})
        assert client.post("/search", json={"query": "canary"}, headers={"Authorization": f"Bearer {expired}"}).status_code == 401
        # Static access tokens never bypass OIDC mode.
        settings.access_tokens = "legacy=dev:group:all"
        assert client.post("/search", json={"query": "canary"}, headers={"X-API-Key": "legacy"}).status_code == 401
    ChunkStore(settings).client.delete_collection(settings.qdrant_collection)


def test_ui_resolve_principal_oidc_fail_closed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    assert ui.resolve_principal(settings, "legacy-token").principal is None
    assert ui.resolve_principal(settings, "").error == "Sign in with your company SSO to continue."
    principal = Principal(subject="u1", groups=frozenset({"group:engineering"}))
    assert ui.resolve_principal(settings, "", oidc_session=principal).principal == principal
    broken = make_settings(tmp_path, oidc_issuer="http://unsecure")
    assert "OIDC is misconfigured" in ui.resolve_principal(broken, "", oidc_session=principal).error
    bad_mode = make_settings(tmp_path, auth_mode="unknown")
    assert "Authentication is misconfigured" in ui.resolve_principal(bad_mode, "").error


def test_ui_oidc_auth_state_callback_and_expiry(idp, tmp_path: Path, monkeypatch) -> None:
    config = oidc.OidcConfig.from_settings(make_settings(tmp_path))
    verifier = oidc.OidcVerifier(config)
    flow = oidc.OidcLoginFlow(verifier)
    request = flow.authorization_request()
    idp["nonce"] = request.nonce

    script = """
import streamlit as st
from entsearch import ui
principal, error = ui._oidc_auth_state(st.session_state["verifier"])
st.session_state["out"] = (principal.subject if principal else None, error)
"""
    at = AppTest.from_string(script).run()
    at.session_state["verifier"] = verifier
    at.session_state[ui._OIDC_REQUEST_KEY] = request
    at.query_params["code"] = "auth-code"
    at.query_params["state"] = request.state
    at.run()
    assert at.session_state["out"] == ("user-42", "")
    assert "code" not in at.query_params
    assert at.session_state[ui._OIDC_SESSION_KEY].subject == "user-42"

    at.session_state[ui._OIDC_EXPIRY_KEY] = time.time() - 10
    at.run()
    assert at.session_state["out"][0] is None
    assert "expired" in at.session_state["out"][1]
    verifier.close()

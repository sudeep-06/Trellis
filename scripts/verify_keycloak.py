"""End-to-end OIDC verification against a running Keycloak realm (no offline mocks).

Prerequisites:
    cd infra/keycloak && docker compose up -d
    uv run python infra/keycloak/bootstrap.py --base-url http://localhost:8180

Usage:
    uv run python scripts/verify_keycloak.py --base-url http://localhost:8180
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from entsearch import api, ui
from entsearch.config import Settings
from entsearch.ingest import ingest
from entsearch.oidc import OidcConfig, OidcLoginFlow, OidcVerifier

ROOT = Path(__file__).resolve().parents[1]


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print("  ok:", message, flush=True)


def token_for(base: str, username: str) -> str:
    response = httpx.post(
        f"{base}/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": "trellis-ui",
            "username": username,
            "password": username,
            "scope": "openid",
        },
    )
    response.raise_for_status()
    return response.json()["access_token"]


def pkce_login(base: str, config: OidcConfig, username: str):
    """Drive the real Authorization Code + PKCE flow through Keycloak's login form."""
    verifier = OidcVerifier(config)
    flow = OidcLoginFlow(verifier)
    request = flow.authorization_request()
    with httpx.Client(follow_redirects=True, timeout=20.0) as browser:
        page = browser.get(request.url)
        page.raise_for_status()
        form = re.search(r'<form[^>]+action="([^"]+)"', page.text)
        check(form is not None, "Keycloak login form found")
        action = form.group(1).replace("&amp;", "&")
        inputs = dict(re.findall(r'<input[^>]+name="([^"]+)"[^>]+value="([^"]*)"', page.text))
        # Keycloak marks AUTH_SESSION_ID Secure even on http://localhost for dev.
        cookie_header = "; ".join(f"{c.name}={c.value}" for c in browser.cookies.jar)
        submit = browser.post(
            action,
            data={**inputs, "username": username, "password": username},
            headers={"Cookie": cookie_header},
            follow_redirects=False,
        )
        check(submit.status_code == 302, "Keycloak accepted credentials")
        query = parse_qs(urlparse(submit.headers["location"]).query)
        check("code" in query and "state" in query, "Keycloak returned code and state")
        result = flow.exchange(query["code"][0], query["state"][0], request)
    verifier.close()
    return result.principal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8180")
    args = parser.parse_args(argv)

    base = f"{args.base_url}/realms/trellis"
    settings = Settings(
        _env_file=None,
        openrouter_api_key="",
        embedding_provider="hashing",
        rerank_provider="lexical",
        generation_provider="extractive",
        qdrant_url="",
        qdrant_local_path=str(ROOT / "data" / "tmp" / "keycloak_qdrant"),
        qdrant_collection="keycloak_e2e",
        allow_anonymous=False,
        access_tokens="",
        auth_mode="oidc",
        oidc_issuer=base,
        oidc_audience="trellis",
        oidc_client_id="trellis-ui",
        oidc_redirect_uri="http://localhost:8501/?view=workspace",
        oidc_groups_claim="groups",
        oidc_admin_role="trellis:admin",
    )
    config = OidcConfig.from_settings(settings)
    verifier = OidcVerifier(config)
    print("1) discovery + JWKS")
    verifier.warmup()
    check(True, f"JWKS loaded from {base}")

    print("2) Authorization Code + PKCE login")
    pkce_principal = pkce_login(base, config, "alice")
    check(
        bool(pkce_principal.subject)
        and {"group:engineering", "channel:C1", "team:platform"} <= pkce_principal.groups,
        f"PKCE ID token verified with groups for subject {pkce_principal.subject[:8]}…",
    )

    print("3) claim -> Principal mapping")
    alice = verifier.verify(token_for(base, "alice"))
    bob = verifier.verify(token_for(base, "bob"))
    admin = verifier.verify(token_for(base, "admin"))
    check("group:engineering" in alice.groups and "channel:C1" in alice.groups, "alice groups mapped")
    check("group:sales" in bob.groups, "bob groups mapped")
    check(admin.sees_everything, "admin role grants group:all")
    verifier.close()

    print("4) API ACL enforcement with real Keycloak JWTs")
    ingest([ROOT / "data" / "sample_docs.jsonl"], settings, recreate=True)
    api.get_settings = lambda: settings  # type: ignore[method-assign]
    with TestClient(api.create_app()) as client:
        check(client.get("/health").json()["access_control"]["auth_mode"] == "oidc", "API is in oidc mode")

        def docs(bearer: str) -> set[str]:
            res = client.post(
                "/search",
                json={"query": "the", "top_k": 20, "rerank": False},
                headers={"Authorization": f"Bearer {bearer}"},
            )
            assert res.status_code == 200, res.text
            return {r["source_type"] for r in res.json()["results"]}

        alice_sources = docs(token_for(base, "alice"))
        bob_sources = docs(token_for(base, "bob"))
        admin_sources = docs(token_for(base, "admin"))
        check(not (alice_sources & {"hubspot"}), f"alice cannot see sales docs: {sorted(alice_sources)}")
        check(not (bob_sources & {"github"}), f"bob cannot see engineering docs: {sorted(bob_sources)}")
        check(
            "github" in admin_sources and len(admin_sources) >= len(alice_sources | bob_sources),
            f"admin sees union of permitted sources: {sorted(admin_sources)}",
        )
        check(client.post("/search", json={"query": "rollback"}).status_code == 401, "missing token rejected")
        check(
            client.post("/search", json={"query": "rollback"}, headers={"X-API-Key": "legacy"}).status_code == 401,
            "static token ignored in oidc mode",
        )

    print("5) UI principal resolution")
    check(ui.resolve_principal(settings, "legacy").principal is None, "UI rejects static tokens")
    check(
        ui.resolve_principal(settings, "", oidc_session=alice).principal == alice,
        "UI accepts verified OIDC session",
    )
    print("\nLive Keycloak OIDC E2E passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

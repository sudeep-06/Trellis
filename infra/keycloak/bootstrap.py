"""Idempotently configure a Keycloak realm for Trellis via the Admin REST API.

Works against local `docker compose up` Keycloak or a hosted Keycloak instance.

Usage:
    uv run python infra/keycloak/bootstrap.py \
        --base-url http://localhost:8080 \
        --redirect-uri "http://localhost:8501/?view=workspace"
"""

from __future__ import annotations

import argparse

import httpx

GROUPS = ["group:engineering", "group:sales", "channel:C1", "team:platform"]
USERS = {
    "alice": {"password": "alice", "groups": ["group:engineering", "channel:C1", "team:platform"], "roles": []},
    "bob": {"password": "bob", "groups": ["group:sales"], "roles": []},
    "admin": {"password": "admin", "groups": [], "roles": ["trellis:admin"]},
}


class KeycloakAdmin:
    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.base = base_url.rstrip("/")
        self.client = httpx.Client(timeout=20.0)
        response = self.client.post(
            f"{self.base}/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": username,
                "password": password,
            },
        )
        response.raise_for_status()
        self.token = response.json()["access_token"]

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    def get(self, path: str, **params):
        response = self.client.get(f"{self.base}{path}", headers=self.headers, params=params)
        response.raise_for_status()
        return response.json()

    def post(self, path: str, payload: dict):
        response = self.client.post(f"{self.base}{path}", headers=self.headers, json=payload)
        response.raise_for_status()
        return response

    def put(self, path: str, payload=None):
        response = self.client.put(f"{self.base}{path}", headers=self.headers, json=payload)
        response.raise_for_status()
        return response

    def ensure_realm(self, realm: str) -> None:
        try:
            self.get(f"/admin/realms/{realm}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            self.post("/admin/realms", {"realm": realm, "enabled": True})
            print(f"created realm {realm}")

    def ensure_client(self, realm: str, payload: dict) -> dict:
        existing = self.get(f"/admin/realms/{realm}/clients", clientId=payload["clientId"])
        if existing:
            return existing[0]
        self.post(f"/admin/realms/{realm}/clients", payload)
        return self.get(f"/admin/realms/{realm}/clients", clientId=payload["clientId"])[0]

    def ensure_mapper(self, realm: str, client_id: str, mapper: dict) -> None:
        existing = self.get(f"/admin/realms/{realm}/clients/{client_id}/protocol-mappers/models")
        if any(m["name"] == mapper["name"] for m in existing):
            return
        self.post(f"/admin/realms/{realm}/clients/{client_id}/protocol-mappers/models", mapper)

    def ensure_role(self, realm: str, name: str) -> dict:
        try:
            return self.get(f"/admin/realms/{realm}/roles/{name}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            self.post(f"/admin/realms/{realm}/roles", {"name": name})
            return self.get(f"/admin/realms/{realm}/roles/{name}")

    def ensure_group(self, realm: str, name: str) -> dict:
        existing = self.get(f"/admin/realms/{realm}/groups", search=name, exact="true")
        for group in existing:
            if group["name"] == name:
                return group
        self.post(f"/admin/realms/{realm}/groups", {"name": name})
        return next(
            g for g in self.get(f"/admin/realms/{realm}/groups", search=name, exact="true")
            if g["name"] == name
        )

    def ensure_user(self, realm: str, username: str, password: str) -> dict:
        existing = self.get(f"/admin/realms/{realm}/users", username=username, exact="true")
        if existing:
            user = existing[0]
            if not user.get("firstName") or not user.get("lastName") or not user.get("email"):
                self.put(
                    f"/admin/realms/{realm}/users/{user['id']}",
                    {
                        "firstName": user.get("firstName") or username.capitalize(),
                        "lastName": user.get("lastName") or "Trellis",
                        "email": user.get("email") or f"{username}@example.com",
                        "emailVerified": True,
                        "enabled": True,
                    },
                )
            return user
        self.post(
            f"/admin/realms/{realm}/users",
            {
                "username": username,
                "enabled": True,
                "emailVerified": True,
                "email": f"{username}@example.com",
                "firstName": username.capitalize(),
                "lastName": "Trellis",
            },
        )
        user = self.get(f"/admin/realms/{realm}/users", username=username, exact="true")[0]
        self.put(
            f"/admin/realms/{realm}/users/{user['id']}/reset-password",
            {"type": "password", "value": password, "temporary": False},
        )
        return user

    def join_group(self, realm: str, user_id: str, group_id: str) -> None:
        self.put(f"/admin/realms/{realm}/users/{user_id}/groups/{group_id}")

    def grant_role(self, realm: str, user_id: str, role: dict) -> None:
        self.post(f"/admin/realms/{realm}/users/{user_id}/role-mappings/realm", [role])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap Trellis Keycloak realm")
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--admin-user", default="admin")
    parser.add_argument("--admin-password", default="admin")
    parser.add_argument("--realm", default="trellis")
    parser.add_argument("--audience", default="trellis")
    parser.add_argument("--redirect-uri", default="http://localhost:8501/?view=workspace")
    args = parser.parse_args(argv)

    admin = KeycloakAdmin(args.base_url, args.admin_user, args.admin_password)
    admin.ensure_realm(args.realm)

    ui = admin.ensure_client(
        args.realm,
        {
            "clientId": "trellis-ui",
            "enabled": True,
            "publicClient": True,
            "standardFlowEnabled": True,
            "directAccessGrantsEnabled": True,
            "redirectUris": [args.redirect_uri],
            "webOrigins": ["+"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        },
    )
    api = admin.ensure_client(
        args.realm,
        {
            "clientId": "trellis-api",
            "enabled": True,
            "publicClient": False,
            "standardFlowEnabled": True,
            "serviceAccountsEnabled": True,
        },
    )

    groups_mapper = {
        "name": "trellis-groups",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "consentRequired": False,
        "config": {
            "claim.name": "groups",
            "jsonType.label": "String",
            "full.path": "false",
            "multivalued": "true",
            "id.token.claim": "true",
            "access.token.claim": "true",
            "userinfo.token.claim": "true",
        },
    }
    audience_mapper = {
        "name": "trellis-audience",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "consentRequired": False,
        "config": {
            "included.client.audience": args.audience,
            "id.token.claim": "false",
            "access.token.claim": "true",
        },
    }
    for client in (ui, api):
        admin.ensure_mapper(args.realm, client["id"], groups_mapper)
        admin.ensure_mapper(args.realm, client["id"], audience_mapper)

    for name in ("trellis:admin", "trellis:ingest"):
        admin.ensure_role(args.realm, name)
    group_ids = {name: admin.ensure_group(args.realm, name)["id"] for name in GROUPS}

    for username, spec in USERS.items():
        user = admin.ensure_user(args.realm, username, spec["password"])
        for group_name in spec["groups"]:
            admin.join_group(args.realm, user["id"], group_ids[group_name])
        for role_name in spec["roles"]:
            admin.grant_role(args.realm, user["id"], admin.ensure_role(args.realm, role_name))

    print(f"Realm ready: {args.base_url}/realms/{args.realm}")
    print("Clients: trellis-ui (public, PKCE S256), trellis-api (confidential, service account)")
    print("Users: alice (engineering), bob (sales), admin (trellis:admin)")
    print("\nTrellis .env settings:")
    print("AUTH_MODE=oidc")
    print("ALLOW_ANONYMOUS=false")
    print(f"OIDC_ISSUER={args.base_url}/realms/{args.realm}")
    print(f"OIDC_AUDIENCE={args.audience}")
    print("OIDC_CLIENT_ID=trellis-ui")
    print(f"OIDC_REDIRECT_URI={args.redirect_uri}")
    print("OIDC_GROUPS_CLAIM=groups")
    print("OIDC_ADMIN_ROLE=trellis:admin")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

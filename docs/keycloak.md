# Keycloak OIDC / SAML setup for Trellis

Trellis verifies **OIDC JWTs** issued by Keycloak. Keycloak brokers your SAML 2.0 or
external OIDC identity provider (Okta, Entra ID, ADFS, Google Workspace, …), so Trellis
never has to parse SAML XML or store user passwords.

`AUTH_MODE=oidc` is **fail-closed**: startup aborts if the issuer, audience, JWKS or
discovery metadata is missing or invalid, and no static `ACCESS_TOKENS` or
`ALLOW_ANONYMOUS` value can bypass it.

## 1. Create the Keycloak realm and clients

1. Create a realm, e.g. `trellis`. Its issuer URL is
   `https://idp.example.com/realms/trellis` (`OIDC_ISSUER`).
2. Create a **public** OIDC client `trellis-ui` for the Streamlit workspace:
   - Standard flow enabled, Direct access grants **off**, PKCE **S256** required.
   - Valid redirect URI: `https://trellis.example.com/?view=workspace` (must match
     `OIDC_REDIRECT_URI` exactly). Set the post-logout redirect URI if desired.
   - Web origins: `https://trellis.example.com`.
3. Create a **confidential** OIDC client `trellis-api` (audience `trellis`) for
   programmatic API callers and service accounts:
   - Client credentials grant for machine-to-machine ingestion/connector workers.
   - Assign dedicated service-account roles such as `trellis:ingest` and `trellis:read`.

## 2. Emit the right claims

Trellis maps JWT claims directly to `Principal.groups`, which drive the Qdrant `acl`
payload filter and the post-retrieval `can_read()` check. The names must match the
groups produced by your connectors, for example:

| ACL group | Source |
| --- | --- |
| `group:all` | Public document (also the admin marker when in a user's groups) |
| `group:engineering`, `group:sales`, `group:support` | Directory / Keycloak groups |
| `channel:C0123456` | Slack private channel |
| `team:platform` | GitHub team |
| `space:ENG` | Confluence space |
| `user:alice@corp.com` | Google Drive user grant |

In the realm (or client scope) create protocol mappers:

- **Audience** mapper adding `trellis` to the `aud` claim of access tokens
  (`OIDC_AUDIENCE=trellis`).
- **Group membership** mapper emitting `groups` (or point `OIDC_GROUPS_CLAIM` at
  `realm_access.roles` if you use realm roles instead). Use group **names** or a
  stable normalized naming convention; keep the claim compact — for users in many
  groups prefer IDs plus a directory lookup over a multi-kilobyte `groups` claim,
  since ALB/Ingress have header size limits.
- **Admin** mapper: assign the role/scope `trellis:admin` (`OIDC_ADMIN_ROLE`) to
  administrators. Its presence adds `group:all` to the caller's groups.
- Add the `groups` mapper to **both the ID token and access token** so the UI and API
  resolve identical permissions.

To broker SAML 2.0, add an **Identity Provider** of type SAML in the `trellis` realm,
upload your IdP metadata, set the first-broker login flow, and map SAML attributes
(`groups`, `email`, `NameID`) to the same `groups` claim via an attribute-to-role /
protocol mapper. Users then sign in once at Keycloak and receive Trellis OIDC tokens.

## 3. Configure Trellis

```dotenv
AUTH_MODE=oidc
ALLOW_ANONYMOUS=false
ACCESS_TOKENS=
OIDC_ISSUER=https://idp.example.com/realms/trellis
OIDC_AUDIENCE=trellis
OIDC_CLIENT_ID=trellis-ui
OIDC_REDIRECT_URI=https://trellis.example.com/?view=workspace
OIDC_GROUPS_CLAIM=groups
OIDC_ADMIN_ROLE=trellis:admin
OIDC_ALGORITHMS=RS256
```

In the Streamlit workspace, users see **Sign in with SSO**: authorization code +
PKCE (S256), random `state` and `nonce`, single-use state checked on callback,
session expiry enforced against the ID token `exp`, and **Sign out**. The static
access-token box is hidden in OIDC mode.

API clients call with a Keycloak access token:

```bash
curl -H "Authorization: Bearer $KEYCLOAK_ACCESS_TOKEN" \
     -X POST https://trellis.example.com/search \
     -H 'Content-Type: application/json' \
     -d '{"query": "canary rollback"}'
```

Invalid, expired, wrong-audience or wrong-algorithm tokens return `401` with
`WWW-Authenticate: Bearer error="invalid_token"`. JWKS keys are cached for
`OIDC_JWKS_CACHE_TTL_S` and refreshed automatically on an unknown `kid` (key rotation).

## 4. Verify

```bash
uv run ruff check src tests scripts streamlit_app.py
uv run pytest -q                      # includes tests/test_oidc.py (offline, mocked JWKS)
```

Or run a real local Keycloak end-to-end (real JWKS, PKCE login, JWT ACL):

```bash
cd infra/keycloak && docker compose up -d
cd ../.. && uv run python infra/keycloak/bootstrap.py --base-url http://localhost:8180
uv run python scripts/verify_keycloak.py --base-url http://localhost:8180
```

`bootstrap.py` is idempotent: it creates the `trellis` realm, the public PKCE
`trellis-ui` and confidential `trellis-api` clients, group/audience mappers, the
`trellis:admin` role, groups (`group:engineering`, `group:sales`, `channel:C1`,
`team:platform`) and demo users `alice` (engineering), `bob` (sales) and `admin`
(`trellis:admin`). Run it against a hosted Keycloak with `--base-url https://...` to
reuse the same realm layout.

With a live Keycloak realm:

1. Open `https://trellis.example.com/?view=workspace` and sign in with SSO.
2. Check `GET /health` → `access_control.auth_mode == "oidc"`.
3. Call `/search` with a token carrying `group:engineering` and with one carrying
   `group:sales`; confirm each sees only its permitted documents plus `group:all` docs.
4. Remove `trellis:admin` from a user and confirm they lose admin visibility immediately
   on their next token.

## Security notes

- Always use `https://` for `OIDC_ISSUER` and `OIDC_REDIRECT_URI` outside localhost
  (`http://localhost` and `http://127.0.0.1` are permitted for local Keycloak development).
- Only asymmetric algorithms (`RS*`, `ES*`, `PS*`) are accepted; `none` and `HS*` are
  rejected at startup.
- `sub`, `iss`, `aud` and `exp` are required claims; `exp` is checked with
  `OIDC_LEEWAY_S` (default 30s).
- The Streamlit session is held in server-side Streamlit session state; deploy behind
  TLS and configure a short server session lifetime in `.streamlit/config.toml` if you
  need tighter revocation than the token `exp`.

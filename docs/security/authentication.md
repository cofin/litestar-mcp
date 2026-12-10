---
title: Authentication Middleware, JWT & Google IAP
---

# Authentication Middleware, JWT & Google IAP

Authentication for the `/mcp` endpoint supports both **built-in OAuth 2.1 resource server protection (`MCPConfig.oauth`)** and **application-level Litestar middleware** (a custom `ASGIMiddleware`, Litestar's `OAuth2PasswordBearerAuth`, `litestar-security`, or an identity-proxy JWT assertion validator). When `MCPHandlerService` dispatches a tool, resource, or route-bound prompt through the internal ASGI pipeline, the target handler inherits `request.user`, `request.auth`, and `scope["litestar_mcp.owner_id"]` identically to a direct HTTP request.

Choose `MCPConfig.oauth` when your deployment needs RFC 9728 `/.well-known/oauth-protected-resource` discovery, built-in bearer verification (`StaticTokenVerifier`, `IntrospectionTokenVerifier`, or lazy `JWTVerifier`), or an RFC 8414/DCR/CIMD OAuth 2.1 proxy. Choose app-wide Litestar middleware when your HTTP API and MCP surface share a single existing session, JWT, or identity-proxy pipeline.

---

## OAuth 2.1 Resource Server and Proxy

`litestar-mcp` includes a built-in OAuth 2.1 resource server (`OAuthAuthConfig`), token verifiers, RFC 9728 metadata discovery, and an optional two-stage PKCE proxy (`OAuthProxyConfig`) for upstream providers.

### Installing the OAuth Extra

`StaticTokenVerifier` and `IntrospectionTokenVerifier` require only core dependencies. Install the optional `oauth` extra (`pyjwt[crypto]>=2.10.1`) when using `JWTVerifier`:

=== "uv"

    ```bash
    uv add "litestar-mcp[oauth]"
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[oauth]"
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[oauth]"
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[oauth]"
    ```

`JWTVerifier` imports `pyjwt` lazily on instantiation and raises `MissingDependencyError` when the `oauth` extra is not installed, so core `litestar_mcp` imports remain free of JWT dependencies.

### Protected Resource Metadata and MCPOAuthMiddleware

Configure `OAuthAuthConfig` on `MCPConfig(oauth=...)` together with `OAuthMetadataConfig` and `MCPConfig.allowed_hosts`:

```python
from litestar import Litestar, Request, get

from litestar_mcp import (
    JWTVerifier,
    LitestarMCP,
    MCPConfig,
    OAuthAuthConfig,
    OAuthMetadataConfig,
    VerifiedToken,
)


@get("/notes", mcp_tool="list_notes")
async def list_notes(request: Request[dict[str, object], VerifiedToken, object]) -> dict[str, object]:
    return {
        "subject": request.auth.subject,
        "scopes": list(request.auth.scopes),
    }


oauth_config = OAuthAuthConfig(
    verifier=JWTVerifier(
        issuer="https://auth.example.com",
        audience="https://api.example.com/mcp",
        jwks_uri="https://auth.example.com/.well-known/jwks.json",
    ),
    metadata=OAuthMetadataConfig(
        resource="https://api.example.com/mcp",
        authorization_servers=("https://auth.example.com",),
        scopes_supported=("notes:read", "notes:write"),
        required_scopes=("notes:read",),
    ),
)

app = Litestar(
    route_handlers=[list_notes],
    plugins=[
        LitestarMCP(
            MCPConfig(
                oauth=oauth_config,
                allowed_hosts=["api.example.com"],
            )
        )
    ],
)
```

When `MCPConfig.oauth` is set, `LitestarMCP.on_app_init` wires the resource server as follows:

1. **Router-Scoped `MCPOAuthMiddleware` on `mcp_router`**: `LitestarMCP` attaches `MCPOAuthMiddleware` solely to `mcp_router` before `MCPConfig.guards` run. `OPTIONS` preflight requests pass through, non-MCP routes and `/.well-known/*` discovery routes remain isolated, and `Host`/`Origin` DNS-rebinding checks run before token verification.
2. **RFC 9728 Discovery Endpoints**: `build_protected_resource_metadata_router` mounts `GET /.well-known/oauth-protected-resource` (when `advertise_root_metadata=True`, default) and `GET /.well-known/oauth-protected-resource/{base_path}` (when `advertise_scoped_metadata=True`, default, and `base_path` is non-root) with `opt={"exclude_from_auth": True}`.
3. **RFC 6750/9728 Bearer Challenges**: Missing or invalid bearer tokens return HTTP `401` with `WWW-Authenticate: Bearer ..., resource_metadata="..."` and `Cache-Control: no-store`. Valid tokens missing `OAuthMetadataConfig.required_scopes` return HTTP `403` with `error="insufficient_scope"` and the required `scope="..."` challenge parameter.
4. **Scope Identity Propagation**: On success, `MCPOAuthMiddleware` sets `request.scope["auth"]` to the `VerifiedToken`, sets `request.scope["user"]` (when unset) to `{**verified.claims, "sub": verified.subject}`, and sets `request.scope["litestar_mcp.owner_id"] = f"user:{verified.subject}"`.

### Token Verifiers

Three built-in verifiers implement the `TokenVerifier` protocol (`async def verify_token(self, token: str) -> VerifiedToken | None`):

| Verifier | Verification Mechanism | Optional Extra | Primary Use Case |
| :--- | :--- | :--- | :--- |
| `StaticTokenVerifier` | Constant-time SHA-256 digest lookup with optional `expires_at` checks | None | Local development, CI tests, and static service tokens |
| `IntrospectionTokenVerifier` | RFC 7662 HTTP POST introspection over `httpx2` with `active`, `exp`, `iss`, `aud`, and `sub` validation | None | Opaque access tokens issued by an external authorization server |
| `JWTVerifier` | Signature and claim (`exp`, `iss`, `aud`, `sub`) verification via `pyjwt` with TTL-cached JWKS or static PEM/JWK key | `litestar-mcp[oauth]` | Stateless asymmetric JWT access tokens (`RS256`, `ES256`, `PS256`, `EdDSA`) |

Both `IntrospectionTokenVerifier` and `JWTVerifier` reject private, loopback, and link-local outbound URLs by default unless `allow_private_networks=True` is explicitly set for local testing.

### OAuth Proxy and Upstream Providers

When your upstream identity provider does not support RFC 7591 Dynamic Client Registration (DCR) or HTTPS Client ID Metadata Documents (CIMD) for dynamic MCP clients, set `OAuthAuthConfig(proxy=OAuthProxyConfig(...))`:

```python
import os

from litestar_mcp import (
    JWTVerifier,
    LitestarMCP,
    MCPConfig,
    OAuthAuthConfig,
    OAuthMetadataConfig,
    OAuthProxyConfig,
)
from litestar_mcp.mcp.auth import google_oauth_provider

upstream = google_oauth_provider(scopes=("openid", "email", "profile"))

oauth_config = OAuthAuthConfig(
    verifier=JWTVerifier(
        issuer=upstream.issuer,
        audience="https://api.example.com/mcp",
        jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
    ),
    metadata=OAuthMetadataConfig(
        resource="https://api.example.com/mcp",
        authorization_servers=("https://api.example.com",),
        scopes_supported=("openid", "email", "profile"),
    ),
    proxy=OAuthProxyConfig(
        upstream=upstream,
        upstream_client_id=os.environ["GOOGLE_CLIENT_ID"],
        upstream_client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        base_url="https://api.example.com",
        allowed_redirect_hosts=("claude.ai",),
    ),
)

plugin = LitestarMCP(
    MCPConfig(
        oauth=oauth_config,
        allowed_hosts=["api.example.com"],
    )
)
```

`LitestarMCP` mounts `GET /.well-known/oauth-authorization-server` (RFC 8414), `GET {path_prefix}/authorize`, `GET {path_prefix}/callback`, `POST {path_prefix}/token`, and optional RFC 7591 `POST {path_prefix}/register` (`enable_dcr=True`). Prebuilt upstream helpers include `google_oauth_provider`, `github_oauth_provider`, `oidc_provider`, and `discover_oidc_provider`, backed by Litestar `Store` persistence (`"litestar_mcp_oauth"` / `OAUTH_PROXY_STORE_NAME`) with TTL-bounded two-stage PKCE `S256` state, CIMD document fetching (`enable_cimd=True`, `max_cimd_bytes=65_536`), SSRF outbound URL validation, and redirect URI allowlisting (`allowed_redirect_uris`, `allowed_redirect_hosts`, `allow_loopback_redirects=True`).

### Validating OAuth Readiness

Run `litestar mcp validate --require-oauth` before deployment to verify that `MCPConfig.oauth`, HTTPS `resource` and `authorization_servers` URLs, `bearer_methods_supported`, proxy development flags, and `MCPConfig.allowed_hosts` meet production readiness requirements:

```bash
litestar --app my_app:app mcp validate --require-oauth --strict
```

---

## Bring Your Own Litestar Middleware

Subclass `litestar.middleware.ASGIMiddleware` and register an instance directly in `middleware=[...]` on your `Litestar` application. The middleware inspects the inbound ASGI `scope` (headers via `Headers.from_scope(scope)`, cookies, or client certificates) and populates `scope["user"]` and `scope["auth"]`:

```python title="docs/examples/snippets/auth_middleware.py"
--8<-- "docs/examples/snippets/auth_middleware.py:example"
```

When a client sends `POST /mcp` with `X-API-Key: let-me-in`:

1. `ApiKeyAuthenticationMiddleware.handle` validates the header on the `/mcp` request and populates `scope["user"]` and `scope["auth"]`.
2. During `tools/call` for `whoami`, `execute_tool` synthesizes an internal ASGI scope that copies `request.user`, `request.auth`, and request headers from the parent `/mcp` request.
3. The `whoami` handler reads `request.user` (`"demo-user"`) and `request.auth["roles"]` (`["reader"]`) without any MCP-specific branching.

---

## JWT and OAuth2PasswordBearerAuth

Litestar's built-in JWT backends (`litestar[jwt]`) work unchanged with `LitestarMCP`. Install `litestar[jwt]` alongside `litestar-mcp`:

=== "uv"

    ```bash
    uv add "litestar[jwt]" litestar-mcp
    ```

=== "pip"

    ```bash
    pip install "litestar[jwt]" litestar-mcp
    ```

=== "pdm"

    ```bash
    pdm add "litestar[jwt]" litestar-mcp
    ```

=== "poetry"

    ```bash
    poetry add "litestar[jwt]" litestar-mcp
    ```

Configure `OAuth2PasswordBearerAuth` with your `retrieve_user_handler`, `token_secret`, `accepted_issuers`, and `accepted_audiences`, then attach `oauth_backend.on_app_init` to `Litestar(on_app_init=[...])`:

=== "OAuth2 Backend Setup (docs/examples/notes/shared/auth.py)"

    ```python title="docs/examples/notes/shared/auth.py"
    --8<-- "docs/examples/notes/shared/auth.py:119:137"
    ```

=== "Litestar App Wiring (docs/examples/notes/sqlspec/jwt_auth.py)"

    ```python title="docs/examples/notes/sqlspec/jwt_auth.py"
    --8<-- "docs/examples/notes/sqlspec/jwt_auth.py:65:130"
    ```

!!! tip "Excluding Public Discovery Paths"
    Pass `exclude=["^/.well-known/", "^/healthz"]` to `OAuth2PasswordBearerAuth` (or set `exclude_path_pattern=("^/\\.well-known/", "^/healthz")` and `exclude_opt_key="exclude_from_auth"` on your custom `ASGIMiddleware`) when your application serves unauthenticated health checks, RFC 9728 `/.well-known/oauth-protected-resource` documents, or public A2A `/.well-known/agent-card.json` metadata alongside protected `/mcp` endpoints.

---

## Identity Proxies and Google Cloud IAP

Zero-trust identity proxies such as Google Cloud Identity-Aware Proxy (IAP) authenticate the user upstream at the load balancer and forward a signed ES256 JWT assertion in the `x-goog-iap-jwt-assertion` HTTP header.

To authenticate MCP and REST calls behind Google IAP, verify the `x-goog-iap-jwt-assertion` header against Google's public JWKS (`https://www.gstatic.com/iap/verify/public_key-jwk`), enforcing both `issuer="https://cloud.google.com/iap"` and your Cloud Run / Backend Service `audience`:

=== "IAP Middleware Implementation (docs/examples/notes/shared/auth.py)"

    ```python title="docs/examples/notes/shared/auth.py"
    --8<-- "docs/examples/notes/shared/auth.py:233:271"
    ```

=== "Google IAP Application Wiring (docs/examples/notes/sqlspec/google_iap.py)"

    ```python title="docs/examples/notes/sqlspec/google_iap.py"
    --8<-- "docs/examples/notes/sqlspec/google_iap.py:68:126"
    ```

!!! tip "Built-in GoogleIAPConfig in litestar-security"
    If your application uses `litestar-security`, you can configure `GoogleIAPConfig` and inspect typed `GoogleIAPClaims` directly on `SecurityConfig` instead of writing a custom IAP middleware class. See [First-Party litestar-security Integration](litestar-security.md) for details.

See [Notes Reference Examples Matrix](../architecture/reference-examples.md) for runnable SQLSpec and Advanced Alchemy variants covering `no-auth`, `JWT`, `Cloud Run`, and `Google IAP` with both Litestar `Provide` and Dishka (`FromDishka[T]`) dependency injection.

---

## Authenticating Stdio and HTTP Bridge Sessions

### In-Process Stdio

When running in-process over standard input/output (`litestar mcp stdio`, `run_stdio`, `run_stdio_async`, or `MCP.run(transport="stdio")`), every JSON-RPC frame is dispatched through the same ASGI application. You can authenticate stdio sessions in two ways:

1. **Header Injection via CLI Flags**: Pass `--bearer-env`, `--bearer-cmd`, or `--header` to `litestar mcp stdio` so your application's HTTP authentication middleware validates the synthesized `Authorization` (or custom `--header-name`) header on every request:
   ```bash
   litestar --app my_app:app mcp stdio --bearer-env MCP_API_TOKEN
   ```
2. **Pre-Seeded Identity via `MCPStdioContext`**: Standalone local applications that run without HTTP token middleware can resolve identity from the host OS or environment at startup and pass it to `MCPStdioContext`:
   ```python
   from litestar_mcp import MCPStdioContext
   from litestar_mcp.mcp.stdio import run_stdio

   context = MCPStdioContext(
       client_id="desktop-host",
       owner_id="user:alice",
       user={"sub": "alice", "roles": ["editor"]},
       auth={"sub": "alice", "scopes": ["notes:read", "notes:write"]},
   )
   run_stdio(app, stdio_context=context)
   ```

!!! important "Anonymous Stdio Has No Shared Owner ID"
    When `MCPStdioContext.owner_id` is `None` and no authenticated principal is present on `scope["user"]` or `scope["auth"]`, `litestar-mcp` assigns `owner_id=None` rather than a shared `"stdio"` string. Always supply an authenticated principal or explicit `owner_id` when running multi-user or persisted task stores.

### HTTP-to-Stdio Bridge

When desktop MCP hosts connect to a remote Litestar deployment through `litestar mcp bridge`, pass bearer credentials or custom proxy headers at the CLI boundary:

=== "Static Environment Variable Token"

    ```bash
    litestar --app my_app:app mcp bridge \
      --base-url https://api.example.com \
      --bearer-env MCP_BEARER_TOKEN
    ```

=== "Dynamic Token Command (Auto-Refreshed on 401)"

    ```bash
    litestar --app my_app:app mcp bridge \
      --base-url https://api.example.com \
      --bearer-cmd "gcloud auth print-identity-token"
    ```

=== "Custom Header Name (Google IAP)"

    ```bash
    litestar --app my_app:app mcp bridge \
      --base-url https://iap.example.com \
      --header-name "x-goog-iap-jwt-assertion" \
      --token-prefix "" \
      --bearer-env IAP_ASSERTION_JWT
    ```

When `--bearer-cmd` is configured and the remote Litestar server responds with HTTP `401 Unauthorized`, the bridge automatically re-executes the command once to mint a fresh token and retries the request.

---

## Next Steps

- [First-Party litestar-security Integration](litestar-security.md): Declare optional mechanism policies via `MCPConfig(auth=...)`, emit RFC 9728 `WWW-Authenticate` challenges, and rehydrate `SecurityContext` in `litestar-queues` workers.
- [Authorization, Guards, Scopes & Input Safety](authorization-and-scopes.md): Enforce route guards, validate domain object ownership, and protect multi-round `requestState`.

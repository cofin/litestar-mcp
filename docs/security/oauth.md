---
title: OAuth 2.1
---

# OAuth 2.1

Protect `/mcp` with built-in OAuth 2.1 bearer verification, protected resource discovery metadata, and an optional PKCE proxy for upstream identity providers. Attach `OAuthAuthConfig` to `MCPConfig(oauth=...)` and set `allowed_hosts` to guard against host header spoofing.

```python title="oauth_resource_server.py"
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
async def list_notes(
    request: Request[dict[str, object], VerifiedToken, object],
) -> dict[str, object]:
    """Return the authenticated caller subject and granted scopes."""
    return {"subject": request.auth.subject, "scopes": list(request.auth.scopes)}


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
    plugins=[LitestarMCP(MCPConfig(oauth=oauth_config, allowed_hosts=["api.example.com"]))],
)
```


## Installation

Static token verification and HTTP introspection work with base dependencies. Install the `oauth` extra to verify signed JWTs with `JWTVerifier`:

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


## Request Flow

The diagram below shows how bearer verification, discovery metadata, and proxy redirects fit into the request path.

--8<-- "tools/docs/includes/diagram-auth-and-trust-boundaries.html"

When OAuth is enabled, the plugin wires four behaviors automatically:

- **MCP-scoped bearer middleware**: Protects the MCP router before guards run while leaving non-MCP routes, preflight requests, and well-known discovery endpoints open.
- **Protected resource discovery**: Serves discovery metadata at `/.well-known/oauth-protected-resource` (and the path-scoped variant when mounted under a prefix).
- **Standard bearer challenges**: Returns HTTP 401 with bearer metadata headers for missing or invalid tokens, and HTTP 403 when a valid token lacks `required_scopes`.
- **Identity propagation**: Sets `request.auth` to the verified token, populates `request.user` when unset, and binds tasks and sessions to the caller subject.


## Token Verifiers

Pick a built-in verifier or implement the `TokenVerifier` protocol:

| Verifier | How It Checks Tokens | Best For |
| :--- | :--- | :--- |
| `JWTVerifier` | Verifies asymmetric JWT signatures and claims against a cached JWKS URL or static key | Production identity providers issuing JWT access tokens |
| `IntrospectionTokenVerifier` | Calls an upstream introspection endpoint over `httpx2` and checks active status and claims | Opaque access tokens from an authorization server |
| `TokenInfoVerifier` | Looks up the token at a provider `tokeninfo` or `userinfo` endpoint and checks the client, expiration, and subject | Opaque access tokens from Google and other OpenID Connect providers |
| `StaticTokenVerifier` | Matches fixed tokens with constant-time digest lookup and optional expiry | Local development, CI tests, and static service tokens |

The remote verifiers reject private, loopback, and link-local outbound URLs by default. Pass `allow_private_networks=True` only during local testing.


## Upstream PKCE Proxy

Some upstream providers like Google, GitHub, or Okta do not support dynamic client registration for MCP clients. Add `OAuthProxyConfig` to `OAuthAuthConfig` so your app acts as an OAuth 2.1 PKCE proxy in front of the upstream provider:

```python title="oauth_proxy.py"
import os

from litestar_mcp import (
    LitestarMCP,
    MCPConfig,
    OAuthAuthConfig,
    OAuthMetadataConfig,
    OAuthProxyConfig,
    TokenInfoVerifier,
)
from litestar_mcp.mcp.auth import google_oauth_provider

upstream = google_oauth_provider(scopes=("openid", "email", "profile"))

oauth_config = OAuthAuthConfig(
    verifier=TokenInfoVerifier(
        audience=os.environ["GOOGLE_CLIENT_ID"],
        require_verified_email=True,
        cache_ttl_seconds=60,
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

plugin = LitestarMCP(MCPConfig(oauth=oauth_config, allowed_hosts=["api.example.com"]))
```

The proxy returns the provider's own access token to the client. Google access tokens are opaque, so `JWTVerifier` cannot read them. `TokenInfoVerifier` asks Google about each token and accepts only tokens issued to your client ID. If several of your apps share tokens, pass all of their client IDs. With `cache_ttl_seconds` set, a revoked token keeps working until its cached result expires.

Google reports the `email` and `profile` scopes as full URLs, such as `https://www.googleapis.com/auth/userinfo.email`. Use those values in `required_scopes`.

For another OpenID Connect provider with opaque tokens, point the verifier at its `userinfo` endpoint:

```python title="userinfo_verifier.py"
from litestar_mcp import TokenInfoVerifier

verifier = TokenInfoVerifier(
    url="https://idp.example.com/userinfo",
    use_bearer_header=True,
    audience=None,
)
```

!!! warning
    Most `userinfo` responses do not name the client that a token was issued to. With `audience=None`, your server accepts tokens that the provider issued to any application. Prefer an endpoint that reports `aud` or `azp`.

Prebuilt provider helpers cover Google (`google_oauth_provider`), GitHub (`github_oauth_provider`), and generic OIDC providers such as Okta (`oidc_provider` and `discover_oidc_provider`). The proxy serves authorization metadata, PKCE authorization and token endpoints, dynamic client registration, and client metadata lookup while enforcing redirect allowlists.

In multi-replica deployments, configure a shared Litestar store so proxy transactions work across instances. See [Production Deployment](deployment.md) for shared store setup.


## Pre-Deploy Check

Run the CLI readiness check in CI to catch HTTP URLs, missing host allowlists, or dev flags left enabled:

```bash
litestar --app my_app:app mcp validate --require-oauth --strict
```

For full verifier, proxy, and metadata classes, see [OAuth 2.1 and Middleware Reference](../reference/oauth-and-middleware.md). If your app already uses custom auth middleware, see [Authentication Middleware, JWT, and IAP](authentication.md).

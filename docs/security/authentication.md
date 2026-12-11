---
title: Custom Auth
---

# Custom Auth

Reuse your existing Litestar authentication pipeline for MCP routes without writing separate MCP auth code. Any middleware that sets `request.user` and `request.auth` carries that identity into every tool, resource, and route-bound prompt automatically.

If you want built-in OAuth 2.1 bearer verification, protected resource discovery, or an upstream PKCE proxy instead, see [OAuth 2.1 Resource Server and Proxy](oauth.md).

---

## ASGI Middleware

Subclass `ASGIMiddleware`, validate incoming headers or cookies, and write caller identity onto the ASGI scope:

```python title="auth_middleware.py"
--8<-- "docs/examples/snippets/auth_middleware.py:example"
```

When a client sends an MCP request with an API key header, your middleware runs first. During tool dispatch, the MCP router copies the authenticated user, auth claims, and request headers into the internal call for `whoami`.

---

## JWT Bearer Auth

Litestar's built-in JWT support works unchanged with `LitestarMCP`. Install the JWT extra alongside `litestar-mcp`:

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

Configure `OAuth2PasswordBearerAuth` with your user loader, token secret, issuer, and audience, then register its `on_app_init` hook on your app:

=== "OAuth2 Backend Setup"

    ```python title="docs/examples/notes/shared/auth.py"
    --8<-- "docs/examples/notes/shared/auth.py:119:137"
    ```

=== "Litestar App Wiring"

    ```python title="docs/examples/notes/sqlspec/jwt_auth.py"
    --8<-- "docs/examples/notes/sqlspec/jwt_auth.py:65:130"
    ```

!!! tip "Keep public discovery routes open"
    Exclude `^/.well-known/` and health check paths in your middleware config so clients can read protected resource metadata and agent cards before logging in.

---

## Google Cloud IAP

Identity-Aware Proxy verifies users at the load balancer and sends a signed JWT in the `x-goog-iap-jwt-assertion` header.

If your app already uses `litestar-security`, configure `GoogleIAPConfig` directly on `SecurityConfig` instead of writing custom verification middleware. See [First-Party litestar-security Integration](litestar-security.md) for setup details.

When writing custom Litestar middleware, fetch Google's public JWKS over `httpx2` and verify the signature, issuer, and backend audience:

=== "IAP Middleware"

    ```python title="docs/examples/notes/shared/auth.py"
    --8<-- "docs/examples/notes/shared/auth.py:233:271"
    ```

=== "App Wiring"

    ```python title="docs/examples/notes/sqlspec/google_iap.py"
    --8<-- "docs/examples/notes/sqlspec/google_iap.py:68:126"
    ```

Browse the [Reference Examples](../architecture/reference-examples.md) for runnable apps covering no-auth, JWT, Cloud Run, and Google IAP with both Litestar dependencies and Dishka.

---

## Stdio and Bridge Auth

Local stdio sessions run through the same ASGI app, so you can pass headers from CLI flags or seed identity directly at startup with `MCPStdioContext`:

```python title="stdio_identity.py"
from litestar import Litestar

from litestar_mcp import LitestarMCP, MCPStdioContext
from litestar_mcp.mcp.stdio import run_stdio

app = Litestar(plugins=[LitestarMCP()])
context = MCPStdioContext(
    client_id="desktop-host",
    owner_id="user:alice",
    user={"sub": "alice", "roles": ["editor"]},
    auth={"sub": "alice", "scopes": ["notes:read", "notes:write"]},
)
```

Pass the context object to `run_stdio(app, stdio_context=context)` when launching the local server. Anonymous stdio sessions receive no shared owner ID, so supply an explicit owner when persisting background tasks.

For bearer token, command refresh, and custom header CLI flags on stdio and bridge commands, see [Stdio and HTTP Bridge](../learn/stdio-and-bridge.md).

---

## Next Steps

- [OAuth 2.1 Resource Server and Proxy](oauth.md): Enable built-in OAuth 2.1 verification and dynamic client proxy routes.
- [First-Party litestar-security Integration](litestar-security.md): Combine multiple auth mechanisms and protected resource metadata.
- [Authorization, Guards, and Input Safety](authorization-and-scopes.md): Enforce route guards and verify record ownership.

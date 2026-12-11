---
title: litestar-security
---

# litestar-security

The `litestar-security` package is an optional companion for apps that want multi-mechanism authentication, role and scope policies, and protected resource discovery in one plugin. Register `SecurityPlugin` before `LitestarMCP` and your MCP endpoint inherits the default required policy automatically.

When your app uses multiple mechanisms (like browser cookies and API keys), narrow MCP routes to machine-friendly mechanisms with `MCPConfig(auth=required(...))`:

```python title="litestar_security_mcp.py"
--8<-- "docs/examples/snippets/litestar_security_mcp.py:example"
```

---

## Installation

Install both packages together using your package manager:

=== "uv"

    ```bash
    uv add litestar-mcp litestar-security
    ```

=== "pip"

    ```bash
    pip install litestar-mcp litestar-security
    ```

=== "pdm"

    ```bash
    pdm add litestar-mcp litestar-security
    ```

=== "poetry"

    ```bash
    poetry add litestar-mcp litestar-security
    ```

---

## Mechanism Policies and CSRF

Passing an auth policy on MCP config attaches that policy to the MCP router options, and A2A config applies the same rule on A2A routes. Use `route_opt` on MCP config whenever you also need custom Litestar route options.

Litestar applies your application CSRF policy to MCP POST and DELETE requests and to unsafe A2A requests. Browser clients using cookie sessions must include the CSRF token on those calls.

With the security plugin installed, choose non-cookie mechanisms such as `required("api-key")` for machine clients so the plugin compiles the matching CSRF policy automatically. With plain Litestar CSRF, non-cookie transports can opt out by setting the CSRF exclude key in `route_opt`.

---

## Principal and Context

After authentication succeeds, every tool handler, dependency provider, and guard receives the same populated security context:

| Accessor | Type | What It Holds |
| :--- | :--- | :--- |
| `request.user` | Principal | Your domain user plus account ID, subject, active mechanisms, and attributes |
| `request.auth` | SecurityContext | Full security context with principal, authorization snapshot, and credential restrictions |
| `request.auth.authorization` | AuthorizationSnapshot | Effective roles, permissions, OAuth scopes, and per-tenant role mappings |
| `request.auth.restrictions` | CredentialRestrictions | Optional scope, tenant, or role narrowing attached to scoped API keys or tokens |

---

## Discovery and Challenges

MCP clients discover your authorization server from the WWW-Authenticate header on HTTP 401 responses and the protected resource metadata endpoint. Configure a bearer-capable mechanism such as `APIKeyConfig` alongside `ProtectedResourceConfig` on `SecurityConfig`:

```python title="protected_resource.py"
from typing import Any

from litestar import Litestar, Request, get
from litestar_security import (
    APIKeyConfig,
    ProtectedResourceConfig,
    SecurityConfig,
    SecurityPlugin,
    required,
)

from litestar_mcp import LitestarMCP, MCPConfig


@get("/notes", mcp_tool="list_notes")
async def list_notes(request: Request[Any, Any, Any]) -> dict[str, object]:
    """List notes for the authenticated principal."""
    return {
        "account_id": request.user.account_id,
        "scopes": sorted(request.auth.authorization.scopes),
    }


def build_app(api_key_store: Any) -> Litestar:
    """Build a Litestar app with protected resource discovery enabled."""
    security_config = SecurityConfig(
        api_key=APIKeyConfig(
            store=api_key_store,
            accept_authorization_bearer=True,
        ),
        protected_resource=ProtectedResourceConfig(
            resource="https://api.example.com/mcp",
            authorization_servers=("https://auth.example.com",),
            scopes_supported=("notes:read", "notes:write"),
        ),
    )
    return Litestar(
        route_handlers=[list_notes],
        plugins=[
            SecurityPlugin(security_config),
            LitestarMCP(MCPConfig(auth=required("api-key"))),
        ],
    )
```

!!! important "Auth failures vs guard failures"
    Missing or invalid credentials fail at the HTTP edge with HTTP 401 and a bearer challenge header so MCP clients can start login. Once authenticated, a route guard failure during a tool call returns an MCP tool error with error status enabled.

---

## Queue Workers

When a background MCP task runs on a queue worker, the queue executor snapshots the principal, authorization snapshot, credential restrictions, and security context at enqueue time. Inside the worker, the executor restores those scope entries before guards, dependencies, or tool handlers execute. If your workers must check live account status from a database on every attempt, pass `principal_loader` as shown in [Distributed Task Queues](../queues/distributed-task-queues.md).
